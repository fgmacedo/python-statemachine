import gc
import itertools
import threading
import weakref

import pytest
from statemachine.callbacks import CallbackGroup
from statemachine.callbacks import CallbackPriority
from statemachine.callbacks import CallbacksExecutor
from statemachine.callbacks import CallbackSpec
from statemachine.callbacks import CallbackSpecList
from statemachine.context_plan import compile_context_plan
from statemachine.dispatcher import attr_method
from statemachine.dispatcher import callable_method
from statemachine.event_data import BASE_DI_ATTRS
from statemachine.event_data import CONFIG_DI_ATTRS
from statemachine.event_data import EMPTY_KWARGS
from statemachine.event_data import DispatchContext
from statemachine.event_data import EventData
from statemachine.exceptions import InvalidDefinition
from statemachine.orderedset import OrderedSet
from statemachine.signature import SignatureAdapter

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine


class _SimpleToggle(StateMachine):
    off = State(initial=True)
    on = State()
    toggle = off.to(on) | on.to(off)


def _make_oracle_and_compiled_runners():
    sm = _SimpleToggle()
    s_off = sm.states_map["off"]
    s_on = sm.states_map["on"]
    tr = s_off.transitions[0]
    bound_ev = sm._bind_event(next(iter(tr.events)))

    def run_oracle(func, user_args, user_kwargs, has_configs: bool):
        td = bound_ev.build_trigger(*user_args, machine=sm, **user_kwargs)
        ed = EventData(trigger_data=td, transition=tr)
        ed.state = s_on
        ed.source = s_off
        ed.target = s_on
        ext_kw = ed.extended_kwargs
        if has_configs:
            ext_kw["previous_configuration"] = OrderedSet([s_off])
            ext_kw["new_configuration"] = OrderedSet([s_on])
        sig = SignatureAdapter.from_callable(func)
        try:
            bound = sig.bind_expected(*td.args, **ext_kw)
            return ("ok", func(*bound.args, **bound.kwargs))
        except TypeError as err:
            return ("err", str(err))

    def run_compiled(func, user_args, user_kwargs, has_configs: bool):
        wrapped = callable_method(func)
        ctx = DispatchContext(sm)
        ctx.set_payload(bound_ev, user_args, user_kwargs)
        ctx.set_transition(tr, target=s_on, source=s_off)
        ctx.state = s_on
        if has_configs:
            ctx.previous_configuration = OrderedSet([s_off])
            ctx.new_configuration = OrderedSet([s_on])
            ctx.has_configs = True
        try:
            return ("ok", wrapped._plan.ctx_invoker(wrapped._fn, ctx))  # type: ignore[attr-defined]
        except TypeError as err:
            return ("err", str(err))

    return run_oracle, run_compiled


