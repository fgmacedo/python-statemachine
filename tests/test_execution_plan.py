import sys
import threading

import pytest
import statemachine.compiler as compiler_mod
from statemachine.blueprint import HistoryBlueprint
from statemachine.blueprint import StateBlueprint
from statemachine.blueprint import StateChartBlueprint
from statemachine.blueprint import StatePathRef
from statemachine.blueprint import TransitionBlueprint
from statemachine.compiler import compile_blueprint
from statemachine.io import create_machine_class_from_definition
from statemachine.transition import Transition

from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine


def test_compiled_match_event_unknown_misses_and_fifo_eviction(monkeypatch):
    monkeypatch.setattr(compiler_mod, "_MAX_EVENT_MATCH_CACHE", 2)

    class ErrorChart(StateChart):
        allow_event_without_transition = True

        idle = State(initial=True)
        working = State()
        failed = State(final=True)

        start = idle.to(working)
        finish = working.to(failed)
        on_err = idle.to(failed, event="error")

    compiled = ErrorChart._compiled
    idle = ErrorChart.idle

    assert compiled.match_event(idle, "errors") == ()
    assert compiled.match_event(idle, "done.invoke.idle.uuid-1") == ()
    assert compiled.match_event(idle, "done.invoke.idle.uuid-2") == ()
    assert len(compiled._event_match_cache) == 0

    assert compiled.match_event(idle, "finish") == ()
    assert (id(idle), "finish") in compiled._event_match_cache
    assert len(compiled._event_match_cache) == 1

    first = compiled.match_event(idle, "error.execution")
    second = compiled.match_event(idle, "error.execution")
    assert first is second
    assert len(first) == 1
    assert len(compiled._event_match_cache) == 2

    third = compiled.match_event(idle, "error.communication")
    assert len(third) == 1
    assert len(compiled._event_match_cache) == 2
    assert (id(idle), "finish") not in compiled._event_match_cache
    assert (id(idle), "error.execution") in compiled._event_match_cache
    assert (id(idle), "error.communication") in compiled._event_match_cache


def test_compiled_match_event_concurrent_fifo_eviction(monkeypatch):
    monkeypatch.setattr(compiler_mod, "_MAX_EVENT_MATCH_CACHE", 4)

    class WildcardChart(StateChart):
        idle = State(initial=True)
        done = State(final=True)
        on_any = idle.to(done, event="done.invoke.*")

    compiled = WildcardChart._compiled
    idle = WildcardChart.idle
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []
    match_counts: list[int] = []

    def worker(tid: int) -> None:
        try:
            barrier.wait(timeout=5)
            for idx in range(250):
                matched = compiled.match_event(idle, f"done.invoke.t{tid}_{idx}")
                match_counts.append(len(matched))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    prev_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=worker, args=(tid,)) for tid in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
    finally:
        sys.setswitchinterval(prev_interval)

    assert not errors
    assert match_counts == [1] * (8 * 250)
    assert len(compiled._event_match_cache) <= 4


def test_compiled_transition_plan_cache_hits_and_ephemeral_non_caching():
    class Simple(StateChart):
        a = State(initial=True)
        b = State(final=True)
        go = a.to(b)

    compiled = Simple._compiled
    (t,) = list(Simple.a.transitions)

    init_a1 = compiled.initial_transition_for(Simple.a)
    init_a2 = compiled.initial_transition_for(Simple.a)
    assert init_a1 is init_a2
    assert init_a1._specs._sealed is True
    assert compiled.default_initial_transitions() == [init_a1]
    assert compiled.default_initial_transitions() is compiled.default_initial_transitions()

    init_b = compiled.initial_transition_for(Simple.b)
    assert init_b is not init_a1
    assert compiled.initial_transition_for(Simple.b) is init_b

    p1 = compiled.transition_plan(t)
    p2 = compiled.transition_plan(t)
    assert p1 is p2
    assert p1 is not None

    c1 = compiled.transition_plan(t, allow_empty_regions=True)
    c2 = compiled.transition_plan(t, allow_empty_regions=True)
    assert c1 is c2

    ephemeral_src = State()
    ephemeral_src._parent = compiled.root
    ephemeral_t = Transition(ephemeral_src, Simple.b, event="__initial__")
    default_count = len(compiled._default_plan_cache)
    custom_count = len(compiled._custom_plan_cache)

    ephemeral_p1 = compiled.transition_plan(ephemeral_t)
    ephemeral_p2 = compiled.transition_plan(ephemeral_t, allow_empty_regions=True)
    assert ephemeral_p1 is not None
    assert ephemeral_p2 is not None
    assert len(compiled._default_plan_cache) == default_count
    assert len(compiled._custom_plan_cache) == custom_count


