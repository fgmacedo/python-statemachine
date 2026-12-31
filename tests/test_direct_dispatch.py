import asyncio
import copy
import gc
import inspect
import logging
import pickle
import sys
import threading
import weakref
from enum import Enum
from queue import Empty
from time import monotonic
from unittest import mock

import pytest
from statemachine.engines.base import EventQueue
from statemachine.engines.base import _static_exit_matches_raw
from statemachine.engines.sync import SyncEngine
from statemachine.event import BoundEvent
from statemachine.event_data import EMPTY_KWARGS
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
    def test_bound_event_cached_in_bound_events_without_shadowing_class(self):
        sm = FlatToggle()
        first = sm.toggle
        second = sm.toggle
        assert first is second
        assert isinstance(first, BoundEvent)
        assert "toggle" not in object.__getattribute__(sm, "__dict__")
        assert sm._bound_events["toggle"] is first

        with mock.patch.object(FlatToggle, "toggle") as mocked_toggle:
            mocked_toggle.return_value = "mocked"
            assert sm.toggle() == "mocked"
            mocked_toggle.assert_called_once_with()
        assert sm.current_state_value == "off"

        with mock.patch.object(FlatToggle, "toggle", Event("toggle", delay=25)):
            assert sm.toggle.delay == 25
            assert sm._bound_events["toggle"] is first

        assert sm.toggle is first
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

    def test_pickle_and_deepcopy_preserve_user_bound_event_attrs(self):
        sm = FlatToggle()
        sm.toggle()
        sm.send("toggle")
        sm.toggle()
        sm.saved_cb = sm.toggle
        assert sm.current_state_value == "on"
        assert "toggle" not in object.__getattribute__(sm, "__dict__")
        assert "toggle" in sm._bound_events

        sm_copy = copy.deepcopy(sm)
        sm_unpickled = pickle.loads(pickle.dumps(sm))

        assert sm_copy.current_state_value == "on"
        assert sm_unpickled.current_state_value == "on"
        assert sm_copy.toggle is not sm.toggle
        assert sm_unpickled.toggle is not sm.toggle
        assert hasattr(sm_copy, "saved_cb")
        assert hasattr(sm_unpickled, "saved_cb")

        sm_copy.saved_cb()
        assert sm_copy.current_state_value == "off"
        assert sm.current_state_value == "on"

        sm_unpickled.saved_cb()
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

    def test_non_class_descriptor_events_not_cached_in_bound_events(self):
        sm = FlatToggle()
        anon = Event()
        assert anon.__get__(sm, FlatToggle)._sm is sm
        assert anon.id not in sm._bound_events

        external = Event("not_on_class")
        bound_ext = external.__get__(sm, FlatToggle)
        assert bound_ext._sm is sm
        assert "not_on_class" not in sm._bound_events

        dup = Event("toggle")
        bound_dup = dup.__get__(sm, FlatToggle)
        assert "toggle" not in sm._bound_events

        ev = FlatToggle._events["toggle"]
        bound1 = ev.__get__(sm, FlatToggle)
        bound2 = ev.__get__(sm, FlatToggle)
        assert sm._bound_events["toggle"] is bound1
        assert bound2 is bound1
        assert bound_dup is not bound1

        class PlainHost:
            ping = Event("ping")

        host = PlainHost()
        assert isinstance(host.ping, BoundEvent)
        assert host.ping._sm is host

        td_empty = sm.toggle.build_trigger(machine=sm)
        assert td_empty.kwargs == {}
        assert EMPTY_KWARGS == {}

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