class TestCompiledContextPlanEquivalence:
    def test_di_and_user_signature_equivalence(self):
        run_oracle, run_compiled = _make_oracle_and_compiled_runners()
        test_sources = [
            "lambda: ()",
            "lambda state: state",
            "lambda state, event: (state, event)",
            "lambda source, target, model, machine, transition: "
            "(source, target, model, machine, transition)",
            "lambda *, state, event: (state, event)",
            "lambda amount: amount",
            "lambda amount=10: amount",
            "lambda amount, currency='USD': (amount, currency)",
            "lambda amount=1, currency='USD': (amount, currency)",
            "lambda amount, state: (amount, state)",
            "lambda amount=1, state=None: (amount, state)",
            "lambda state, amount: (state, amount)",
            "lambda state, amount=5: (state, amount)",
            "lambda state, /, amount=1: (state, amount)",
            "lambda a, /, b, *, state, c=9: (a, b, state, c)",
            "lambda a, event_data: (a, event_data.state)",
            "lambda a=1, /, b=2, *, c=3, event_data=None, previous_configuration=None: "
            "(a, b, c, event_data.state, previous_configuration)",
            "lambda previous_configuration=None, b=2: (previous_configuration, b)",
            "lambda *args: args",
            "lambda a, *args, state: (a, args, state)",
            "lambda a=1, *args, b=2, event_data=None, new_configuration=None: "
            "(a, args, b, event_data.state, new_configuration)",
            "lambda **kwargs: sorted(kwargs.keys())",
            "lambda amount, state, **kwargs: (amount, state, sorted(kwargs.keys()))",
        ]
        call_shapes = [
            ((), {}),
            ((100,), {}),
            ((100, "BRL"), {}),
            ((100, "BRL", "extra"), {}),
            ((), {"amount": 50}),
            ((), {"currency": "EUR"}),
            ((), {"amount": 50, "currency": "EUR"}),
            ((100,), {"amount": 99}),
            ((100, 200), {"state": "BOGUS", "currency": "EUR"}),
            ((), {"a": 1, "b": 2, "c": 3, "previous_configuration": "USER_CFG"}),
            ((), {"b": 7, "new_configuration": "USER_NEW"}),
        ]

        for src in test_sources:
            fn = eval(src)
            for uargs, ukw in call_shapes:
                for has_cfg in (False, True):
                    assert run_oracle(fn, uargs, ukw, has_cfg) == run_compiled(
                        fn, uargs, ukw, has_cfg
                    ), (src, uargs, ukw, has_cfg)

    def test_exhaustive_matrix_signature_equivalence(self):
        run_oracle, run_compiled = _make_oracle_and_compiled_runners()
        for po, reg, ko in itertools.product(range(3), repeat=3):
            for has_a, has_kw, has_def in itertools.product((False, True), repeat=3):
                default = "=None" if has_def else ""
                p_names = [f"p{i}" for i in range(po)]
                r_names = ["state", "r1"] if reg == 2 else ["r0"] if reg == 1 else []
                k_names = ["event", "k1"] if ko == 2 else ["k0"] if ko == 1 else []
                parts = [f"{n}{default}" for n in p_names]
                if p_names:
                    parts.append("/")
                parts += [f"{n}{default}" for n in r_names]
                if has_a:
                    parts.append("*args")
                elif k_names:
                    parts.append("*")
                parts += [f"{n}{default}" for n in k_names]
                if has_kw:
                    parts.append("**kwargs")
                src = (
                    f"lambda {', '.join(parts)}: tuple("
                    "(k, sorted(v.keys()) if isinstance(v, dict) else v) "
                    "for k, v in locals().items())"
                )
                fn = eval(src)
                for uargs in ((), (1,), (1, 2), (1, 2, 3, 4)):
                    for ukw in ({}, {"r0": "x", "r1": "y"}, {"k0": "k", "k1": "k2"}):
                        assert run_oracle(fn, uargs, ukw, False) == run_compiled(
                            fn, uargs, ukw, False
                        ), (src, uargs, ukw)

    def test_compiled_plan_cache_hit_and_different_key(self):
        def sample(a, state):
            return a, state

        sig = SignatureAdapter.from_callable(sample)
        p1 = compile_context_plan(sig, BASE_DI_ATTRS, CONFIG_DI_ATTRS, "event_data")
        p2 = compile_context_plan(sig, BASE_DI_ATTRS, CONFIG_DI_ATTRS, "event_data")
        assert p1 is p2

        p3 = compile_context_plan(sig, frozenset({"a"}))
        assert p3 is not p1

    def test_signature_adapter_and_plan_collect_without_cyclic_gc(self):
        gc.collect()
        was_enabled = gc.isenabled()
        gc.disable()
        try:

            def dynamic_fn(a, state, **kwargs):
                return a, state, kwargs

            sig = SignatureAdapter.from_callable(dynamic_fn)
            plan = compile_context_plan(sig)
            fn_ref = weakref.ref(dynamic_fn)
            sig_ref = weakref.ref(sig)
            plan_ref = weakref.ref(plan)

            del plan
            del sig
            del dynamic_fn

            assert fn_ref() is None
            assert sig_ref() is None
            assert plan_ref() is None
        finally:
            if was_enabled:
                gc.enable()

    def test_compiled_callback_doc_and_attr_callback_invoker(self):
        def documented():
            """Doc text."""
            return 7

        wrapped = callable_method(documented)
        assert wrapped.__doc__ == "Doc text."
        assert wrapped() == 7

        class Box:
            flag = True

        attr_cb = attr_method("flag", Box())
        assert attr_cb() is True
        assert attr_cb._ctx_invoker(attr_cb, None) is True  # type: ignore[attr-defined]

    def test_dispatch_context_eventless_and_event_data_reset(self):
        sm = _SimpleToggle()
        tr = sm.states_map["off"].transitions[0]
        ctx = DispatchContext(sm)
        ctx.set_transition(tr)
        td = ctx.get_trigger_data()
        assert td.event is None
        ed1 = ctx.get_event_data()
        ed2 = ctx.get_event_data()
        assert ed1 is ed2

        ctx.set_transition(tr, target=sm.states_map["on"])
        assert ctx._event_data is None
        ed3 = ctx.get_event_data()
        assert ed3 is not ed1
        assert ed3.state == sm.states_map["on"]

        ctx.previous_configuration = OrderedSet([sm.states_map["off"]])
        ctx.new_configuration = OrderedSet([sm.states_map["on"]])
        ctx.has_configs = True
        ext = ctx.build_extended_kwargs()
        assert ext["previous_configuration"] == ctx.previous_configuration
        assert ext["new_configuration"] == ctx.new_configuration

        ctx.set_transition(tr)
        assert ctx.get_event_data() is ed1

        ctx.set_payload(sm._bind_event(next(iter(tr.events))), (), EMPTY_KWARGS)
        ctx.get_trigger_data().kwargs["added"] = 99
        assert EMPTY_KWARGS == {}
        assert ctx.kwargs == {"added": 99}

        ctx.reset_payload()
        ctx.set_transition(tr)
        ctx.get_trigger_data().kwargs["added_eventless"] = 123
        assert EMPTY_KWARGS == {}
        assert ctx.kwargs == {"added_eventless": 123}

    def test_keyword_only_parameter_order_does_not_collide_in_plan_cache(self):
        class KwOrderSM(StateChart):
            s1 = State(initial=True)
            s2 = State()
            go1 = s1.to(s2, on="cb_ab")
            go2 = s2.to(s1, on="cb_ba")

            def cb_ab(self, *, a="def_a", b="def_b"):
                return (a, b)

            def cb_ba(self, *, b="def_b", a="def_a"):
                return (a, b)

        sm = KwOrderSM()
        assert sm.go1("excess", a="A", b="B") == ("def_a", "B")
        assert sm.go2("excess", a="A", b="B") == ("A", "def_b")

    def test_event_data_kwargs_derived_from_base_di_attrs(self):
        from statemachine.event import _event_data_kwargs

        assert _event_data_kwargs == (BASE_DI_ATTRS | {"event_data"})


