import asyncio
import copy
import gc
import logging
import pickle
import threading
import weakref
from queue import Empty
from time import monotonic

import pytest
from statemachine.engines.base import EventQueue
from statemachine.event import BoundEvent
from statemachine.event_data import TriggerData
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import TransitionNotAllowed
from statemachine.orderedset import OrderedSet

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine
from statemachine import UMLStateMachine


class FlatToggle(StateMachine):
    off = State(initial=True)
    on = State()
    toggle = off.to(on) | on.to(off)


class FlatStateChart(StateChart):
    off = State(initial=True)
    on = State()
    toggle = off.to(on) | on.to(off)


class TestBoundEventCachingAndLifecycle:
    def test_bound_event_cached_in_instance_dict(self):
        sm = FlatToggle()
        first = sm.toggle
        second = sm.toggle
        assert first is second
        assert isinstance(first, BoundEvent)
        assert object.__getattribute__(sm, "__dict__")["toggle"] is first
        sm.toggle()
        assert sm.current_state_value == "on"

    def test_detached_bound_event_works_and_machine_collects_after_drop(self):
        sm = FlatToggle()
        ref = weakref.ref(sm)
        fn = sm.toggle
        del sm
        gc.collect()
        assert ref() is not None
        fn()
        assert ref().current_state_value == "on"  # type: ignore[union-attr]

        del fn
        gc.collect()
        assert ref() is None

    def test_pickle_and_deepcopy_exclude_bound_events(self):
        sm = FlatToggle()
        sm.toggle()
        sm.send("toggle")
        sm.toggle()
        assert sm.current_state_value == "on"
        assert "toggle" in object.__getattribute__(sm, "__dict__")
        assert "toggle" in sm._bound_events

        sm_copy = copy.deepcopy(sm)
        sm_unpickled = pickle.loads(pickle.dumps(sm))

        assert sm_copy.current_state_value == "on"
        assert sm_unpickled.current_state_value == "on"
        assert sm_copy.toggle is not sm.toggle
        assert sm_unpickled.toggle is not sm.toggle

        sm_copy.toggle()
        assert sm_copy.current_state_value == "off"
        assert sm.current_state_value == "on"

        sm_unpickled.send("toggle")
        assert sm_unpickled.current_state_value == "off"
        assert sm.current_state_value == "on"

        standalone = pickle.loads(pickle.dumps(Event("toggle")))
        assert standalone._sm is None
        bound_pickled = pickle.loads(pickle.dumps(sm.toggle))
        assert bound_pickled._sm is not None

    def test_bound_events_only_cache_declared_events_and_reject_non_str(self):
        sm = FlatStateChart()
        for i in range(270):
            sm.send(f"unknown_{i}")
        assert len(sm._bound_events) == 0

        dynamic_bound = sm._bind_event(Event("done.invoke.dynamic"))
        assert dynamic_bound == "done.invoke.dynamic"
        assert len(sm._bound_events) == 0

        bound_toggle = sm._bind_event(Event("toggle"))
        assert bound_toggle == "toggle"
        assert list(sm._bound_events) == ["toggle"]

        sm.send("toggle")
        assert list(sm._bound_events) == ["toggle"]

        with pytest.raises(InvalidDefinition):
            sm.send(123)  # type: ignore[arg-type]

    def test_machine_kwarg_raises_type_error_upfront(self):
        for cls in (FlatToggle, FlatStateChart):
            sm = cls()
            with pytest.raises(TypeError, match="multiple values for keyword argument 'machine'"):
                sm.toggle(machine="custom")
            assert sm.current_state_value == "off"

            with pytest.raises(TypeError, match="multiple values for keyword argument 'machine'"):
                sm.send("toggle", machine="custom")
            assert sm.current_state_value == "off"

    def test_non_class_descriptor_events_not_cached_in_inst_dict(self):
        sm = FlatToggle()
        anon = Event()
        assert anon.__get__(sm, FlatToggle)._sm is sm
        assert anon.id not in object.__getattribute__(sm, "__dict__")

        external = Event("not_on_class")
        bound_ext = external.__get__(sm, FlatToggle)
        assert bound_ext._sm is sm
        assert "not_on_class" not in object.__getattribute__(sm, "__dict__")

        ev = FlatToggle._events["toggle"]
        bound1 = ev.__get__(sm, FlatToggle)
        bound2 = ev.__get__(sm, FlatToggle)
        assert object.__getattribute__(sm, "__dict__")["toggle"] is bound1
        assert bound2 is not bound1

    def test_send_explicit_delay_and_internal_overrides(self):
        class DelayedSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2) | s2.to(s1)

        sm = DelayedSM()
        sm.send("go", delay=0)
        assert sm.current_state_value == "s2"