def test_parallel_sibling_explicit_initial_history_and_compound_wrapper():
    r1_bp = StateBlueprint(
        id="r1",
        states=(
            StateBlueprint(id="a1", value="a1", initial=True),
            StateBlueprint(id="a2", value="a2"),
        ),
    )
    r2_bp = StateBlueprint(
        id="r2",
        states=(StateBlueprint(id="b1", value="b1"), StateBlueprint(id="b2", value="b2")),
        history=(
            HistoryBlueprint(
                id="h",
                value="h",
                transitions=(
                    TransitionBlueprint(
                        source=StatePathRef(("c", "p", "r2", "h")),
                        targets=(StatePathRef(("c", "p", "r2", "b1")),),
                    ),
                ),
            ),
        ),
        transitions=(
            TransitionBlueprint(
                source=StatePathRef(("c", "p", "r2")),
                targets=(StatePathRef(("c", "p", "r2", "h")),),
                initial=True,
            ),
        ),
    )
    p_bp = StateBlueprint(id="p", value="p", parallel=True, states=(r1_bp, r2_bp))
    c_bp = StateBlueprint(
        id="c",
        value="c",
        states=(p_bp,),
        transitions=(
            TransitionBlueprint(
                source=StatePathRef(("c",)),
                targets=(StatePathRef(("c", "p", "r1", "a2")),),
                initial=True,
            ),
        ),
    )
    root_bp = StateBlueprint(
        id="__root__",
        states=(StateBlueprint(id="s0", value="s0", initial=True), c_bp),
        transitions=(
            TransitionBlueprint(
                source=StatePathRef(("s0",)),
                targets=(StatePathRef(("c",)),),
                events=("enter_c",),
            ),
            TransitionBlueprint(
                source=StatePathRef(("s0",)),
                targets=(StatePathRef(("c", "p", "r1", "a2")),),
                events=("jump_a2",),
            ),
            TransitionBlueprint(
                source=StatePathRef(("s0",)),
                targets=(StatePathRef(("c", "p", "r1", "a2")), StatePathRef(("c", "p"))),
                events=("multi_p",),
            ),
        ),
    )
    compiled = compile_blueprint(
        StateChartBlueprint(
            name="HistParallel",
            root=root_bp,
            validate_disconnected_states=False,
        )
    )
    s0 = compiled.states_map["s0"]
    t_enter_c, t_jump_a2, t_multi_p = list(s0.transitions)
    assert compiled.transition_plan(t_enter_c) is None
    assert compiled.transition_plan(t_jump_a2) is None
    assert compiled.transition_plan(t_multi_p) is None


def test_dynamic_multi_target_parallel_with_history_sibling():
    cls = create_machine_class_from_definition(
        "MultiTargetParallelHistory",
        states={
            "s0": {
                "initial": True,
                "transitions": [{"event": "enter_multi", "target": "a2 p h"}],
            },
            "p": {
                "parallel": True,
                "states": {
                    "r1": {
                        "states": {
                            "a1": {"initial": True},
                            "a2": {},
                        }
                    },
                    "r2": {
                        "states": {
                            "b1": {
                                "initial": True,
                                "transitions": [{"event": "step_b", "target": "b2"}],
                            },
                            "b2": {},
                        },
                        "history": {
                            "h": {"transitions": [{"target": "b1"}]},
                        },
                    },
                },
            },
        },
    )
    sm = cls()
    sm.send("enter_multi")
    assert {"a2", "b1"} <= sm.configuration_values
    assert sm._get_initial_configuration() == [cls.s0]