class TestCallbackSpecListMaterializeThreadSafety:
    def test_concurrent_materialize_runs_setup_once_and_sees_populated_items(self):
        spec_list = CallbackSpecList()
        calls = 0
        entered = threading.Event()
        release = threading.Event()

        def setup(_owner):
            nonlocal calls
            calls += 1
            entered.set()
            release.wait(timeout=2.0)
            spec_list._add_convention("on_enter_s1", CallbackGroup.ENTER, CallbackPriority.GENERIC)

        spec_list.defer_setup(setup, object())

        observed: list[int] = []
        n_threads = 8
        barrier = threading.Barrier(n_threads)

        def worker():
            barrier.wait()
            observed.append(len(spec_list.items))

        threads = [threading.Thread(target=worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        assert entered.wait(timeout=2.0)
        release.set()
        for t in threads:
            t.join()

        assert calls == 1
        assert observed == [1] * n_threads
        spec_list._materialize()
        assert calls == 1


class TestCallbacksExecutorCtx:
    async def test_custom_condition_and_error_paths(self):
        sm = _SimpleToggle()
        tr = sm.states_map["off"].transitions[0]
        ev = sm._bind_event(next(iter(tr.events)))
        ctx = DispatchContext(sm)
        ctx.set_payload(ev, (), {})
        ctx.set_transition(tr)

        errors: list[Exception] = []

        def plain_cb(*args, **kwargs):
            return kwargs["state"].id

        def failing_cb(*args, **kwargs):
            raise RuntimeError("boom")

        def cond_false(*args, **kwargs):
            return False

        def cond_true(*args, **kwargs):
            return True

        ex = CallbacksExecutor()
        ex.add(
            "skip_cond",
            CallbackSpec("skip_cond", CallbackGroup.ON, cond=cond_false),
            lambda: plain_cb,
        )
        ex.add(
            "match_cond",
            CallbackSpec("match_cond", CallbackGroup.ON, cond=cond_true),
            lambda: plain_cb,
        )
        ex.add(
            "unmatched_ev",
            CallbackSpec(
                "unmatched_ev", CallbackGroup.ON, cond=sm._bind_event(Event("other")).is_same_event
            ),
            lambda: plain_cb,
        )
        ex.add(
            "matched_ev",
            CallbackSpec("matched_ev", CallbackGroup.ON, cond=ev.is_same_event),
            lambda: plain_cb,
        )
        ex.add(
            "fail",
            CallbackSpec("fail", CallbackGroup.ON),
            lambda: failing_cb,
        )

        assert ex.call_ctx(ctx, on_error=errors.append) == ["off", "off"]
        assert len(errors) == 1

        errors.clear()
        assert await ex.async_call_ctx(ctx, on_error=errors.append) == ["off", "off"]
        assert len(errors) == 1

    async def test_async_call_ctx_empty_and_multi_without_error_handler(self):
        sm = _SimpleToggle()
        tr = sm.states_map["off"].transitions[0]
        ev = sm._bind_event(next(iter(tr.events)))
        ctx = DispatchContext(sm)
        ctx.set_payload(ev, (), {})
        ctx.set_transition(tr)

        def plain_cb(*args, **kwargs):
            return kwargs["state"].id

        ex_empty = CallbacksExecutor()
        ex_empty.add(
            "skip",
            CallbackSpec("skip", CallbackGroup.ON, cond=lambda *a, **k: False),
            lambda: plain_cb,
        )
        ex_empty.add(
            "skip_ev",
            CallbackSpec(
                "skip_ev", CallbackGroup.ON, cond=sm._bind_event(Event("other")).is_same_event
            ),
            lambda: plain_cb,
        )
        assert await ex_empty.async_call_ctx(ctx, on_error=None) == []

        ex_multi = CallbacksExecutor()
        ex_multi.add(
            "c1",
            CallbackSpec("c1", CallbackGroup.ON, cond=lambda *a, **k: True),
            lambda: plain_cb,
        )
        ex_multi.add(
            "c2",
            CallbackSpec("c2", CallbackGroup.ON, cond=ev.is_same_event),
            lambda: callable_method(lambda state: state.id),
        )
        assert await ex_multi.async_call_ctx(ctx, on_error=None) == ["off", "off"]

    async def test_all_ctx_and_async_all_ctx_errors_and_unless(self):
        sm = _SimpleToggle()
        tr = sm.states_map["off"].transitions[0]
        ev = sm._bind_event(next(iter(tr.events)))
        ctx = DispatchContext(sm)
        ctx.set_payload(ev, (), {})
        ctx.set_transition(tr)

        def failing_cb(*args, **kwargs):
            raise RuntimeError("boom")

        errors: list[Exception] = []
        ex_cond = CallbacksExecutor()
        ex_cond.add("bad", CallbackSpec("bad", CallbackGroup.COND), lambda: failing_cb)
        assert ex_cond.all_ctx(ctx, on_error=errors.append) is False
        assert len(errors) == 1
        with pytest.raises(RuntimeError, match="boom"):
            ex_cond.all_ctx(ctx, on_error=None)

        errors.clear()
        assert await ex_cond.async_all_ctx(ctx, on_error=errors.append) is False
        assert len(errors) == 1
        with pytest.raises(RuntimeError, match="boom"):
            await ex_cond.async_all_ctx(ctx, on_error=None)

        ex_unless = CallbacksExecutor()
        ex_unless.add(
            "u",
            CallbackSpec("u", CallbackGroup.COND, expected_value=False),
            lambda: callable_method(lambda amount: amount > 10),
        )
        ctx.set_payload(ev, (5,), {})
        assert await ex_unless.async_all_ctx(ctx, on_error=None) is True
        ctx.set_payload(ev, (20,), {})
        assert await ex_unless.async_all_ctx(ctx, on_error=None) is False


class TestDirectDispatchDIAndPayloads:
    async def test_order_lifecycle_non_atomic_statechart(self, sm_runner):
        class OrderSM(StateChart):
            allow_event_without_transition = False
            catch_errors_as_events = False

            waiting = State(initial=True)
            processing = State()
            shipping = State()
            completed = State(final=True)

            add_item = waiting.to(waiting)
            pay = waiting.to(processing, cond="enough") | waiting.to(waiting, unless="enough")
            process = processing.to(shipping, cond="paid_flag")
            ship = shipping.to(completed)

        class OrderModel:
            def __init__(self):
                self.total = 0
                self.payments = []
                self.paid_flag = False

            def enough(self, amount):
                return sum(self.payments) + amount >= self.total

            def before_add_item(self, amount):
                self.total += amount
                return self.total

            def on_pay(self, amount):
                self.payments.append(amount)
                return list(self.payments)

            def after_pay(self):
                self.paid_flag = True

        model = OrderModel()
        sm = await sm_runner.start(OrderSM, model=weakref.proxy(model))
        assert await sm_runner.send(sm, "add_item", amount=50) == 50
        assert await sm_runner.send(sm, "pay", amount=20) == [20]
        assert sm.waiting.is_active
        assert await sm_runner.send(sm, "pay", amount=30) == [20, 30]
        assert sm.processing.is_active
        await sm_runner.send(sm, "process")
        assert sm.shipping.is_active
        await sm_runner.send(sm, "ship")
        assert sm.completed.is_active
        assert sm.is_terminated

        sync_model = OrderModel()
        sync_sm = OrderSM(model=weakref.proxy(sync_model))
        assert sync_sm.add_item(50) == 50
        assert sync_sm.pay(20) == [20]
        assert sync_sm.waiting.is_active
        assert sync_sm.pay(30) == [20, 30]
        assert sync_sm.processing.is_active
        sync_sm.process()
        sync_sm.ship()
        assert sync_sm.is_terminated

    def test_non_atomic_flat_visibility(self):
        seen: list[tuple[str, set[str]]] = []

        class NonAtomicFlat(StateChart):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)

            def on_exit_a(self, machine):
                seen.append(("exit_a", set(machine.configuration_values)))

            def on_go(self, machine):
                seen.append(("on_go", set(machine.configuration_values)))

            def on_enter_b(self, machine):
                seen.append(("enter_b", set(machine.configuration_values)))

        sm = NonAtomicFlat()
        sm.go()
        assert seen == [("exit_a", {"a"}), ("on_go", set()), ("enter_b", {"b"})]

    def test_non_atomic_compound_callbacks_and_init(self):
        comp_log: list[str] = []

        class NonAtomicCompound(StateChart):
            class c1(State.Compound, initial=True):
                s1 = State(initial=True)
                s2 = State()
                step = s1.to(s2) | s2.to(s1)

            class c2(State.Compound):
                t1 = State()
                t2 = State()
                finish = t1.to(t2)

            c2.to(c2.t1, initial=True, on="on_init_c2")
            switch = c1.s1.to(c2)

            def on_exit_s1(self):
                comp_log.append("exit_s1_noarg")

            def on_exit_c1(self, source):
                comp_log.append(f"exit_{source.id}")

            def on_enter_c2(self):
                comp_log.append("enter_c2_noarg")

            def on_init_c2(self, event):
                comp_log.append(f"init_{event.id}")

            def on_enter_t1(self, target):
                comp_log.append(f"enter_{target.id}")

        sm2 = NonAtomicCompound()
        sm2.switch()
        assert comp_log == [
            "exit_s1_noarg",
            "exit_c1",
            "enter_c2_noarg",
            "init_switch",
            "enter_t1",
        ]
        assert set(sm2.configuration_values) == {"c2", "t1"}

    def test_non_atomic_final_donedata(self):
        class NonAtomicFinalDone(StateChart):
            class outer(State.Compound, initial=True):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b)

                def on_enter_b(self, val=0):
                    return {"result": val}

            done = State(final=True)
            done_state_outer = outer.to(done, on="capture")

            def __init__(self):
                self.captured = None
                super().__init__()

            def capture(self, result):
                self.captured = result

        sm = NonAtomicFinalDone()
        sm.go(val=99)
        assert sm.done.is_active
        assert sm.captured == 99

    def test_non_atomic_partial_exit_and_noarg_init(self):
        partial_exit_log: list[str] = []

        class NonAtomicPartialExit(StateChart):
            class c1(State.Compound, initial=True):
                s1 = State(initial=True)

            out = State()
            leave = c1.s1.to(out)
            back = out.to(c1)

            def on_exit_c1(self):
                partial_exit_log.append("exit_c1")

        sm_pe = NonAtomicPartialExit()
        sm_pe.leave()
        assert partial_exit_log == ["exit_c1"]

        init_seen: list[str] = []

        class NonAtomicNoargInit(StateChart):
            a = State(initial=True)

            class c(State.Compound):
                x = State()
                y = State()
                done_x = x.to(y) | y.to(x)

            c.to(c.x, initial=True, on="init_noarg")
            go = a.to(c)

            def init_noarg(self):
                init_seen.append("init_noarg")

        sm_ni = NonAtomicNoargInit()
        sm_ni.go()
        assert init_seen == ["init_noarg"]

    def test_previous_and_new_configuration_di_on_all_domains(self):
        records: list[tuple[set[str], set[str]]] = []

        class CfgDomains(StateMachine):
            class active(State.Parallel, initial=True):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    a2 = State()
                    step_r1 = a1.to(a2) | a2.to(a1)
                    noop = a1.to.itself(internal=True)

                class r2(State.Compound):
                    b1 = State(initial=True)

            idle = State()
            go_idle = active.to(idle)
            reenter = idle.to(active)

            def on_transition(self, previous_configuration, new_configuration):
                records.append(
                    (
                        {s.id for s in previous_configuration},
                        {s.id for s in new_configuration},
                    )
                )

        sm = CfgDomains()
        sm.noop()
        sm.step_r1()
        sm.go_idle()
        sm.reenter()

        assert records[0][0] == records[0][1]
        assert "a1" in records[1][0]
        assert "a2" in records[1][1]
        assert "b1" in records[1][1]
        assert records[2][1] == {"idle"}
        assert records[3][0] == {"idle"}
        assert records[3][1] == {"active", "r1", "a1", "r2", "b1"}

    def test_history_recording_in_direct_static_path(self):
        class RootHistSC(StateChart):
            s1 = State(initial=True)
            s2 = State()
            h = HistoryState()
            go = s1.to(s2) | s2.to(s1)

        sm_rh = RootHistSC()
        sm_rh.go()
        assert sm_rh.s2.is_active

        class RootHistCompSC(StateChart):
            class comp(State.Compound, initial=True):
                a = State(initial=True)
                b = State()
                h = HistoryState()
                step = a.to(b) | b.to(a)

            out = State()
            h_root = HistoryState()
            leave = comp.to(out)
            reenter = out.to(comp.h)

        sm_rhc = RootHistCompSC()
        sm_rhc.step()
        sm_rhc.leave()
        sm_rhc.reenter()
        assert "b" in sm_rhc.configuration_values

        log: list[str] = []

        class HistWithCbSC(StateChart):
            class comp(State.Compound, initial=True):
                a = State(initial=True)
                b = State()
                h = HistoryState()
                step = a.to(b) | b.to(a)

            out = State()
            leave = comp.to(out)
            reenter = out.to(comp.h)

            def on_step(self, tag="ok"):
                log.append(tag)

        sm_hc = HistWithCbSC()
        sm_hc.step("hi")
        assert log == ["hi"]
        sm_hc.leave()
        sm_hc.reenter()
        assert "b" in sm_hc.configuration_values

        class AtomicLeaveCompHist(StateChart):
            class comp(State.Compound, initial=True):
                a = State(initial=True)
                b = State()
                h = HistoryState()
                step = a.to(b)

            out = State()
            leave_from_b = comp.b.to(out)
            reenter = out.to(comp.h)

        sm_ah = AtomicLeaveCompHist()
        sm_ah.step()
        sm_ah.leave_from_b()
        sm_ah.reenter()
        assert "b" in sm_ah.configuration_values

    def test_parallel_final_and_initial_final_done_state_ordering(self):
        class ParallelFinalNoCb(StateChart):
            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    af = State(final=True)
                    finish_r1 = a1.to(af)

                class r2(State.Compound):
                    b1 = State(initial=True)
                    bf = State(final=True)
                    finish_r2 = b1.to(bf)

        sm_pf = ParallelFinalNoCb()
        sm_pf.finish_r1()
        assert not sm_pf.is_terminated
        sm_pf.finish_r2()
        assert sm_pf.is_terminated

        class ParallelFinalWithCb(StateMachine):
            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    af = State(final=True)
                    finish_r1 = a1.to(af)

                class r2(State.Compound):
                    b1 = State(initial=True)
                    bf = State(final=True)
                    finish_r2 = b1.to(bf)

            done = State(final=True)
            done_state_p = p.to(done, on="got_done")

            def __init__(self):
                self.payload = None
                super().__init__()

            def on_enter_af(self, val=1):
                return {"x": val}

            def on_enter_bf(self, val=2):
                return {"y": val}

            def got_done(self, x=0, y=0):
                self.payload = (x, y)

        sm_pfc = ParallelFinalWithCb()
        sm_pfc.finish_r1(val=10)
        sm_pfc.finish_r2(val=20)
        assert sm_pfc.done.is_active
        assert sm_pfc.payload == (0, 20)

        class CompWithFinalInit(StateChart):
            a = State(initial=True)

            class comp(State.Compound):
                done_inner = State(initial=True, final=True)

            go = a.to(comp)

        sm_cfi = CompWithFinalInit()
        sm_cfi.go()
        assert "done_inner" in sm_cfi.configuration_values

        order: list[str] = []

        class ParallelInitialFinalOrder(StateChart):
            idle = State(initial=True)

            class p(State.Parallel):
                class r1(State.Compound):
                    f1 = State(initial=True, final=True)

                class r2(State.Compound):
                    b1 = State(initial=True)
                    b2 = State()
                    b3 = State()

                    def on_enter_b1(self):
                        self.raise_("ev_r2")

                    done_state_r1 = b1.to(b2, on="on_done_r1")
                    ev_r2 = b1.to(b3, on="on_ev_r2")

            go = idle.to(p)
            reset = p.to(idle)

            def on_done_r1(self):
                order.append("done.state.r1")

            def on_ev_r2(self):
                order.append("ev_r2")

        sm_ord = ParallelInitialFinalOrder()
        sm_ord.go()
        assert order == ["done.state.r1"]
        assert "b2" in sm_ord.configuration_values

    def test_fallback_microstep_exception_and_invoke_in_static_path(self):
        class HistFailSM(StateMachine):
            class comp(State.Compound, initial=True):
                a = State(initial=True)
                h = HistoryState()

            out = State()
            leave = comp.to(out)
            restore = out.to(comp.h, on="boom")

            def boom(self):
                raise RuntimeError("hist_boom")

        sm_hf = HistFailSM()
        sm_hf.leave()
        with pytest.raises(RuntimeError, match="hist_boom"):
            sm_hf.restore()

        invoked_val: list[int] = []
        done_ev = threading.Event()

        class InvokeDirectSM(StateChart):
            s1 = State(initial=True)

            class comp(State.Compound):
                s2 = State(initial=True, invoke="worker")

            go = s1.to(comp) | comp.to(s1)

            def worker(self, num=0):
                invoked_val.append(num)
                done_ev.set()

        sm_inv = InvokeDirectSM()
        sm_inv.go(num=77)
        assert done_ev.wait(timeout=2.0)
        assert invoked_val == [77]

    def test_add_listener_invalidates_bound_plan_cache(self):
        seen: list[str] = []

        class ListenerTarget(StateMachine):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)

            def on_go(self):
                seen.append("base")

        class LateListener:
            def after_go(self, state):
                seen.append(f"late:{state.id}")

        sm = ListenerTarget()
        sm.go()
        assert seen == ["base"]

        sm.add_listener(LateListener())
        sm.go()
        assert seen == ["base", "base", "late:a"]

    def test_add_listener_mid_transition_refreshes_plan_and_prepare(self):
        seen: list[str] = []
        invoked = threading.Event()

        class DynamicListener:
            def prepare_event(self):
                seen.append("prepare")
                return {"tag": "from_prepare"}

            def on_enter_b(self, tag=""):
                seen.append(f"enter_b:{tag}")

            def on_invoke_b(self):
                invoked.set()

            def after_go(self, tag=""):
                seen.append(f"after_go:{tag}")

        class MidTransitionSM(StateChart):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)

            def before_go(self):
                seen.append("before_go")
                self.add_listener(DynamicListener())

            def on_go(self, tag="", new_configuration=None):
                assert new_configuration is not None
                seen.append(f"on_go:{tag}:{len(new_configuration)}")

        sm = MidTransitionSM()
        sm.go()
        assert invoked.wait(timeout=2.0)
        assert seen[0] == "before_go"
        assert "prepare" in seen
        assert "on_go:from_prepare:1" in seen
        assert "enter_b:from_prepare" in seen
        assert "after_go:from_prepare" in seen

    def test_error_handling_direct_path_with_payload_and_after_di(self):
        class ErrDirectSC(StateChart):
            atomic_configuration_update = True
            s1 = State(initial=True)
            s2 = State()
            err = State(final=True)
            fail_before = s1.to(s2, before="boom")
            fail_after = s1.to(s2, after="boom_after")
            error_execution = s1.to(err, on="record") | s2.to(err, on="record")

            def __init__(self):
                self.err_msg = None
                super().__init__()

            def boom(self, msg):
                raise RuntimeError(msg)

            def boom_after(self, state, msg):
                raise RuntimeError(f"{state.id}:{msg}")

            def record(self, error):
                self.err_msg = str(error)

        sm1 = ErrDirectSC()
        sm1.fail_before("b1")
        assert sm1.err.is_active
        assert sm1.err_msg == "b1"

        sm2 = ErrDirectSC()
        sm2.fail_after(msg="a2")
        assert sm2.err.is_active
        assert sm2.err_msg == "s2:a2"

        class StrictDirectSM(StateMachine):
            s1 = State(initial=True)
            s2 = State()
            fail_before_invalid = s1.to(s2, before="boom_invalid")
            fail_after_invalid = s1.to(s2, after="boom_invalid")
            fail_after_runtime = s1.to(s2, after="boom_runtime")
            reset = s2.to(s1)

            def boom_invalid(self, msg):
                raise InvalidDefinition(msg)

            def boom_runtime(self, msg):
                raise RuntimeError(msg)

        s3 = StrictDirectSM()
        with pytest.raises(InvalidDefinition, match="inv"):
            s3.fail_before_invalid("inv")
        assert s3.s1.is_active

        with pytest.raises(InvalidDefinition, match="inv2"):
            s3.fail_after_invalid("inv2")
        assert s3.s2.is_active
        s3.reset()

        with pytest.raises(RuntimeError, match="rt"):
            s3.fail_after_runtime("rt")
        assert s3.s2.is_active

    async def test_async_engine_di_and_payloads_and_prepare(self):
        class AsyncPaySM(StateMachine):
            pending = State(initial=True)
            paid = State()

            pay = pending.to(paid, validators="check_currency", cond="valid_amount")
            refund = paid.to(pending)

            def __init__(self):
                self.log: list[tuple] = []
                super().__init__()

            async def check_currency(self, currency="USD"):
                if currency not in ("USD", "BRL"):
                    raise ValueError("bad currency")

            async def valid_amount(self, amount, state):
                return amount > 0 and state.id == "pending"

            async def on_exit_pending(self, source):
                self.log.append(("exit", source.id))

            async def on_pay(self, amount, state, currency="USD"):
                self.log.append(("on", amount, currency, state.id))
                return amount

            def on_enter_paid(self, state, event):
                self.log.append(("enter", state.id, event.id))

        sm = AsyncPaySM()
        await sm.activate_initial_state()
        assert await sm.pay(50, currency="BRL") == 50
        assert sm.paid.is_active
        assert sm.log == [
            ("exit", "pending"),
            ("on", 50, "BRL", "pending"),
            ("enter", "paid", "pay"),
        ]

        class AsyncPrepSM(StateMachine):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)

            async def prepare_event(self, n=1):
                return {"tripled": n * 3}

            async def on_go(self, tripled, state):
                return tripled, state.id

        sm_p = AsyncPrepSM()
        await sm_p.activate_initial_state()
        assert await sm_p.go(n=4) == (12, "a")
        assert sm_p._callbacks.call("missing_key") == []
        assert await sm_p._callbacks.async_call("missing_key") == []

    async def test_async_validator_only_and_prepare_unmatched(self):
        class AsyncValOnlyAndPrepUnmatched(StateMachine):
            a = State(initial=True)
            b = State()
            c = State(final=True)
            go = a.to(b, validators="check_ev")
            b.to(c, event="f1 f2")

            async def check_ev(self, event):
                assert event == "go"

            async def before_f1(self, event):
                pass

        sm_v = AsyncValOnlyAndPrepUnmatched()
        await sm_v.activate_initial_state()
        await sm_v.send("go")
        assert sm_v.b.is_active

        class AsyncPrepUnmatchedBefore(StateMachine):
            a = State(initial=True)
            b = State(final=True)
            a.to(b, event="e1 e2", validators="check_ev")

            async def prepare_event(self):
                return {}

            async def check_ev(self, event):
                assert event == "e2"

            async def before_e1(self, event):
                pass

        sm_pu = AsyncPrepUnmatchedBefore()
        await sm_pu.activate_initial_state()
        await sm_pu.send("e2")
        assert sm_pu.b.is_active

    def test_queued_sync_validator_only_and_after_invalid_definition(self):
        seen: list[str] = []

        class QueuedValSM(StateChart):
            a = State(initial=True)
            b = State()
            c = State(final=True)
            step1 = a.to(b, validators="check_ev")
            step2 = b.to(c, after="bad_after")

            def check_ev(self, event):
                seen.append(str(event))

            def bad_after(self):
                raise InvalidDefinition("invalid after")

        sm = QueuedValSM()
        sm.send("step1", send_id="q1")
        assert sm.b.is_active
        assert seen == ["step1"]
        with pytest.raises(InvalidDefinition, match="invalid after"):
            sm.send("step2", send_id="q2")

        class QueuedPrepValSM(StateMachine):
            a = State(initial=True)
            b = State(final=True)
            step1 = a.to(b, validators="check_ev")

            def prepare_event(self):
                return {}

            def check_ev(self, event):
                seen.append(f"prep:{event}")

        sm_prep = QueuedPrepValSM()
        sm_prep.send("step1", send_id="q3")
        assert sm_prep.b.is_active
        assert seen[-1] == "prep:step1"


