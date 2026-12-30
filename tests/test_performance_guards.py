import asyncio
import cProfile
import gc
import importlib.util
import json
import os
import sys
import weakref
from collections.abc import Callable
from pathlib import Path

import pytest

import statemachine
from statemachine import State
from statemachine import StateChart
from statemachine import UMLStateMachine

_SM_ABSPATH = os.path.normcase(os.path.dirname(os.path.abspath(statemachine.__file__)) + os.sep)
_SM_REALPATH = os.path.normcase(os.path.dirname(os.path.realpath(statemachine.__file__)) + os.sep)
_SM_PREFIXES = (_SM_ABSPATH,) if _SM_ABSPATH == _SM_REALPATH else (_SM_ABSPATH, _SM_REALPATH)
_SYNTHETIC_COMP_NAMES = frozenset({"<listcomp>", "<dictcomp>", "<setcomp>"})
_BENCH_COMPARE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "bench_compare.py"


def _external_profiler_active() -> bool:
    if sys.getprofile() is not None:
        return True
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is not None:
        return monitoring.get_tool(monitoring.PROFILER_ID) is not None
    return False


def _sum_package_calls(pr: cProfile.Profile) -> int:
    own_calls = 0
    for entry in pr.getstats():
        code = entry.code
        if (
            not isinstance(code, str)
            and code.co_name not in _SYNTHETIC_COMP_NAMES
            and os.path.normcase(code.co_filename).startswith(_SM_PREFIXES)
        ):
            own_calls += entry.callcount
    return own_calls


def _package_calls_per_op(fn: Callable[[], object], iterations: int = 100) -> float:
    if _external_profiler_active():  # pragma: no cover
        pytest.skip("External profiler is already active")
    fn()
    pr = cProfile.Profile()
    pr.enable()
    try:
        for _ in range(iterations):
            fn()
    finally:
        pr.disable()
    return _sum_package_calls(pr) / iterations


def _make_ring_chart_class(num_states: int, base_cls: type[StateChart] = StateChart) -> type:
    states = [State(initial=True), *(State() for _ in range(1, num_states))]
    namespace: dict[str, object] = {f"s{idx}": st for idx, st in enumerate(states)}
    namespace["toggle_head"] = states[0].to(states[1]) | states[1].to(states[0])
    for idx in range(1, num_states - 1):
        namespace[f"step_{idx}"] = states[idx].to(states[idx + 1])
    namespace["wrap"] = states[num_states - 1].to(states[0])
    return type(f"RingChart{num_states}", (base_cls,), namespace)


class _FlatToggleSC(StateChart):
    a = State(initial=True)
    b = State()
    toggle = a.to(b) | b.to(a)


class _DIPayloadSC(StateChart):
    a = State(initial=True)
    b = State()
    pay = a.to(b, cond="is_valid", on="record") | b.to(a, cond="is_valid", on="record")

    def is_valid(self, amount: int, state: State) -> bool:
        return amount > 0 and state is not None

    def record(
        self, amount: int, source: State, target: State, currency: str = "BRL"
    ) -> tuple[int, str, str, str]:
        return (amount, source.id, target.id, currency)


class _Compound3LevelSC(StateChart):
    class level1(State.Compound, initial=True):
        class level2(State.Compound, initial=True):
            leaf_a = State(initial=True)
            leaf_b = State()
            flip = leaf_a.to(leaf_b) | leaf_b.to(leaf_a)

    standby = State()
    leave = level1.to(standby)
    reenter = standby.to(level1)


class _ParallelRegionsSC(StateChart):
    class active(State.Parallel, initial=True):
        class left(State.Compound):
            l1 = State(initial=True)
            l2 = State()
            step_l = l1.to(l2) | l2.to(l1)

        class right(State.Compound):
            r1 = State(initial=True)
            r2 = State()
            step_r = r1.to(r2) | r2.to(r1)


class _UMLCompositeSC(UMLStateMachine):
    class active(State.Compound, initial=True):
        s1 = State(initial=True)
        s2 = State()
        step = s1.to(s2) | s2.to(s1)

    complete = active.s2.to(active)
    idle = State()
    reset = active.to(idle)
    restart = idle.to(active)


class _AsyncDIPayloadSC(StateChart):
    a = State(initial=True)
    b = State()
    toggle = a.to(b, on="handle") | b.to(a, on="handle")

    async def handle(self, value: int, state: State) -> int:
        return value if state is not None else 0