def test_metaclass_dynamic_callback_attach_and_delete_invalidates_mro_cache():
    class BaseChart(StateChart):
        a = State(initial=True)
        b = State(final=True)
        go = a.to(b)

    class SubChart(BaseChart):
        pass

    class UninstantiatedSub(BaseChart):
        pass

    sm1 = BaseChart()
    sm_sub1 = SubChart()
    assert "_cached_mro_attrs" not in UninstantiatedSub.__dict__
    assert BaseChart.__dict__.get("_has_class_callbacks") is False
    assert SubChart.__dict__.get("_has_class_callbacks") is False
    sm1.go()
    sm_sub1.go()

    calls: list[str] = []

    def on_go(self):
        calls.append(type(self).__name__)

    BaseChart.on_go = on_go  # type: ignore[attr-defined]
    assert BaseChart.__dict__.get("_has_class_callbacks") is True
    assert SubChart.__dict__.get("_has_class_callbacks") is True

    sm2 = SubChart()
    assert "_cached_mro_attrs" in SubChart.__dict__
    sm2.go()
    assert calls == ["SubChart"]

    del BaseChart.on_go  # type: ignore[attr-defined]
    assert "_cached_mro_attrs" not in SubChart.__dict__
    attrs1 = SubChart._get_mro_attrs()
    attrs2 = SubChart._get_mro_attrs()
    assert attrs1 is attrs2
    sm3 = SubChart()
    sm3.go()
    assert calls == ["SubChart"]


async def test_zero_arg_validators_and_multi_event_callbacks(sm_runner):
    seen: list[str] = []

    class ValidatedChart(StateMachine):
        a = State(initial=True)
        b = State()
        c = State(final=True)

        a.to(b, event="e1 e2", validators="check_ok")
        b.to(c, event="f1 f2")

        def check_ok(self):
            seen.append("validated")

        def on_e1(self):
            seen.append("on_e1")

        def before_f1(self):
            seen.append("before_f1")

    sm = await sm_runner.start(ValidatedChart)
    await sm_runner.send(sm, "e2")
    await sm_runner.send(sm, "f2")
    assert sm.c.is_active
    assert seen == ["validated"]

    sm_with_payload = await sm_runner.start(ValidatedChart)
    await sm_runner.send(sm_with_payload, "e2", payload=1)


@pytest.mark.asyncio()
async def test_async_before_callbacks_unmatched_and_multiple_noargs():
    seen: list[str] = []

    class AsyncUnmatchedBefore(StateMachine):
        a = State(initial=True)
        b = State()
        c = State(final=True)

        a.to(b, event="e1 e2")
        b.to(c, event="g1 g2")

        async def before_e1(self):
            seen.append("before_e1_noargs")

        async def before_g1(self, event):
            seen.append(f"before_g1_{event}")

    sm_unmatched = AsyncUnmatchedBefore()
    await sm_unmatched.activate_initial_state()
    await sm_unmatched.send("e2")
    await sm_unmatched.send("g2")
    assert sm_unmatched.c.is_active
    assert seen == []

    class AsyncMultiBefore(StateMachine):
        a = State(initial=True)
        b = State(final=True)
        g2 = a.to(b)

        async def before_transition(self):
            seen.append("generic_before")

        async def before_g2(self):
            seen.append("before_g2_noargs")

    sm = AsyncMultiBefore()
    await sm.activate_initial_state()
    await sm.send("g2")
    assert sm.b.is_active
    assert seen == ["generic_before", "before_g2_noargs"]