class TestDispatchContextPayloadReclamation:
    async def test_async_engine_releases_payload_without_gc(self):
        class Payload:
            pass

        class AsyncPayloadSM(StateMachine):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)

            async def on_go(self, item):
                return item is not None

        sm = AsyncPayloadSM()
        await sm.activate_initial_state()
        gc.collect()
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            obj = Payload()
            ref = weakref.ref(obj)
            assert await sm.go(item=obj) is True
            del obj
            assert ref() is None
        finally:
            if was_enabled:
                gc.enable()

    def test_sync_queued_eventless_and_init_release_payload_without_gc(self):
        class Payload:
            pass

        class SyncPayloadSM(StateMachine):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)

            def on_enter_a(self, init_data=None):
                return init_data is not None

            def on_go(self, item=None):
                return item is not None

        class EventlessPayloadSM(StateChart):
            a = State(initial=True)
            b = State()
            c = State()
            go = a.to(b)
            b.to(c)
            reset = c.to(a)

            def on_go(self, item=None):
                return item is not None

        gc.collect()
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            init_obj = Payload()
            init_ref = weakref.ref(init_obj)
            sm = SyncPayloadSM(init_data=init_obj)
            del init_obj
            assert init_ref() is None

            q_obj = Payload()
            q_ref = weakref.ref(q_obj)
            assert sm.send("go", item=q_obj, send_id="s1") is True
            del q_obj
            assert q_ref() is None

            ev_sm = EventlessPayloadSM()
            ev_obj = Payload()
            ev_ref = weakref.ref(ev_obj)
            assert ev_sm.go(item=ev_obj) is True
            del ev_obj
            assert ev_ref() is None
        finally:
            if was_enabled:
                gc.enable()