class TestLazyEventQueue:
    def test_uninitialized_queue_operations(self):
        q = EventQueue()
        assert q._queue is None
        assert repr(q) == "EventQueue([], size=0)"
        assert q.is_empty() is True
        assert q.pop_due(monotonic()) is None
        assert q.drain() == []
        q.clear()
        q.reject_futures(RuntimeError("boom"))
        q.cancel("x")
        q.cancel_where(lambda _td: True)
        with pytest.raises(Empty):
            q.pop()
        assert q._queue is None

    def test_lazy_queue_property_and_operations(self):
        sm = FlatToggle()
        q = EventQueue()
        underlying = q.queue
        assert q.queue is underlying
        assert q.is_empty() is True
        with pytest.raises(Empty):
            q.pop()

        td_now = TriggerData(sm, Event("toggle"))
        assert td_now.execution_time > 0.0
        q.put(td_now)
        assert "EventQueue(" in repr(q)
        assert q.is_empty() is False
        assert q.pop_due(monotonic()) is td_now
        assert q.pop_due(monotonic()) is None

        td_delayed = TriggerData(sm, Event("toggle", delay=5000))
        assert td_delayed.execution_time > 0.0
        q.put(td_delayed)
        assert q.pop_due(monotonic()) is None
        assert q.pop_due(td_delayed.execution_time + 1.0) is td_delayed

        td1 = TriggerData(sm, Event("toggle"), send_id="keep")
        td2 = TriggerData(sm, Event("toggle"), send_id="drop")
        q.put(td1)
        q.put(td2)
        q.cancel("drop")
        q.cancel("drop")
        assert q.drain() == [td1]
        assert q.is_empty() is True

        td3 = TriggerData(sm, Event("toggle"))
        q.put(td3)
        q.clear()
        assert q.is_empty() is True


class TestConfigurationHelpersAndIsolation:
    def test_configuration_update_helpers(self):
        class ParallelSM(StateChart):
            class active(State.Parallel, initial=True):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    a2 = State()
                    go = a1.to(a2) | a2.to(a1)

                class r2(State.Compound):
                    b1 = State(initial=True)

            idle = State()
            stop_all = active.to(idle)
            start_all = idle.to(active)

        sm = ParallelSM()
        cfg = sm._config
        raw = sm.current_state_value
        assert isinstance(raw, OrderedSet)
        s_a2 = ParallelSM.states_map["a2"]
        cfg.replace_ordered_values(raw, frozenset({"a1"}), (s_a2,))
        assert "a2" in sm.configuration_values
        assert "a1" not in sm.configuration_values

        cfg.replace_ordered_values(OrderedSet(["active", "r1"]), frozenset({"r1"}), ())
        assert sm.current_state_value == "active"

        cfg.set_single_value("idle")
        assert sm.current_state_value == "idle"
        cfg.set_many_states(
            (
                ParallelSM.states_map["active"],
                ParallelSM.states_map["r1"],
                ParallelSM.states_map["a1"],
            )
        )
        assert sm.configuration_values == OrderedSet(["active", "r1", "a1"])
        cfg.restore_raw_value("idle")
        assert sm.current_state_value == "idle"

    def test_mutating_configuration_does_not_persist_across_transitions(self):
        class TwoStep(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2)
            back = s2.to(s1)

        sm = TwoStep()
        sm.configuration.add(sm.s2)
        sm.go()
        sm.back()
        assert list(sm.configuration) == [sm.s1]