class TestStructuralHotPathInvariants:
    def test_idle_queues_stay_unallocated_on_init_and_direct_dispatch(self):
        sm = _FlatToggleSC()
        assert sm._engine.external_queue._queue is None
        assert sm._engine.internal_queue._queue is None

        sm.toggle()
        sm.toggle()
        assert sm._engine.external_queue._queue is None
        assert sm._engine.internal_queue._queue is None

        uml = _UMLCompositeSC()
        assert uml._engine.external_queue._queue is None
        assert uml._engine.internal_queue._queue is None

    def test_bound_event_is_cached_on_instance_and_deferred_specs_remain_lazy(self):
        class UninstantiatedSC(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            finish = s1.to(s2)

        assert UninstantiatedSC.s1._specs._pending_setup is not None
        assert len(UninstantiatedSC.s1._specs._items) == 0

        sm = _FlatToggleSC()
        first = sm.toggle
        second = sm.toggle
        assert first is second
        assert "toggle" not in sm.__dict__
        assert sm._bound_events["toggle"] is first

    def test_class_caches_stay_bounded_and_dispatch_context_releases_payloads(self):
        class StartOverrideSC(StateChart):
            allow_event_without_transition = True

            s1 = State(initial=True)
            s2 = State()
            toggle = s1.to(s2, on="inspect") | s2.to(s1, on="inspect")

            def inspect(self, payload=None):
                return payload is not None

        for _ in range(25):
            StartOverrideSC(start_value="s2")

        compiled = StartOverrideSC._compiled
        assert len(compiled._default_plan_cache) <= 2
        assert len(compiled._initial_transitions_by_state) <= 2

        sm = StartOverrideSC()
        for idx in range(50):
            sm.send(f"unmatched.dynamic.{idx}")
        assert len(compiled._event_match_cache) == 0
        assert len(sm._bound_events) == 0

        class Box:
            pass

        gc.collect()
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            item = Box()
            ref = weakref.ref(item)
            assert sm.toggle(payload=item) is True
            del item
            assert ref() is None
        finally:
            if was_enabled:
                gc.enable()


class _NoArgsCallbacksCompoundSC(StateChart):
    atomic_configuration_update = True

    class outer(State.Compound, initial=True):
        class inner(State.Compound, initial=True):
            leaf = State(initial=True)

    standby = State()
    leave = outer.inner.leaf.to(standby, before="on_step", on="on_step", after="on_step")
    reenter = standby.to(outer, before="on_step", on="on_step", after="on_step")

    def on_step(self) -> None:
        pass

    def on_exit_leaf(self) -> None:
        pass

    def on_enter_leaf(self) -> None:
        pass


class TestHotPathCallBudgets:
    def test_flat_toggle_call_budget(self):
        sm = _FlatToggleSC()
        calls = _package_calls_per_op(sm.toggle, iterations=200)
        assert 5.0 <= calls <= 22.0, f"Flat toggle regressed to {calls:.1f} package calls/event"

    def test_noargs_callbacks_and_bound_plan_cache_budget(self):
        sm = _NoArgsCallbacksCompoundSC()
        calls = _package_calls_per_op(lambda: (sm.leave(), sm.reenter()), iterations=150)
        assert 35.0 <= calls <= 76.0, (
            f"Zero-arg callback / bound-plan fast path regressed to {calls:.1f} calls/cycle"
        )

    def test_di_payload_call_budget(self):
        sm = _DIPayloadSC()
        calls = _package_calls_per_op(lambda: sm.pay(10, currency="USD"), iterations=200)
        assert 15.0 <= calls <= 65.0, (
            f"DI payload dispatch regressed to {calls:.1f} package calls/event"
        )

    def test_compound_3_level_cycle_call_budget(self):
        sm = _Compound3LevelSC()
        calls = _package_calls_per_op(lambda: (sm.leave(), sm.reenter()), iterations=100)
        assert 10.0 <= calls <= 45.0, (
            f"3-level compound cycle regressed to {calls:.1f} package calls"
        )

    def test_parallel_regions_cycle_call_budget(self):
        sm = _ParallelRegionsSC()
        calls = _package_calls_per_op(lambda: (sm.step_l(), sm.step_r()), iterations=100)
        assert 12.0 <= calls <= 55.0, f"Parallel cycle regressed to {calls:.1f} package calls"

    def test_instance_setup_call_budget(self):
        calls = _package_calls_per_op(_Compound3LevelSC, iterations=80)
        assert 15.0 <= calls <= 75.0, (
            f"Compound instance setup regressed to {calls:.1f} package calls"
        )

    def test_uml_statemachine_call_budgets(self):
        init_calls = _package_calls_per_op(_UMLCompositeSC, iterations=50)
        assert 40.0 <= init_calls <= 200.0, (
            f"UMLStateMachine setup regressed to {init_calls:.1f} package calls"
        )

        uml = _UMLCompositeSC()
        step_calls = _package_calls_per_op(uml.step, iterations=100)
        assert 40.0 <= step_calls <= 230.0, (
            f"UMLStateMachine atomic step regressed to {step_calls:.1f} package calls"
        )

        def enclosing_cycle() -> None:
            uml.step()
            uml.complete()
            uml.reset()
            uml.restart()

        cycle_calls = _package_calls_per_op(enclosing_cycle, iterations=50)
        assert 160.0 <= cycle_calls <= 900.0, (
            f"UMLStateMachine enclosing-target cycle regressed to {cycle_calls:.1f} package calls"
        )

    async def test_async_uncontended_zero_loop_yields_and_call_budget(self):
        if _external_profiler_active():  # pragma: no cover
            pytest.skip("External profiler is already active")

        sm = _AsyncDIPayloadSC()
        await sm.activate_initial_state()
        await sm.toggle(1)

        loop = asyncio.get_running_loop()
        orig_call_soon = loop.call_soon
        scheduled = 0

        def counting_call_soon(*args, **kwargs):
            nonlocal scheduled
            scheduled += 1
            return orig_call_soon(*args, **kwargs)

        iterations = 80
        pr = cProfile.Profile()
        loop.call_soon = counting_call_soon  # type: ignore[method-assign]
        try:
            pr.enable()
            try:
                for _ in range(iterations):
                    assert await sm.toggle(7) == 7
            finally:
                pr.disable()
        finally:
            loop.call_soon = orig_call_soon  # type: ignore[method-assign]

        own_calls = _sum_package_calls(pr) / iterations
        assert scheduled == 0, (
            f"Uncontended AsyncEngine scheduled {scheduled} event-loop callbacks across "
            f"{iterations} transitions (expected 0)"
        )
        assert 30.0 <= own_calls <= 195.0, (
            f"AsyncEngine DI dispatch regressed to {own_calls:.1f} package calls/event"
        )


class TestAsymptoticScalingGuards:
    @pytest.mark.parametrize("base_cls", [StateChart, UMLStateMachine])
    def test_class_compilation_scales_linearly(self, base_cls: type[StateChart]):
        calls_40 = _package_calls_per_op(lambda: _make_ring_chart_class(40, base_cls), 4)
        calls_160 = _package_calls_per_op(lambda: _make_ring_chart_class(160, base_cls), 4)
        assert calls_40 >= 200.0
        ratio = calls_160 / calls_40
        assert ratio <= 4.8, (
            f"{base_cls.__name__} compilation scaled super-linearly ({ratio:.2f}x for 4x states)"
        )

    def test_subclass_mro_merge_scales_linearly(self):
        base_40 = _make_ring_chart_class(40)
        base_160 = _make_ring_chart_class(160)
        calls_40 = _package_calls_per_op(lambda: type("Sub40", (base_40,), {}), 8)
        calls_160 = _package_calls_per_op(lambda: type("Sub160", (base_160,), {}), 8)
        assert calls_40 >= 100.0
        ratio = calls_160 / calls_40
        assert ratio <= 4.8, f"Subclass MRO merge scaled super-linearly ({ratio:.2f}x for 4x)"

    def test_runtime_dispatch_is_independent_of_graph_size(self):
        sm_40 = _make_ring_chart_class(40)()
        sm_160 = _make_ring_chart_class(160)()
        calls_40 = _package_calls_per_op(sm_40.toggle_head, iterations=100)
        calls_160 = _package_calls_per_op(sm_160.toggle_head, iterations=100)
        assert calls_40 >= 5.0
        ratio = calls_160 / calls_40
        assert ratio <= 1.20, (
            f"Runtime dispatch scaled with state count ({calls_40:.1f} vs {calls_160:.1f} calls)"
        )

    def test_profiler_cleanup_on_exception(self):
        def boom():
            raise RuntimeError("expected")

        calls_seen = 0

        def fail_second():
            nonlocal calls_seen
            calls_seen += 1
            if calls_seen >= 2:
                boom()

        with pytest.raises(RuntimeError, match="expected"):
            _package_calls_per_op(fail_second, iterations=3)
        assert not _external_profiler_active()


def _load_bench_compare_module():
    spec = importlib.util.spec_from_file_location("bench_compare", _BENCH_COMPARE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestBenchCompareTool:
    def test_bench_compare_passes_warns_and_flags_regressions(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        mod = _load_bench_compare_module()
        base_file = tmp_path / "base.json"
        fast_file = tmp_path / "fast.json"
        slow_file = tmp_path / "slow.json"
        empty_file = tmp_path / "empty.json"
        bad_entry_file = tmp_path / "bad.json"

        base_file.write_text(
            json.dumps(
                {
                    "benchmarks": [
                        {
                            "fullname": "tests/test_profiling.py::TestEvent::test_flat[a|b]",
                            "stats": {"median": 20e-6},
                        },
                        {
                            "fullname": "tests/test_profiling.py::TestClass::test_big",
                            "stats": {"median": 2.0e-3},
                        },
                        {
                            "fullname": "tests/test_profiling.py::TestZero::test_both_zero",
                            "stats": {"median": 0.0},
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        fast_file.write_text(
            json.dumps(
                {
                    "benchmarks": [
                        {
                            "fullname": "tests/test_profiling.py::TestEvent::test_flat[a|b]",
                            "stats": {"median": 2e-6},
                        },
                        {
                            "fullname": "tests/test_profiling.py::TestClass::test_big",
                            "stats": {"median": 1.1e-3},
                        },
                        {
                            "fullname": "tests/test_profiling.py::TestZero::test_both_zero",
                            "stats": {"median": 0.0},
                        },
                        {
                            "fullname": "tests/test_profiling.py::TestUML::test_uml_cycle",
                            "stats": {"median": 25e-6},
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        slow_file.write_text(
            json.dumps(
                {
                    "benchmarks": [
                        {
                            "fullname": "tests/test_profiling.py::TestEvent::test_flat[a|b]",
                            "stats": {"median": 35e-6},
                        },
                        {
                            "fullname": "tests/test_profiling.py::TestClass::test_big",
                            "stats": {"median": 0.0},
                        },
                        {
                            "fullname": "tests/test_profiling.py::TestZero::test_both_zero",
                            "stats": {"median": 1e-6},
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        empty_file.write_text(json.dumps({"benchmarks": []}), encoding="utf-8")
        bad_entry_file.write_text(
            json.dumps({"benchmarks": [{"stats": {"median": 1e-6}}]}), encoding="utf-8"
        )

        rc_ok = mod.main(
            [
                str(base_file),
                str(fast_file),
                "--max-regression",
                "1.20",
            ]
        )
        assert rc_ok == 0
        summary_text = capsys.readouterr().out
        assert "`TestEvent::test_flat[a\\|b]`" in summary_text
        assert "`TestUML::test_uml_cycle`" in summary_text
        assert "| new |" in summary_text

        rc_fail = mod.main([str(fast_file), str(slow_file), "--max-regression", "1.20"])
        assert rc_fail == 1
        captured = capsys.readouterr()
        assert "REGRESSION" in captured.out
        assert "| removed |" in captured.out
        assert "| `inf` |" in captured.out
        assert "Detected 2 benchmark regression(s)" in captured.err

        rc_warn = mod.main(
            [str(fast_file), str(slow_file), "--max-regression", "1.20", "--warn-only"]
        )
        assert rc_warn == 0
        captured_warn = capsys.readouterr()
        assert "::warning title=Benchmark variance::" in captured_warn.out

        assert mod.main([str(base_file), str(empty_file), "--warn-only"]) == 1
        assert mod.main([str(base_file), str(fast_file), "--max-regression", "0"]) == 2
        assert mod.main([str(base_file), str(fast_file), "--max-regression", "nan"]) == 2
        assert mod.main([str(base_file), str(bad_entry_file)]) == 2
        assert mod.main(["/etc/hosts", str(fast_file)]) == 2