@pytest.mark.parametrize("atomic", [True, False])
def test_intra_phase_add_listener_in_static_exit_and_enter(atomic: bool):
    log: list[str] = []

    class ExitParentListener:
        def on_exit_c1(self):
            log.append("L2.exit_c1")

    class LeafEnterListener:
        def on_enter_t1(self):
            log.append("L4.enter_t1")

    class EnterChildListener:
        def __init__(self, machine: StateChart):
            self.machine = machine

        def on_init_c2(self):
            log.append("L3.init_c2")
            self.machine.add_listener(LeafEnterListener())

    class CompoundDynamicSM(StateChart):
        atomic_configuration_update = atomic

        class c1(State.Compound, initial=True):
            s1 = State(initial=True)

        class c2(State.Compound):
            t1 = State()

        c2.to(c2.t1, initial=True, on="on_init_c2")
        done = State(final=True)

        hop = c1.s1.to(c2)
        finish = c2.to(done)

        def on_exit_s1(self):
            log.append("exit_s1")
            self.add_listener(ExitParentListener())

        def on_enter_c2(self):
            log.append("enter_c2")
            self.add_listener(EnterChildListener(self))

        def on_init_c2(self):
            log.append("sm.init_c2")

    sm = CompoundDynamicSM()
    sm.hop()
    assert log == ["exit_s1", "L2.exit_c1", "enter_c2", "sm.init_c2", "L3.init_c2", "L4.enter_t1"]
    sm.finish()
    assert sm.done.is_active
