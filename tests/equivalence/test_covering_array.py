"""Layer A: Deterministic orthogonal covering-array differential equivalence tests.

Covers all pairwise interactions across all 5 orthogonal axes plus targeted 3-way coverage
on high-risk interactions, asserting exact step-by-step parity across:
  1. SyncEngine default (fast paths active)
  2. SyncEngine forced reference microstep (all fast paths bypassed)
  3. AsyncEngine
Plus cross-frontend parity across Python DSL, declarative dict IO, and schema-validated
native JSON IO.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import pickle
from typing import Any

import pytest
from statemachine.io import load as io_load

from statemachine import State
from statemachine import StateChart
from tests.equivalence.builders import CALLBACK_TIER_FACTORIES
from tests.equivalence.builders import DICT_TOPOLOGIES
from tests.equivalence.builders import FLAG_PROFILES
from tests.equivalence.builders import FlagProfile
from tests.equivalence.builders import build_action_sequence
from tests.equivalence.builders import build_chart_class
from tests.equivalence.builders import make_instance_factory
from tests.equivalence.covering_array import generate_covering_array
from tests.equivalence.covering_array import verify_coverage
from tests.equivalence.oracle import ActionKind
from tests.equivalence.oracle import AsyncNoopListener
from tests.equivalence.oracle import StepAction
from tests.equivalence.oracle import TraceRecorder
from tests.equivalence.oracle import assert_snapshots_equal
from tests.equivalence.oracle import record_trace
from tests.equivalence.oracle import run_async_sequence
from tests.equivalence.oracle import run_sync_sequence

FACTORS: dict[str, tuple[str, ...]] = {
    "frontend": ("dsl", "io_dict", "subclass_mro"),
    "topology": tuple(DICT_TOPOLOGIES.keys()),
    "flags": tuple(FLAG_PROFILES.keys()),
    "callback_di": tuple(CALLBACK_TIER_FACTORIES.keys()),
    "boundary": (
        "default_send",
        "strenum_and_event",
        "ext_model_scalar",
        "ext_model_set",
        "pickle_mid_run",
    ),
}

# All 2-way pairs across all 5 axes plus targeted 3-way coverage on the highest-risk
# engine interaction: topology x flags x callback_di.
COVERING_ROWS = generate_covering_array(
    FACTORS,
    strength=2,
    extra_interactions=(("topology", "flags", "callback_di"),),
)


def _row_id(row: dict[str, str]) -> str:
    return (
        f"{row['frontend']}-{row['topology']}-{row['flags']}"
        f"-{row['callback_di']}-{row['boundary']}"
    )


class TestCoveringArrayProperties:
    def test_covering_array_achieves_complete_pairwise_and_targeted_3way_coverage(self):
        missing = verify_coverage(
            COVERING_ROWS,
            FACTORS,
            strength=2,
            extra_interactions=(("topology", "flags", "callback_di"),),
        )
        assert missing == []
        assert 150 <= len(COVERING_ROWS) <= 210

    def test_flag_profiles_cover_every_boolean_pair_across_all_five_flags(self):
        flag_names = (
            "allow_event_without_transition",
            "atomic_configuration_update",
            "catch_errors_as_events",
            "allow_empty_regions",
            "complete_on_enclosing_target",
        )
        effective = [p.effective_flags() for p in FLAG_PROFILES.values()]
        for i, f1 in enumerate(flag_names):
            for f2 in flag_names[i + 1 :]:
                seen = {(cfg[f1], cfg[f2]) for cfg in effective}
                assert seen == {(False, False), (False, True), (True, False), (True, True)}, (
                    f"Missing boolean combination for ({f1}, {f2}): only saw {seen}"
                )


class TestOrthogonalCoveringArrayEquivalence:
    @pytest.mark.parametrize("row", COVERING_ROWS, ids=[_row_id(r) for r in COVERING_ROWS])
    def test_orthogonal_combination_engine_parity(self, row: dict[str, str]):
        frontend = row["frontend"]
        topology = row["topology"]
        flags_name = row["flags"]
        callback_tier = row["callback_di"]
        boundary = row["boundary"]

        cls = build_chart_class(frontend, topology, flags_name, callback_tier)
        if boundary == "pickle_mid_run":
            unpickled_compiled = pickle.loads(pickle.dumps(cls._compiled))
            assert unpickled_compiled.has_eventless == cls._compiled.has_eventless
            assert unpickled_compiled.has_history == cls._compiled.has_history

        actions = build_action_sequence(topology, boundary)
        make_sync, swap_fn = make_instance_factory(cls, topology, boundary, async_mode=False)
        make_async, _ = make_instance_factory(cls, topology, boundary, async_mode=True)

        ctx = _row_id(row)
        fast_snaps = run_sync_sequence(
            make_sync, actions, reference_mode=False, swap_model_factory=swap_fn
        )
        ref_snaps = run_sync_sequence(
            make_sync, actions, reference_mode=True, swap_model_factory=swap_fn
        )
        async_snaps = run_async_sequence(make_async, actions, swap_model_factory=swap_fn)

        assert_snapshots_equal("sync_fast", fast_snaps, "sync_ref", ref_snaps, context=ctx)
        assert_snapshots_equal("sync_fast", fast_snaps, "async_engine", async_snaps, context=ctx)

        if boundary == "pickle_mid_run":
            for snap in fast_snaps:
                if snap.action.startswith("pickle:"):
                    assert snap.trace_slice == (), (
                        f"Unexpected callbacks during pickle ({ctx}): {snap.trace_slice!r}"
                    )
            no_pickle_actions = [a for a in actions if a.kind is not ActionKind.PICKLE]
            plain_snaps = run_sync_sequence(
                make_sync, no_pickle_actions, reference_mode=False, swap_model_factory=swap_fn
            )
            pickled_non_meta = [
                dataclasses.replace(s, step_index=idx)
                for idx, s in enumerate(
                    s for s in fast_snaps if not s.action.startswith("pickle:")
                )
            ]
            assert_snapshots_equal(
                "plain_sync", plain_snaps, "pickled_sync", pickled_non_meta, context=ctx
            )


class _IoParityModel:
    """Shared domain model for DSL vs schema-validated native JSON IO parity."""

    def __init__(self) -> None:
        self.state: Any = None

    def record_enter(self, state: Any, machine: Any) -> None:
        record_trace(machine, "enter", state.id)

    def record_exit(self, state: Any, machine: Any) -> None:
        record_trace(machine, "exit", state.id)

    def record_on(self, event: Any, machine: Any) -> None:
        record_trace(machine, "on", str(event))

    def record_err(self, event: Any, machine: Any) -> None:
        record_trace(machine, "err", str(event))


def _build_dsl_for_io_parity(topology: str, flags_name: str) -> type[StateChart]:
    profile = FLAG_PROFILES[flags_name]
    flags = profile.effective_flags()

    class FlagBase(StateChart):
        allow_event_without_transition = flags["allow_event_without_transition"]
        atomic_configuration_update = flags["atomic_configuration_update"]
        catch_errors_as_events = flags["catch_errors_as_events"]
        allow_empty_regions = flags["allow_empty_regions"]
        complete_on_enclosing_target = flags["complete_on_enclosing_target"]

    if topology == "flat_self":

        class FlatDsl(FlagBase):
            s1 = State(initial=True, enter="record_enter", exit="record_exit")
            s2 = State(enter="record_enter", exit="record_exit")
            done = State(final=True, enter="record_enter")

            go = s1.to(s2, on="record_on") | s2.to(s1, on="record_on")
            self_ext = s1.to.itself(on="record_on")
            self_int = s1.to.itself(internal=True, on="record_on")
            noop_tl = s1.to(None, on="record_on")
            if profile.has_error_handler:
                err = State(enter="record_enter")
                finish = s1.to(done) | s2.to(done) | err.to(done)
                error_execution = s1.to(err, on="record_err") | s2.to(err, on="record_err")
            else:
                finish = s1.to(done) | s2.to(done)

        return FlatDsl

    if topology == "compound_deep":

        class CompDsl(FlagBase):
            class outer(State.Compound, initial=True, enter="record_enter", exit="record_exit"):
                class inner(
                    State.Compound, initial=True, enter="record_enter", exit="record_exit"
                ):
                    leaf_a = State(initial=True, enter="record_enter", exit="record_exit")
                    leaf_b = State(enter="record_enter", exit="record_exit")
                    inner_done = State(final=True, enter="record_enter")
                    step = leaf_a.to(leaf_b, on="record_on") | leaf_b.to(leaf_a, on="record_on")
                    finish_inner = leaf_b.to(inner_done)

                class empty_box(State.Compound, enter="record_enter", exit="record_exit"):
                    eb_child = State(enter="record_enter")

                sibling = State(enter="record_enter")
                to_enclosing = inner.leaf_b.to(inner, on="record_on")
                to_empty = inner.leaf_a.to(empty_box, on="record_on")
                enter_eb = sibling.to(empty_box.eb_child)
                done_state_empty_box = empty_box.to(sibling, on="record_on")
                done_state_inner = inner.to(sibling, on="record_on")
                back_inner = empty_box.eb_child.to(inner) | sibling.to(inner, on="record_on")

            outside = State(enter="record_enter")
            top_done = State(final=True, enter="record_enter")
            leave_outer = outer.to(outside, on="record_on")
            enter_deep = outside.to(outer.inner.leaf_b, on="record_on")
            finish = outer.to(top_done) | outside.to(top_done)

        return CompDsl

    class ParDsl(FlagBase):
        class active(State.Parallel, initial=True, enter="record_enter", exit="record_exit"):
            class r1(State.Compound):
                a1 = State(initial=True, enter="record_enter")
                a2 = State(enter="record_enter")
                a_done = State(final=True, enter="record_enter")
                step_both = a1.to(a2, on="record_on") | a2.to(a1, on="record_on")
                fin_r1 = a1.to(a_done) | a2.to(a_done)

            class r2(State.Compound):
                b1 = State(initial=True, enter="record_enter")
                b2 = State(enter="record_enter")
                b_done = State(final=True, enter="record_enter")
                step_both = b1.to(b2, on="record_on") | b2.to(b1, on="record_on")
                fin_r2 = b1.to(b_done) | b2.to(b_done)

        idle = State(enter="record_enter")
        all_done = State(final=True, enter="record_enter")
        to_enclosing_p = active.r1.a2.to(active, on="record_on")
        pause = active.to(idle, on="record_on")
        resume = idle.to(active, on="record_on")
        done_state_active = active.to(all_done, on="record_on")
        finish = idle.to(all_done)

    return ParDsl


def _native_states_for_topology(topology: str, has_err: bool) -> dict[str, Any]:
    if topology == "flat_self":
        s1_t: list[dict[str, Any]] = [
            {"event": "go", "target": "s2", "on": "record_on"},
            {"event": "self_ext", "target": "s1", "on": "record_on"},
            {"event": "self_int", "target": "s1", "internal": True, "on": "record_on"},
            {"event": "noop_tl", "on": "record_on"},
            {"event": "finish", "target": "done"},
        ]
        s2_t: list[dict[str, Any]] = [
            {"event": "go", "target": "s1", "on": "record_on"},
            {"event": "finish", "target": "done"},
        ]
        if has_err:
            s1_t.append({"event": "error.execution", "target": "err", "on": "record_err"})
            s2_t.append({"event": "error.execution", "target": "err", "on": "record_err"})
        states: dict[str, Any] = {
            "s1": {
                "initial": True,
                "enter": "record_enter",
                "exit": "record_exit",
                "transitions": s1_t,
            },
            "s2": {"enter": "record_enter", "exit": "record_exit", "transitions": s2_t},
            "done": {"final": True, "enter": "record_enter"},
        }
        if has_err:
            states["err"] = {
                "enter": "record_enter",
                "transitions": [{"event": "finish", "target": "done"}],
            }
        return states
    if topology == "compound_deep":
        return {
            "outer": {
                "initial": True,
                "enter": "record_enter",
                "exit": "record_exit",
                "transitions": [
                    {"event": "leave_outer", "target": "outside", "on": "record_on"},
                    {"event": "finish", "target": "top_done"},
                ],
                "states": {
                    "inner": {
                        "initial": True,
                        "enter": "record_enter",
                        "exit": "record_exit",
                        "transitions": [
                            {"event": "done.state.inner", "target": "sibling", "on": "record_on"}
                        ],
                        "states": {
                            "leaf_a": {
                                "initial": True,
                                "enter": "record_enter",
                                "exit": "record_exit",
                                "transitions": [
                                    {"event": "step", "target": "leaf_b", "on": "record_on"},
                                    {
                                        "event": "to_empty",
                                        "target": "empty_box",
                                        "on": "record_on",
                                    },
                                ],
                            },
                            "leaf_b": {
                                "enter": "record_enter",
                                "exit": "record_exit",
                                "transitions": [
                                    {"event": "step", "target": "leaf_a", "on": "record_on"},
                                    {
                                        "event": "to_enclosing",
                                        "target": "inner",
                                        "on": "record_on",
                                    },
                                    {"event": "finish_inner", "target": "inner_done"},
                                ],
                            },
                            "inner_done": {"final": True, "enter": "record_enter"},
                        },
                    },
                    "empty_box": {
                        "enter": "record_enter",
                        "exit": "record_exit",
                        "transitions": [
                            {
                                "event": "done.state.empty_box",
                                "target": "sibling",
                                "on": "record_on",
                            }
                        ],
                        "states": {
                            "eb_child": {
                                "enter": "record_enter",
                                "transitions": [{"event": "back_inner", "target": "inner"}],
                            }
                        },
                    },
                    "sibling": {
                        "enter": "record_enter",
                        "transitions": [
                            {"event": "enter_eb", "target": "eb_child"},
                            {"event": "back_inner", "target": "inner", "on": "record_on"},
                        ],
                    },
                },
            },
            "outside": {
                "enter": "record_enter",
                "transitions": [
                    {"event": "enter_deep", "target": "leaf_b", "on": "record_on"},
                    {"event": "finish", "target": "top_done"},
                ],
            },
            "top_done": {"final": True, "enter": "record_enter"},
        }
    if topology == "parallel_regions":
        return {
            "active": {
                "initial": True,
                "parallel": True,
                "enter": "record_enter",
                "exit": "record_exit",
                "transitions": [
                    {"event": "pause", "target": "idle", "on": "record_on"},
                    {"event": "done.state.active", "target": "all_done", "on": "record_on"},
                ],
                "states": {
                    "r1": {
                        "states": {
                            "a1": {
                                "initial": True,
                                "enter": "record_enter",
                                "transitions": [
                                    {"event": "step_both", "target": "a2", "on": "record_on"},
                                    {"event": "fin_r1", "target": "a_done"},
                                ],
                            },
                            "a2": {
                                "enter": "record_enter",
                                "transitions": [
                                    {"event": "step_both", "target": "a1", "on": "record_on"},
                                    {
                                        "event": "to_enclosing_p",
                                        "target": "active",
                                        "on": "record_on",
                                    },
                                    {"event": "fin_r1", "target": "a_done"},
                                ],
                            },
                            "a_done": {"final": True, "enter": "record_enter"},
                        }
                    },
                    "r2": {
                        "states": {
                            "b1": {
                                "initial": True,
                                "enter": "record_enter",
                                "transitions": [
                                    {"event": "step_both", "target": "b2", "on": "record_on"},
                                    {"event": "fin_r2", "target": "b_done"},
                                ],
                            },
                            "b2": {
                                "enter": "record_enter",
                                "transitions": [
                                    {"event": "step_both", "target": "b1", "on": "record_on"},
                                    {"event": "fin_r2", "target": "b_done"},
                                ],
                            },
                            "b_done": {"final": True, "enter": "record_enter"},
                        }
                    },
                },
            },
            "idle": {
                "enter": "record_enter",
                "transitions": [
                    {"event": "resume", "target": "active", "on": "record_on"},
                    {"event": "finish", "target": "all_done"},
                ],
            },
            "all_done": {"final": True, "enter": "record_enter"},
        }
    raise ValueError(f"Unsupported native JSON topology: {topology}")


def _load_validated_json_chart(topology: str, profile: FlagProfile) -> type[StateChart]:
    doc = {
        "name": f"Json_{topology}_{profile.name}",
        "options": profile.effective_flags(),
        "states": _native_states_for_topology(topology, profile.has_error_handler),
    }
    return io_load(json.dumps(doc), format="json", validate=True)


def _io_parity_actions(topology: str) -> list[StepAction]:
    events_by_topo = {
        "flat_self": ["self_int", "noop_tl", "self_ext", "go", "unknown_ev", "go", "finish"],
        "compound_deep": [
            "step",
            "to_enclosing",
            "to_empty",
            "back_inner",
            "leave_outer",
            "enter_deep",
            "finish_inner",
            "finish",
        ],
        "parallel_regions": [
            "step_both",
            "to_enclosing_p",
            "pause",
            "resume",
            "fin_r1",
            "fin_r2",
        ],
    }
    return [StepAction(kind=ActionKind.SEND, event=ev) for ev in events_by_topo[topology]]


class TestFrontendEquivalence:
    """Assert DSL vs dict IO vs schema-validated native JSON IO produce identical execution."""

    @pytest.mark.parametrize("topology", ["flat_self", "compound_deep", "parallel_regions"])
    @pytest.mark.parametrize("flags_name", list(FLAG_PROFILES.keys()))
    def test_dsl_vs_validated_json_io(self, topology: str, flags_name: str):
        profile = FLAG_PROFILES[flags_name]
        dsl_cls = _build_dsl_for_io_parity(topology, flags_name)
        json_cls = _load_validated_json_chart(topology, profile)

        actions = _io_parity_actions(topology)
        ctx = f"{topology}-{flags_name}"

        dsl_fast = run_sync_sequence(lambda: dsl_cls(model=_IoParityModel()), actions)
        json_fast = run_sync_sequence(lambda: json_cls(model=_IoParityModel()), actions)
        json_ref = run_sync_sequence(
            lambda: json_cls(model=_IoParityModel()), actions, reference_mode=True
        )
        json_async = run_async_sequence(
            lambda: json_cls(model=_IoParityModel(), listeners=[AsyncNoopListener()]),
            actions,
        )

        assert_snapshots_equal("dsl_sync", dsl_fast, "json_sync_fast", json_fast, context=ctx)
        assert_snapshots_equal("json_sync_fast", json_fast, "json_sync_ref", json_ref, context=ctx)
        assert_snapshots_equal("json_sync_fast", json_fast, "json_async", json_async, context=ctx)

    @pytest.mark.parametrize("topology", list(DICT_TOPOLOGIES.keys()))
    @pytest.mark.parametrize("flags_name", ["preset_sm", "preset_sc", "preset_uml"])
    def test_dsl_vs_dict_io_exact_parity(self, topology: str, flags_name: str):
        dsl_cls = build_chart_class("dsl", topology, flags_name, "inline_di_attrs")
        dict_cls = build_chart_class("io_dict", topology, flags_name, "inline_di_attrs")
        actions = build_action_sequence(topology, "default_send")
        ctx = f"dsl-vs-dict-{topology}-{flags_name}"

        dsl_snaps = run_sync_sequence(lambda: dsl_cls(), actions)
        dict_snaps = run_sync_sequence(lambda: dict_cls(), actions)
        dict_async = run_async_sequence(lambda: dict_cls(listeners=[AsyncNoopListener()]), actions)

        assert_snapshots_equal("dsl", dsl_snaps, "io_dict", dict_snaps, context=ctx)
        assert_snapshots_equal("io_dict", dict_snaps, "io_dict_async", dict_async, context=ctx)


class TestErrorAndAsyncCallbackOrderingParity:
    def test_error_during_error_execution_matches_across_all_engines(self):
        class ErrInErrChart(StateChart):
            s1 = State(initial=True)
            s2 = State()
            err = State()
            done = State(final=True)

            boom = s1.to(s2, on="raise_first")
            error_execution = s1.to(err, on="raise_in_err") | s2.to(err, on="raise_in_err")
            finish = s1.to(done) | s2.to(done) | err.to(done)

            def __init__(self, **kwargs: Any):
                self._trace = TraceRecorder()
                super().__init__(**kwargs)

            def raise_first(self) -> None:
                self._trace.record("raise_first", "boom", self)
                raise RuntimeError("first")

            def raise_in_err(self) -> None:
                self._trace.record("raise_in_err", "error.execution", self)
                raise RuntimeError("second")

            def on_enter_state(self, state: Any) -> None:
                self._trace.record("enter", state.id, self)

        actions = [
            StepAction(kind=ActionKind.SEND, event="boom"),
            StepAction(kind=ActionKind.SEND, event="finish"),
        ]
        fast_snaps = run_sync_sequence(ErrInErrChart, actions, reference_mode=False)
        ref_snaps = run_sync_sequence(ErrInErrChart, actions, reference_mode=True)
        async_snaps = run_async_sequence(
            lambda: ErrInErrChart(listeners=[AsyncNoopListener()]), actions
        )

        assert_snapshots_equal(
            "sync_fast", fast_snaps, "sync_ref", ref_snaps, context="err_in_err"
        )
        assert_snapshots_equal(
            "sync_fast", fast_snaps, "async_engine", async_snaps, context="err_in_err"
        )

    @pytest.mark.parametrize("with_prepare", [False, True], ids=["compiled_ctx", "with_prepare"])
    def test_multiple_callbacks_short_circuit_on_exception_in_sync_and_async(
        self, with_prepare: bool
    ):
        class MultiCbChart(StateChart):
            catch_errors_as_events = False

            s1 = State(initial=True)
            s2 = State(final=True)
            go = s1.to(s2, on=["first_cb", "second_cb"])

            def __init__(self, **kwargs: Any):
                self._trace = TraceRecorder()
                super().__init__(**kwargs)

            def first_cb(self) -> None:
                self._trace.record("first", "go", self)
                raise RuntimeError("stop_here")

            def second_cb(self) -> None:
                self._trace.record("second", "go", self)

        if with_prepare:

            class MultiCbPrepareChart(MultiCbChart):
                def prepare_event(self) -> dict[str, Any]:
                    return {"prep": True}

            chart_cls: type[StateChart] = MultiCbPrepareChart
        else:
            chart_cls = MultiCbChart

        actions = [StepAction(kind=ActionKind.SEND, event="go")]
        fast_snaps = run_sync_sequence(chart_cls, actions, reference_mode=False)
        ref_snaps = run_sync_sequence(chart_cls, actions, reference_mode=True)
        async_snaps = run_async_sequence(
            lambda: chart_cls(listeners=[AsyncNoopListener()]), actions
        )

        ctx = f"multi_cb_prepare={with_prepare}"
        assert_snapshots_equal("sync_fast", fast_snaps, "sync_ref", ref_snaps, context=ctx)
        assert_snapshots_equal("sync_fast", fast_snaps, "async_engine", async_snaps, context=ctx)
        assert all(entry[0] != "second" for entry in fast_snaps[1].trace_slice)

    @pytest.mark.parametrize("with_prepare", [False, True], ids=["compiled_ctx", "with_prepare"])
    async def test_async_callbacks_execute_sequentially_across_await_yields(
        self, with_prepare: bool
    ):
        order: list[str] = []

        class SeqAsyncChart(StateChart):
            catch_errors_as_events = False

            s1 = State(initial=True)
            s2 = State(final=True)
            go = s1.to(s2, on=["first_async", "second_async"])

            async def first_async(self) -> str:
                order.append("first_start")
                await asyncio.sleep(0)
                order.append("first_end")
                return "r1"

            async def second_async(self) -> str:
                order.append("second_start")
                await asyncio.sleep(0)
                order.append("second_end")
                return "r2"

        if with_prepare:

            class SeqAsyncPrepareChart(SeqAsyncChart):
                def prepare_event(self) -> dict[str, Any]:
                    return {"prep": True}

            sm: StateChart = SeqAsyncPrepareChart()
        else:
            sm = SeqAsyncChart()

        await sm.activate_initial_state()
        result = await sm.send("go")
        assert result == ["r1", "r2"]
        assert order == ["first_start", "first_end", "second_start", "second_end"]