class TestDirectSyncDispatch:
    def test_direct_dispatch_callbacks_and_return_values(self):
        log: list[str] = []

        class FullCallbacks(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2, validators="v_ok", cond="c_ok", before="b_cb", on="o_cb", after="a_cb")
            back = s2.to(s1, on="o_single")
            noop = s1.to.itself(internal=True, on="o_single")
            silent = s1.to.itself(internal=True)

            def v_ok(self):
                log.append("val")

            def c_ok(self):
                log.append("cond")
                return True

            def b_cb(self):
                log.append("before")
                return 1

            def on_exit_s1(self):
                log.append("exit_s1")

            def o_cb(self):
                log.append("on")
                return 2

            def on_enter_s2(self):
                log.append("enter_s2")

            def a_cb(self):
                log.append("after")
                return 99

            def o_single(self):
                return 42

        sm = FullCallbacks()
        assert sm.activate_initial_state() is None
        assert sm.silent() is None
        assert sm.noop() == 42
        assert sm.go() == [1, 2]
        assert log == ["val", "cond", "before", "exit_s1", "on", "enter_s2", "after"]
        assert sm.back() == 42
        assert sm.current_state_value == "s1"

    def test_internal_self_transition_with_empty_registry(self):
        class SilentOnly(StateMachine):
            s1 = State(initial=True)
            noop = s1.to.itself(internal=True)

        sm = SilentOnly()
        assert sm.noop() is None
        assert sm.current_state_value == "s1"

    def test_guards_and_validators_paths(self):
        class GuardedSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            s3 = State()
            go = s1.to(s2, cond="c_false") | s1.to(s3, cond="c_with_state")
            only_val = s1.to(s2, validators="v_ok")
            only_false = s1.to(s2, cond="c_false")
            val_with_arg = s1.to(s2, validators="v_arg")
            reset = s2.to(s1) | s3.to(s1)

            def c_false(self):
                return False

            def c_with_state(self, state):
                return state.id == "s1"

            def v_ok(self):
                pass

            def v_arg(self, event):
                assert event == "val_with_arg"

        sm = GuardedSM()
        with pytest.raises(TransitionNotAllowed):
            sm.only_false()
        sm.go()
        assert sm.current_state_value == "s3"

        sm2 = GuardedSM()
        sm2.only_val()
        assert sm2.current_state_value == "s2"

        sm3 = GuardedSM()
        sm3.val_with_arg()
        assert sm3.current_state_value == "s2"

    def test_guard_with_args_false_and_allowed_without_transition(self):
        class SoftGuarded(StateChart):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2, cond="c_never") | s1.to(s2, cond="c_never_two") | s2.to(s1)

            def c_never(self, state):
                return state.id == "nope"

            def c_never_two(self, state):
                return state.id == "still_nope"

        sm = SoftGuarded()
        assert sm.go() is None
        assert sm.current_state_value == "s1"

    def test_failing_cond_queues_event_and_returns_its_result(self):
        class CondQueuesOther(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            try_go = s1.to(s2, cond="fail_and_send")
            other = s1.to(s2, on="produce")

            def fail_and_send(self):
                self.send("other")
                return False

            def produce(self):
                return "from_other"

        sm = CondQueuesOther()
        assert sm.try_go() == "from_other"
        assert sm.current_state_value == "s2"

    def test_external_model_with_scalar_child_state(self):
        class CompoundSM(StateChart):
            class comp(State.Compound, initial=True):
                child_a = State(initial=True)
                child_b = State()
                go = child_a.to(child_b) | child_b.to(child_a)

        class ExternalModel:
            state = "child_a"

        model = ExternalModel()
        sm = CompoundSM(model=model)
        sm.go()
        assert model.state == "child_b"

    def test_parameterized_callbacks_dispatch(self):
        class ParamSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            t_before = s1.to(s2, before="b_arg")
            t_on = s1.to(s2, on="o_arg")
            t_after = s1.to(s2, after="a_arg")
            reset = s2.to(s1)

            def b_arg(self, source):
                return source.id

            def o_arg(self, target):
                return target.id

            def a_arg(self, state):
                self.seen_after = state.id

        sm1 = ParamSM()
        assert sm1.t_before() == "s1"

        sm2 = ParamSM()
        assert sm2.t_on() == "s2"

        sm3 = ParamSM()
        sm3.t_after()
        assert sm3.seen_after == "s2"

    def test_parameterized_exit_enter_and_compound_initial(self):
        class ExitArgSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2) | s2.to(s1)

            def on_exit_s1(self, source):
                self.exited = source.id

        sm1 = ExitArgSM()
        sm1.go()
        assert sm1.exited == "s1"

        class EnterArgSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2) | s2.to(s1)

            def on_enter_s2(self, target):
                self.entered = target.id

        sm2 = EnterArgSM()
        sm2.go()
        assert sm2.entered == "s2"

        class CompoundInitSM(StateMachine):
            s1 = State(initial=True)

            class comp(State.Compound):
                c1 = State(initial=True)
                init_go = c1.to.itself()

            go = s1.to(comp) | comp.to(s1)

        sm3 = CompoundInitSM()
        sm3.go()
        assert "c1" in sm3.configuration_values

    def test_compound_initial_transition_on_callback_noarg_and_arg(self):
        seen: list[str] = []

        class NoArgInit(StateMachine):
            outside = State(initial=True)

            class comp(State.Compound):
                a = State()
                b = State()
                step = a.to(b) | b.to(a)

            comp.to(comp.a, initial=True, on="init_cb")
            enter = outside.to(comp)
            leave = comp.to(outside)

            def init_cb(self):
                seen.append("noarg")

        sm1 = NoArgInit()
        sm1.enter()
        assert seen == ["noarg"]

        class ArgInit(StateMachine):
            outside = State(initial=True)

            class comp(State.Compound):
                a = State()
                b = State()
                step = a.to(b) | b.to(a)

            comp.to(comp.a, initial=True, on="init_cb")
            enter = outside.to(comp)
            leave = comp.to(outside)

            def init_cb(self, event):
                seen.append(str(event))

        sm2 = ArgInit()
        sm2.enter()
        assert seen == ["noarg", "enter"]

    def test_error_handling_and_rollback_in_direct_microstep(self):
        class RollbackSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            bad_before = s1.to(s2, before="boom")
            bad_invalid = s1.to(s2, before="boom_invalid")
            bad_after = s1.to(s2, after="boom")
            bad_after_invalid = s1.to(s2, after="boom_invalid")
            reset = s2.to(s1)

            def boom(self):
                raise RuntimeError("fail")

            def boom_invalid(self):
                raise InvalidDefinition("bad")

        sm = RollbackSM()
        with pytest.raises(RuntimeError, match="fail"):
            sm.bad_before()
        assert sm.current_state_value == "s1"

        with pytest.raises(InvalidDefinition, match="bad"):
            sm.bad_invalid()
        assert sm.current_state_value == "s1"

        with pytest.raises(RuntimeError, match="fail"):
            sm.bad_after()
        assert sm.current_state_value == "s2"

        sm2 = RollbackSM()
        with pytest.raises(InvalidDefinition, match="bad"):
            sm2.bad_after_invalid()
        assert sm2.current_state_value == "s2"

    def test_catch_errors_as_events_in_direct_microstep(self):
        class CatchSM(StateChart):
            atomic_configuration_update = True
            s1 = State(initial=True)
            s2 = State()
            err = State(final=True)
            bad_before = s1.to(s2, before="boom")
            bad_after = s1.to(s2, after="boom")
            error_execution = s1.to(err) | s2.to(err)

            def boom(self):
                raise RuntimeError("boom")

        sm1 = CatchSM()
        sm1.bad_before()
        assert sm1.current_state_value == "err"

        sm2 = CatchSM()
        sm2.bad_after()
        assert sm2.current_state_value == "err"

        sm3 = CatchSM()
        sm3.send("error.execution")
        assert sm3.current_state_value == "err"

    def test_non_atomic_statechart_with_exit_on_enter_callbacks(self):
        seen: list[set[str]] = []

        class NonAtomicSC(StateChart):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2, on="record") | s2.to(s1)

            def record(self):
                seen.append(set(self.configuration_values))

        sm = NonAtomicSC()
        sm.go()
        assert seen == [set()]
        assert sm.current_state_value == "s2"

    def test_compound_dynamic_root_exit_with_callbacks_and_param_fallback(self):
        log: list[str] = []

        class CompoundExitSM(StateMachine):
            class outer(State.Compound, initial=True):
                class middle(State.Compound, initial=True):
                    leaf_a = State(initial=True)
                    leaf_b = State()
                    flip = leaf_a.to(leaf_b) | leaf_b.to(leaf_a)

            outside = State()
            leave = outer.to(outside)
            enter = outside.to(outer)

            def on_exit_leaf_a(self):
                log.append("leaf_a")

            def on_exit_outer(self):
                log.append("outer")

        sm = CompoundExitSM()
        sm.leave()
        assert log == ["leaf_a", "outer"]
        assert sm.current_state_value == "outside"
        sm.enter()
        assert "leaf_a" in sm.configuration_values

        class CompoundExitArgSM(StateMachine):
            class outer(State.Compound, initial=True):
                leaf = State(initial=True)

            outside = State()
            leave = outer.to(outside)
            enter = outside.to(outer)

            def on_exit_leaf(self, source):
                self.seen = source.id

        sm2 = CompoundExitArgSM()
        sm2.leave()
        assert sm2.seen == "leaf"

    def test_compound_non_root_dynamic_exit_fallback(self):
        class NestedInParallel(StateChart):
            class active(State.Parallel, initial=True):
                class r1(State.Compound):
                    class sub(State.Compound, initial=True):
                        x = State(initial=True)
                        y = State()
                        flip = x.to(y) | y.to(x)

                    done_r1 = State()
                    leave_sub = sub.to(done_r1)
                    enter_sub = done_r1.to(sub)

                class r2(State.Compound):
                    b1 = State(initial=True)

        sm = NestedInParallel()
        sm.leave_sub()
        assert "done_r1" in sm.configuration_values
        assert "b1" in sm.configuration_values

    def test_parallel_multi_transition_and_conflict_and_guards(self):
        class ParallelSM(StateMachine):
            class active(State.Parallel, initial=True):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    a2 = State()
                    flip_both = a1.to(a2) | a2.to(a1)
                    flip_r1 = a1.to(a2, cond="allow")
                    blocked = a1.to(a2, cond="deny")

                class r2(State.Compound):
                    b1 = State(initial=True)
                    b2 = State()
                    flip_both = b1.to(b2) | b2.to(b1)

            outside = State()
            escape = active.to(outside)
            reenter = outside.to(active)

            def allow(self):
                return True

            def deny(self):
                return False

        sm = ParallelSM()
        sm.flip_r1()
        assert "a2" in sm.configuration_values
        assert "b1" in sm.configuration_values

        sm2 = ParallelSM()
        with pytest.raises(TransitionNotAllowed):
            sm2.blocked()
        sm2.flip_both()
        assert "a2" in sm2.configuration_values
        assert "b2" in sm2.configuration_values

        class ParallelSoft(StateChart):
            class active(State.Parallel, initial=True):
                class r1(State.Compound):
                    a1 = State(initial=True)

                class r2(State.Compound):
                    b1 = State(initial=True)

            idle = State()
            escape = active.to(idle)
            reenter = idle.to(active)

        sm3 = ParallelSoft()
        assert sm3.send("unknown_ev") is None
        sm3.escape()
        assert sm3.current_state_value == "idle"

    def test_history_final_invoke_eventless_uml_and_debug(self, caplog):
        class HistSM(StateChart):
            class comp(State.Compound, initial=True):
                a = State(initial=True)
                b = State()
                h = HistoryState()
                step = a.to(b) | b.to(a)

            out = State()
            leave = comp.to(out)
            reenter = out.to(comp.h)

        sm_h = HistSM()
        sm_h.step()
        sm_h.leave()
        sm_h.reenter()
        assert "b" in sm_h.configuration_values

        class FinalSM(StateMachine):
            s1 = State(initial=True)
            done = State(final=True)
            finish = s1.to(done)

        sm_f = FinalSM()
        sm_f.finish()
        assert sm_f.is_terminated
        with pytest.raises(TransitionNotAllowed):
            sm_f.finish()

        class InitFinalSM(StateChart):
            done = State(initial=True, final=True)

        sm_if = InitFinalSM()
        assert sm_if.is_terminated

        class EventlessSM(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            s1.to(s2)

        sm_ev = EventlessSM()
        assert sm_ev.current_state_value == "s2"
        sm_ev.send("noop")

        invoked = threading.Event()

        class InvokeSM(StateChart):
            s1 = State(initial=True)
            s2 = State(invoke="do_work")
            go = s1.to(s2) | s2.to(s1)

            def do_work(self):
                invoked.set()
                return "ok"

        sm_inv = InvokeSM()
        sm_inv.go()
        assert invoked.wait(timeout=2.0)

        class UmlSM(UMLStateMachine):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2) | s2.to(s1)

        sm_u = UmlSM()
        sm_u.go()
        assert sm_u.current_state_value == "s2"

        with caplog.at_level(logging.DEBUG, logger="statemachine"):
            sm_dbg = FlatToggle()
            sm_dbg.toggle()
            assert sm_dbg.current_state_value == "on"

    def test_raw_edge_cases_none_set_nonatomic_and_fallback_exception(self):
        sm = FlatToggle()
        sm.model.state = None
        with pytest.raises(TransitionNotAllowed):
            sm.toggle()

        sm_soft = FlatStateChart()
        sm_soft.model.state = None
        assert sm_soft.toggle() is None

        class ParallelRaw(StateChart):
            class active(State.Parallel, initial=True):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    a2 = State()
                    go = a1.to(a2) | a2.to(a1)

                class r2(State.Compound):
                    b1 = State(initial=True)

        sm_p = ParallelRaw()
        sm_p.model.state = {"active", "r1", "a1", "r2", "b1"}
        sm_p.go()
        assert "a2" in sm_p.configuration_values

        sm_p2 = ParallelRaw()
        sm_p2.model.state = "active"
        assert sm_p2.go() is None

        class FallbackFailSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2, on="fail_with_arg") | s2.to(s1)

            def fail_with_arg(self, event):
                raise RuntimeError("fallback boom")

        sm_ff = FallbackFailSM()
        with pytest.raises(RuntimeError, match="fallback boom"):
            sm_ff.go()
        assert sm_ff.current_state_value == "s1"

    def test_reentrant_send_raise_cross_machine_and_dynamic_listener(self):
        order: list[str] = []

        class ReentrantSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            s3 = State()
            go = s1.to(s2, on="on_go")
            step_int = s2.to(s3, on="on_int")
            step_ext = s3.to(s1, on="on_ext")

            def on_go(self):
                order.append("go")
                self.send("step_ext")
                self.raise_("step_int")

            def on_int(self):
                order.append("int")

            def on_ext(self):
                order.append("ext")

        sm = ReentrantSM()
        sm.go()
        assert order == ["go", "int", "ext"]
        assert sm.current_state_value == "s1"

        class ReentrantDirect(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            s3 = State()
            go = s1.to(s2, on="trigger_next")
            next_ev = s2.to(s3)
            reset = s3.to(s1)

            def trigger_next(self):
                self.next_ev()

        sm_rd = ReentrantDirect()
        sm_rd.go()
        assert sm_rd.current_state_value == "s3"

        inner = FlatToggle()

        class OuterSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            s3 = State()
            go = s1.to(s2, on="call_inner")
            finish = s2.to(s3)
            reset = s3.to(s1)

            def call_inner(self):
                inner.toggle()
                self.raise_("finish")

        outer = OuterSM()
        outer.go()
        assert inner.current_state_value == "on"
        assert outer.current_state_value == "s3"

        seen_listener: list[str] = []

        class DynamicListener:
            def after_transition(self):
                seen_listener.append("after")

            def prepare_event(self):
                seen_listener.append("prepare")
                return {}

        sm_dyn = FlatToggle()
        sm_dyn.toggle()
        assert seen_listener == []
        sm_dyn.add_listener(DynamicListener())
        sm_dyn.toggle()
        assert "prepare" in seen_listener
        assert "after" in seen_listener

    def test_locked_running_becomes_false_race_and_contended_dekker(self):
        sm_strict = FlatToggle()
        sm_strict._engine.running = False
        with pytest.raises(TransitionNotAllowed):
            sm_strict._engine._dispatch_external_locked(sm_strict.toggle)

        sm_soft = FlatStateChart()
        sm_soft._engine.running = False
        assert (
            sm_soft._engine._dispatch_external_locked(sm_soft.toggle) is sm_soft._engine._sentinel
        )

        sm_lock = FlatToggle()
        sm_lock._engine.external_queue.put(TriggerData(sm_lock, sm_lock.toggle))
        sm_lock._engine._processing.acquire()
        try:
            sm_lock._engine._dekker_drain()
        finally:
            sm_lock._engine._processing.release()
        sm_lock._engine._dekker_drain()
        assert sm_lock.current_state_value == "on"

        sm_cont = FlatToggle()
        sm_cont._engine._processing.acquire()
        try:
            assert sm_cont.toggle() is None
            assert sm_cont.current_state_value == "off"
        finally:
            sm_cont._engine._processing.release()
        sm_cont._engine._dekker_drain()
        assert sm_cont.current_state_value == "on"

    def test_multithreaded_direct_dispatch_dekker_no_lost_events(self):
        class CounterSM(StateMachine):
            a = State(initial=True)
            b = State()
            toggle = a.to(b, on="inc") | b.to(a, on="inc")

            def __init__(self):
                self.count = 0
                super().__init__()

            def inc(self):
                self.count += 1

        sm = CounterSM()
        n_threads = 6
        per_thread = 500
        barrier = threading.Barrier(n_threads)

        def worker():
            barrier.wait()
            for _ in range(per_thread):
                sm.toggle()

        threads = [threading.Thread(target=worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert sm.count == n_threads * per_thread
        assert sm._engine.external_queue.is_empty()

    def test_async_direct_result_fast_path(self):
        class AsyncSM(StateMachine):
            off = State(initial=True)
            on = State()
            toggle = off.to(on, on="do_on") | on.to(off, on="do_off")

            async def do_on(self):
                return "turned_on"

            async def do_off(self):
                return "turned_off"

        async def run():
            sm = AsyncSM()
            await sm.activate_initial_state()
            assert await sm.toggle() == "turned_on"
            assert await sm.send("toggle") == "turned_off"

        asyncio.run(run())