class TestPublicContractRegressions:
    async def test_event_data_identity_and_trigger_kwargs_mutation_across_microstep(
        self, sm_runner
    ):
        class MicrostepDataSC(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            go = s1.to(s2, cond="check_go")

            def check_go(self, event_data):
                event_data.from_cond = "ok"
                event_data.trigger_data.kwargs["injected_in_cond"] = 1
                return True

            def before_go(self, event_data):
                assert event_data.from_cond == "ok"
                event_data.t0 = 42
                event_data.trigger_data.kwargs["injected_in_before"] = 2
                self.ed_before = event_data

            def on_exit_s1(self, event_data):
                self.ed_exit = event_data

            def on_go(self, event_data, injected_in_cond=0, injected_in_before=0):
                assert event_data is self.ed_before
                assert event_data.t0 == 42
                self.seen_on = (injected_in_cond, injected_in_before)

            def on_enter_s2(self, injected_in_cond=0, injected_in_before=0):
                self.seen_enter = (injected_in_cond, injected_in_before)

            def after_go(self, event_data, injected_in_before=0):
                self.ed_after = event_data
                self.seen_after = injected_in_before

        sm = await sm_runner.start(MicrostepDataSC)
        await sm_runner.send(sm, "go")
        assert sm.seen_on == (1, 2)
        assert sm.seen_enter == (1, 2)
        assert sm.seen_after == 2
        assert sm.ed_exit is not sm.ed_before
        assert sm.ed_after is not sm.ed_before

    def test_direct_sync_event_data_identity_without_final_state_and_parallel_cond_reuse(self):
        class DirectMicrostepSC(StateChart):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2, cond="check_go") | s2.to(s1)

            def check_go(self, event_data):
                event_data.from_cond = 7
                return True

            def before_go(self, event_data):
                assert event_data.from_cond == 7
                event_data.t0 = 99
                event_data.trigger_data.kwargs["extra"] = "hello"
                self.ed_before = event_data

            def on_go(self, event_data):
                assert event_data is self.ed_before
                assert event_data.t0 == 99

            def on_enter_s2(self, extra="missing"):
                self.seen_enter = extra

        sm = DirectMicrostepSC()
        sm.go()
        assert sm.seen_enter == "hello"

        class ParallelParamCondSC(StateChart):
            class par(State.Parallel, initial=True):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    a2 = State()
                    step = a1.to(a2, cond="ok_a", on="record_step")

                class r2(State.Compound):
                    b1 = State(initial=True)
                    b2 = State()
                    step = b1.to(b2, cond="ok_b")

            def ok_a(self, event_data):
                event_data.trigger_data.kwargs["shared_kw"] = "kept"
                return True

            def ok_b(self, shared_kw="lost"):
                return shared_kw == "kept"

            def record_step(self, shared_kw="lost"):
                self.seen_kw = shared_kw

        smp = ParallelParamCondSC()
        smp.step()
        assert smp.seen_kw == "kept"
        assert {"a2", "b2"} <= set(smp.configuration_values)

    async def test_async_self_sending_and_self_raising_machines_yield_to_event_loop(self):
        class SelfSendingSC(StateChart):
            a = State(initial=True)
            done = State(final=True)
            loop_ev = a.to.itself(on="requeue")
            stop_ev = a.to(done)

            def __init__(self):
                self.turns = 0
                super().__init__()

            async def requeue(self):
                self.turns += 1
                await self.send("loop_ev")

        sm = SelfSendingSC()
        await sm.activate_initial_state()

        async def stopper():
            while sm.turns < 3:
                await asyncio.sleep(0)
            sm._engine.stop()

        stopper_task = asyncio.create_task(stopper())
        await asyncio.wait_for(sm.send("loop_ev"), timeout=1.0)
        await stopper_task
        assert sm.turns == 3

        class SelfRaisingSC(StateChart):
            a = State(initial=True)
            kick = a.to.itself(on="reraise")

            def __init__(self):
                self.turns = 0
                super().__init__()

            async def reraise(self):
                self.turns += 1
                await self.raise_("kick")

        sm_int = SelfRaisingSC()
        await sm_int.activate_initial_state()

        async def internal_stopper():
            while sm_int.turns < 3:
                await asyncio.sleep(0)
            sm_int._engine.stop()

        int_stopper_task = asyncio.create_task(internal_stopper())
        await asyncio.wait_for(sm_int.send("kick"), timeout=1.0)
        await int_stopper_task
        assert sm_int.turns == 3

    @pytest.mark.skipif(not hasattr(inspect, "markcoroutinefunction"), reason="Python 3.12+")
    async def test_marked_coroutine_guard_returning_future_is_awaited(self):
        def guard_future_false():
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(False)
            return fut

        def guard_future_true():
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(True)
            return fut

        def guard_immediate_false():
            return False

        inspect.markcoroutinefunction(guard_future_false)
        inspect.markcoroutinefunction(guard_future_true)
        inspect.markcoroutinefunction(guard_immediate_false)

        class FutureGuardSC(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            blocked = s1.to(s2, cond=guard_future_false)
            blocked_imm_standalone = s1.to(s2, cond=guard_immediate_false)
            blocked_expr = s1.to(s2, cond="not g_true")
            blocked_imm = s1.to(s2, cond="not g_imm_false and g_false")
            allowed = s1.to(s2, cond=guard_future_true)

            g_true = staticmethod(guard_future_true)
            g_false = staticmethod(guard_future_false)
            g_imm_false = staticmethod(guard_immediate_false)

            async def on_enter_s2(self):
                pass

        sm = FutureGuardSC()
        await sm.activate_initial_state()
        await sm.send("blocked")
        assert sm.current_state_value == "s1"
        await sm.send("blocked_imm_standalone")
        assert sm.current_state_value == "s1"
        await sm.send("blocked_expr")
        assert sm.current_state_value == "s1"
        await sm.send("blocked_imm")
        assert sm.current_state_value == "s1"
        await sm.send("allowed")
        assert sm.current_state_value == "s2"

        class FutureGuardWithPrepareSC(FutureGuardSC):
            async def prepare_event(self):
                return {}

        sm_prep = FutureGuardWithPrepareSC()
        await sm_prep.activate_initial_state()
        await sm_prep.send("blocked")
        assert sm_prep.current_state_value == "s1"

    async def test_compiled_callback_coroutine_wrapper_awaits_future_across_versions(self):
        from statemachine.context_plan import compile_context_plan
        from statemachine.dispatcher import _CompiledCallback
        from statemachine.event_data import DispatchContext
        from statemachine.signature import SignatureAdapter

        def make_false_future():
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(False)
            return fut

        def make_immediate_false():
            return False

        sig_f = SignatureAdapter.from_callable(make_false_future)
        cb_f = _CompiledCallback(make_false_future, compile_context_plan(sig_f), is_coroutine=True)
        ctx = DispatchContext(FlatToggle())
        assert await cb_f._ctx_invoker(make_false_future, ctx) is False
        assert await cb_f() is False

        sig_i = SignatureAdapter.from_callable(make_immediate_false)
        cb_i = _CompiledCallback(
            make_immediate_false, compile_context_plan(sig_i), is_coroutine=True
        )
        assert cb_i._ctx_invoker(make_immediate_false, ctx) is False
        assert cb_i() is False

    @staticmethod
    def _build_concurrent_subclasses(mixin_cls: type, count: int) -> list[type[StateChart]]:
        classes: list[type[StateChart]] = []
        for idx in range(count):
            s1 = State(initial=True)
            s2 = State(final=True)
            ns: dict[str, object] = {"s1": s1, "s2": s2, "go": s1.to(s2)}
            if idx % 2 == 0:
                ns["on_enter_s1"] = lambda self: None
            classes.append(type(f"RealConcurrentSC_{idx}", (mixin_cls, StateChart), ns))
        return classes

    @staticmethod
    def _mutate_shared_classes(targets: tuple[type, ...], counter: int) -> None:
        attr = f"helper_{counter % 30}"
        old_attr = f"helper_{(counter + 15) % 30}"
        for target in targets:
            setattr(target, attr, counter)
            if hasattr(target, old_attr):
                delattr(target, old_attr)

    def test_concurrent_first_instantiation_does_not_fail_iterating_base_dict(self):
        class SharedMixin:
            pass

        class SharedModel:
            state = None

        real_subclasses = self._build_concurrent_subclasses(SharedMixin, 40)
        targets = (SharedMixin, SharedModel)
        errors: list[BaseException] = []
        stop = threading.Event()
        barrier = threading.Barrier(5)

        def mutator():
            barrier.wait()
            counter = 0
            while not stop.is_set():
                self._mutate_shared_classes(targets, counter)
                counter += 1

        def builder(slice_classes: list[type[StateChart]]):
            barrier.wait()
            try:
                for idx, cls in enumerate(slice_classes):
                    cls(model=SharedModel() if idx % 2 == 0 else None)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        prev_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-5)
        try:
            mut_thread = threading.Thread(target=mutator)
            workers = [
                threading.Thread(target=builder, args=(real_subclasses[i::4],)) for i in range(4)
            ]
            mut_thread.start()
            for w in workers:
                w.start()
            for w in workers:
                w.join()
            stop.set()
            mut_thread.join()
        finally:
            sys.setswitchinterval(prev_interval)

        assert errors == []

    def test_prequeued_external_event_runs_before_direct_dispatch_in_fifo_order(self):
        order: list[str] = []

        class OrderSM(StateMachine):
            s1 = State(initial=True)
            x = s1.to.itself(on="on_x")
            y = s1.to.itself(on="on_y")

            def on_x(self):
                order.append("x")

            def on_y(self):
                order.append("y")

        sm = OrderSM()
        sm._engine.put(sm.x.build_trigger(machine=sm))
        sm.y()
        assert order == ["x", "y"]

    def test_dekker_drain_prevents_stranding_event_queued_before_lock_release(self):
        class StepSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            s3 = State(final=True)
            step_a = s1.to(s2)
            step_b = s2.to(s3)

        sm = StepSM()
        window_open = threading.Event()
        contender_done = threading.Event()
        orig_reset = sm._engine._reset_ctx
        intercepted = False

        def hooked_reset():
            nonlocal intercepted
            orig_reset()
            if not intercepted:
                intercepted = True
                window_open.set()
                contender_done.wait(timeout=2.0)

        sm._engine._reset_ctx = hooked_reset  # type: ignore[method-assign]

        def contender():
            assert window_open.wait(timeout=2.0)
            sm.step_b()
            contender_done.set()

        t = threading.Thread(target=contender)
        t.start()
        sm.step_a()
        t.join(timeout=2.0)
        sm._engine._reset_ctx = orig_reset  # type: ignore[method-assign]

        assert sm.current_state_value == "s3"
        assert sm._engine.external_queue.is_empty()

    def test_queues_cleared_after_unhandled_errors_across_all_sync_paths(self):
        class ClearOnErrorSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            s3 = State(final=True)
            bad_on = s1.to(s2, on="queue_and_raise_runtime")
            bad_on_def = s1.to(s2, on="queue_and_raise_def")
            bad_after = s1.to(s2, after="queue_and_raise_runtime")
            bad_after_def = s2.to(s1, after="queue_and_raise_def")
            poison = s1.to(s3) | s2.to(s3)
            ok = s1.to(s2) | s2.to(s1)

            def queue_and_raise_runtime(self):
                self.raise_("poison")
                raise RuntimeError("boom")

            def queue_and_raise_def(self):
                self.raise_("poison")
                raise InvalidDefinition("bad def")

        sm = ClearOnErrorSM()
        with pytest.raises(RuntimeError, match="boom"):
            sm.bad_on()
        assert sm._engine.internal_queue.is_empty()
        sm.ok()
        assert sm.current_state_value == "s2"
        sm.ok()
        assert sm.current_state_value == "s1"

        with pytest.raises(InvalidDefinition, match="bad def"):
            sm.bad_on_def()
        assert sm._engine.internal_queue.is_empty()
        sm.ok()
        assert sm.current_state_value == "s2"
        sm.ok()
        assert sm.current_state_value == "s1"

        with pytest.raises(RuntimeError, match="boom"):
            sm.bad_after()
        assert sm._engine.internal_queue.is_empty()
        assert sm.current_state_value == "s2"

        with pytest.raises(InvalidDefinition, match="bad def"):
            sm.bad_after_def()
        assert sm._engine.internal_queue.is_empty()
        assert sm.current_state_value == "s1"

        class ClearWithPrepareSM(ClearOnErrorSM):
            def prepare_event(self):
                return {}

        sm_prep = ClearWithPrepareSM()
        with pytest.raises(RuntimeError, match="boom"):
            sm_prep.bad_on()
        assert sm_prep._engine.internal_queue.is_empty()
        sm_prep.ok()
        assert sm_prep.current_state_value == "s2"

    def test_error_execution_self_transition_raising_does_not_infinite_loop(self):
        class SelfErrorHandlerSC(StateChart):
            s1 = State(initial=True)
            error_execution = s1.to(s1, on="broken_handler")

            def __init__(self):
                self.calls = 0
                super().__init__()

            def broken_handler(self):
                self.calls += 1
                if self.calls > 5:  # pragma: no cover
                    raise InvalidDefinition("infinite loop in error.execution")
                raise RuntimeError("handler failed")

        sm = SelfErrorHandlerSC()
        sm.send("error.execution")
        assert sm.calls == 1
        assert sm.current_state_value == "s1"

    def test_subclass_model_property_and_custom_setattr_work_in_init(self):
        class CustomModel:
            state = None

        class PropertyModelSC(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            go = s1.to(s2)

            def __init__(self):
                object.__setattr__(self, "_seen_attrs", [])
                super().__init__(model=CustomModel())

            @property
            def model(self):
                return self._backing_model

            @model.setter
            def model(self, value):
                self._backing_model = value

            def __setattr__(self, name, value):
                self._seen_attrs.append(name)
                super().__setattr__(name, value)

        sm = PropertyModelSC()
        assert isinstance(sm.model, CustomModel)
        assert {"model", "state_field", "_engine"} <= set(sm._seen_attrs)
        assert sm.current_state_value == "s1"
        sm.go()
        assert sm.current_state_value == "s2"

    def test_add_listener_during_callback_does_not_invoke_current_callback_twice(self):
        calls: list[str] = []

        class HighPriorityListener:
            def on_transition(self):
                calls.append("listener_generic")

        class DynamicAddSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            go = s1.to(s2) | s2.to(s1)

            def __init__(self):
                self._added = False
                super().__init__()

            def on_go(self):
                calls.append("on_go")
                if not self._added:
                    self._added = True
                    self.add_listener(HighPriorityListener())

        sm = DynamicAddSM()
        sm.go()
        assert calls == ["on_go"]
        sm.go()
        assert calls == ["on_go", "listener_generic", "on_go"]

    async def test_async_macrostep_yields_before_guard_evaluation_without_stale_guard_race(self):
        shared = {"tokens": 4}
        trace: list[int] = []

        class TokenConsumerSC(StateChart):
            a = State(initial=True)
            b = State()
            run = a.to(b)
            use = b.to(b, cond="has_tokens", on="consume")

            async def has_tokens(self):
                return shared["tokens"] > 0

            async def consume(self):
                shared["tokens"] -= 1
                trace.append(shared["tokens"])

            async def on_enter_b(self):
                if shared["tokens"] > 0:
                    await self.raise_("use")

        async def competitor():
            while shared["tokens"] > 0:
                shared["tokens"] -= 1
                await asyncio.sleep(0)

        sm = TokenConsumerSC()
        await sm.activate_initial_state()
        comp_task = asyncio.create_task(competitor())
        await sm.run()
        await comp_task
        assert all(val >= 0 for val in trace)

    async def test_async_macrostep_stops_cleanly_on_running_false_during_yield(self):
        stop_trace: list[str] = []
        stop_tasks: list[asyncio.Task[None]] = []

        class StopMidMacrostepSC(StateChart):
            a = State(initial=True)
            b = State()
            c = State()
            d = State(final=True)
            start_chain = a.to(b)
            step1 = b.to(c)
            step2 = c.to(d, on="record_d")

            async def record_d(self):
                stop_trace.append("d")

            async def on_enter_b(self):
                stop_trace.append("b")
                await self.raise_("step1")

            async def on_enter_c(self):
                stop_trace.append("c")

                async def stopper():
                    self._engine.running = False

                stop_tasks.append(asyncio.create_task(stopper()))
                await self.raise_("step2")

        sm_stop = StopMidMacrostepSC()
        await sm_stop.activate_initial_state()
        await sm_stop.start_chain()
        await asyncio.gather(*stop_tasks)
        assert stop_trace == ["b", "c"]

    def test_send_with_str_enum_does_not_corrupt_bound_event_cache(self):
        class ActionEnum(str, Enum):
            TOGGLE = "toggle"

        sm = FlatStateChart()
        sm.send(ActionEnum.TOGGLE)
        sm.toggle()
        assert sm.current_state_value == "on"

    async def test_model_reassignment_updates_injected_model_in_sync_and_async(self, sm_runner):
        class BoxModel:
            state = None

            def __init__(self, tag: int):
                self.tag = tag

        seen: list[tuple[int, int, int]] = []

        class ModelSwapSC(StateChart):
            a = State(initial=True)
            b = State()
            go = a.to(b, on="check_model") | b.to(a, on="check_model")

            def check_model(self, model, event_data):
                seen.append((model.tag, self.model.tag, event_data.trigger_data.model.tag))

        sm = await sm_runner.start(ModelSwapSC, model=BoxModel(1))
        await sm_runner.send(sm, "go")
        next_model = BoxModel(2)
        next_model.state = "b"
        sm.model = next_model
        sm._config._model = next_model
        await sm_runner.send(sm, "go")
        assert seen == [(1, 1, 1), (2, 2, 2)]

    def test_reading_bound_event_and_events_before_super_init(self):
        class EarlyAccessSC(FlatStateChart):
            def __init__(self):
                self.early_toggle = self.toggle
                self.early_event_ids = [e.id for e in self.events]
                super().__init__()

        sm = EarlyAccessSC()
        assert sm.early_event_ids == ["toggle"]
        sm.early_toggle()
        assert sm.current_state_value == "on"

    def test_partial_external_model_state_exits_only_active_states(self):
        def make_nested_chart():
            exited: list[str] = []

            class NestedSC(StateChart):
                class A(State.Compound, initial=True):
                    class B(State.Compound, initial=True):
                        b1 = State(initial=True)
                        b2 = State()
                        step = b1.to(b2)

                    C = State()
                    go = B.b1.to(C)

                D = State()
                leave_root = A.B.b1.to(D)
                back = A.to(D) | D.to(A)

                def on_exit_state(self, state):
                    exited.append(state.id)

            return NestedSC, exited

        for raw_init, ev, expected_exits, expected_cfg in [
            ("b1", "go", ["b1"], ["C"]),
            (OrderedSet(["A", "b1"]), "go", ["b1"], ["A", "C"]),
            ({"A", "b1"}, "go", ["b1"], ["A", "C"]),
            (OrderedSet(["A", "B", "b1", "b2"]), "go", ["b2", "b1", "B"], ["A", "C"]),
            (OrderedSet(["A", "B", "b1", "D"]), "leave_root", ["D", "b1", "B", "A"], ["D"]),
            (OrderedSet(["A", "B", "b1"]), "leave_root", ["b1", "B", "A"], ["D"]),
            ({"A", "B", "b1"}, "leave_root", ["b1", "B", "A"], ["D"]),
        ]:
            NestedSC, exited = make_nested_chart()

            class ExtModel:
                state = copy.deepcopy(raw_init)

            sm = NestedSC(ExtModel())
            sm.send(ev)
            assert exited == expected_exits
            assert sorted(sm.configuration_values) == expected_cfg

        NestedSC, exited_set = make_nested_chart()

        class ExtraSetModel:
            state = {"A", "B", "b1", "D"}

        sm_extra = NestedSC(ExtraSetModel())
        sm_extra.send("leave_root")
        assert set(exited_set) == {"b1", "B", "D", "A"}
        assert sorted(sm_extra.configuration_values) == ["D"]

        NestedSC, exited_domain_set = make_nested_chart()

        class ExtraDomainSetModel:
            state = {"A", "B", "b1", "b2"}

        sm_domain_extra = NestedSC(ExtraDomainSetModel())
        sm_domain_extra.send("go")
        assert set(exited_domain_set) == {"b1", "b2", "B"}
        assert sorted(sm_domain_extra.configuration_values) == ["A", "C"]

        NestedSC, _ = make_nested_chart()
        plan = NestedSC._compiled.transition_plan(NestedSC.A.B.b1.transitions[0])
        assert plan is not None
        assert _static_exit_matches_raw(plan, None) is False

    def test_nested_compound_dynamic_exit_invalid_def_rollback_and_loop_dekker_drain(self):
        class SiblingCompoundNoCbSC(StateChart):
            class outer(State.Compound, initial=True):
                class p(State.Compound, initial=True):
                    x = State(initial=True)

                q = State()
                leave = p.to(q)

            done = State(final=True)
            finish = outer.to(done)

        sm_dyn = SiblingCompoundNoCbSC()
        sm_dyn.leave()
        assert set(sm_dyn.configuration_values) == {"outer", "q"}

        class EnterInvalidDefSM(StateMachine):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)

            def on_enter_b(self):
                raise InvalidDefinition("invalid in enter")

        sm_inv = EnterInvalidDefSM()
        with pytest.raises(InvalidDefinition, match="invalid in enter"):
            sm_inv.go()
        assert sm_inv.current_state_value == "a"

        class QueuedStepSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            s3 = State(final=True)
            step_a = s1.to(s2)
            step_b = s2.to(s3)

            def prepare_event(self):
                return {}

        sm_loop = QueuedStepSM()
        window_open = threading.Event()
        contender_done = threading.Event()
        orig_reset = sm_loop._engine._reset_ctx
        intercepted = False

        def hooked_reset():
            nonlocal intercepted
            orig_reset()
            if not intercepted:
                intercepted = True
                window_open.set()
                contender_done.wait(timeout=2.0)

        sm_loop._engine._reset_ctx = hooked_reset  # type: ignore[method-assign]

        def contender():
            assert window_open.wait(timeout=2.0)
            sm_loop.step_b()
            contender_done.set()

        worker = threading.Thread(target=contender)
        worker.start()
        sm_loop.step_a()
        worker.join(timeout=2.0)
        sm_loop._engine._reset_ctx = orig_reset  # type: ignore[method-assign]

        assert sm_loop.current_state_value == "s3"
        assert sm_loop._engine.external_queue.is_empty()


class TestFastPathVsReferenceEquivalence:
    @staticmethod
    def _make_callback_mixin(log: list[str]):
        class CallbackMixin:
            def allow(self, amount: int = 1):
                log.append(f"cond:{amount}")
                return amount > 0

            def b_adv(self, amount: int = 1):
                log.append(f"before:{amount}")

            def o_adv(self, amount: int = 1, source=None, target=None):
                log.append(f"on:{source.id}->{target.id}:{amount}")
                return amount * 10

            def a_adv(self, state=None):
                log.append(f"after:{state.id}")

            def o_ping(self):
                log.append("ping")

            def o_bounce(self):
                log.append("bounce")

            def o_park(self):
                log.append("park")

            def o_hop(self):
                log.append("hop")

        return CallbackMixin

    @staticmethod
    def _make_lifecycle_mixin(log: list[str], async_mode: bool) -> type:
        if async_mode:

            class AsyncHooks:
                async def on_enter_state(self, state):
                    log.append(f"+{state.id}")

                async def on_exit_state(self, state):
                    log.append(f"-{state.id}")

            return AsyncHooks

        class SyncHooks:
            def on_enter_state(self, state):
                log.append(f"+{state.id}")

            def on_exit_state(self, state):
                log.append(f"-{state.id}")

        return SyncHooks

    @classmethod
    def _build_reference_chart(cls, base_cls: type[StateChart], async_mode: bool, log: list[str]):
        mixin = cls._make_callback_mixin(log)
        hooks = cls._make_lifecycle_mixin(log, async_mode)

        class EquivalenceChart(hooks, mixin, base_cls):  # type: ignore[valid-type, misc]
            class outer(State.Compound, initial=True):
                class inner(State.Compound, initial=True):
                    s1 = State(initial=True)
                    s2 = State()
                    sh = HistoryState()
                    advance = s1.to(s2, cond="allow", before="b_adv", on="o_adv", after="a_adv")
                    ping = s2.to.itself(internal=True, on="o_ping")
                    bounce = s2.to.itself(on="o_bounce")

                dh = HistoryState(type="deep")
                s3 = State()
                hop = inner.s2.to(s3, on="o_hop")
                restore_shallow = s3.to(inner.sh)

            parked = State()
            park = outer.inner.s2.to(parked, on="o_park")
            resume_deep = parked.to(outer.dh)

        return EquivalenceChart

    @pytest.mark.parametrize("base_cls", [StateMachine, StateChart, UMLStateMachine])
    def test_fast_path_matches_forced_fallback_microstep_and_async_engine(
        self, base_cls: type[StateChart], monkeypatch: pytest.MonkeyPatch
    ):
        def run_sync(force_fallback: bool):
            log: list[str] = []
            cls = self._build_reference_chart(base_cls, async_mode=False, log=log)
            if force_fallback:
                monkeypatch.setattr(
                    SyncEngine,
                    "_direct_single_transition",
                    lambda self_eng, tr, bev, _rv, _reg, a, kw: self_eng._fallback_microstep(
                        [tr], bev, a, kw
                    ),
                )
            sm = cls()
            r_blocked = (
                sm.send("advance", amount=0)
                if sm.allow_event_without_transition
                else "strict_skip"
            )
            if not sm.allow_event_without_transition:
                with pytest.raises(TransitionNotAllowed):
                    sm.send("advance", amount=0)
            r_adv = sm.send("advance", amount=3)
            sm.ping()
            sm.bounce()
            sm.park()
            hist_snap = {k: [s.id for s in v] for k, v in sm.history_values.items()}
            sm.resume_deep()
            sm.hop()
            sm.restore_shallow()
            return (
                r_blocked,
                r_adv,
                log,
                sorted(sm.configuration_values),
                hist_snap,
            )

        fast_outcome = run_sync(force_fallback=False)
        fallback_outcome = run_sync(force_fallback=True)
        assert fast_outcome == fallback_outcome

        async def run_async():
            log: list[str] = []
            cls = self._build_reference_chart(base_cls, async_mode=True, log=log)
            sm = cls()
            await sm.activate_initial_state()
            r_blocked = (
                await sm.send("advance", amount=0)
                if sm.allow_event_without_transition
                else "strict_skip"
            )
            if not sm.allow_event_without_transition:
                with pytest.raises(TransitionNotAllowed):
                    await sm.send("advance", amount=0)
            r_adv = await sm.send("advance", amount=3)
            await sm.ping()
            await sm.bounce()
            await sm.park()
            hist_snap = {k: [s.id for s in v] for k, v in sm.history_values.items()}
            await sm.resume_deep()
            await sm.hop()
            await sm.restore_shallow()
            return (
                r_blocked,
                r_adv,
                log,
                sorted(sm.configuration_values),
                hist_snap,
            )

        async_outcome = asyncio.run(run_async())
        assert fast_outcome == async_outcome
