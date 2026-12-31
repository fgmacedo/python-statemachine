"""Tests for UMLStateMachine and the independent empty-region / enclosing-target flags."""

import re
from inspect import isawaitable

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.model import Model

from statemachine import HistoryState
from statemachine import HistoryType
from statemachine import State
from statemachine import StateChart
from statemachine import UMLStateMachine


class TestUMLStateMachinePreset:
    def test_inherits_statechart_with_uml_flag_defaults(self):
        assert issubclass(UMLStateMachine, StateChart)
        assert UMLStateMachine.allow_event_without_transition is True
        assert UMLStateMachine.atomic_configuration_update is False
        assert UMLStateMachine.catch_errors_as_events is False
        assert UMLStateMachine.allow_empty_regions is True
        assert UMLStateMachine.complete_on_enclosing_target is True

    async def test_propagates_callback_errors_instead_of_error_execution(self, sm_runner):
        class FailingUML(UMLStateMachine):
            s1 = State(initial=True)
            s2 = State(final=True)
            go = s1.to(s2, on="boom")

            def boom(self):
                raise RuntimeError("uml boom")

        sm = await sm_runner.start(FailingUML)
        with pytest.raises(RuntimeError, match="uml boom"):
            await sm_runner.send(sm, "go")


class TestAllowEmptyRegions:
    async def test_entering_initial_less_compound_completes_without_entering_child(
        self, sm_runner
    ):
        trace: list[str] = []

        class Chart(StateChart):
            allow_empty_regions = True
            validate_disconnected_states = False

            waiting = State(initial=True)

            class s1(State.Compound):
                s1_1 = State()
                s1_end = State(final=True)
                s1_1.to(s1_end)

            done = State(final=True)
            start = waiting.to(s1)
            done_state_s1 = s1.to(done)

            def on_enter_state(self, state):
                trace.append(f"enter:{state.id}")

            def on_exit_state(self, state):
                trace.append(f"exit:{state.id}")

        sm = await sm_runner.start(Chart)
        trace.clear()
        await sm_runner.send(sm, "start")

        assert set(sm.configuration_values) == {"done"}
        assert sm.is_terminated is True
        assert trace == ["exit:waiting", "enter:s1", "exit:s1", "enter:done"]

    async def test_empty_compound_stays_active_and_handles_events_without_done_transition(
        self, sm_runner
    ):
        class Chart(StateChart):
            allow_empty_regions = True
            validate_disconnected_states = False

            waiting = State(initial=True)

            class s1(State.Compound):
                a = State()
                b = State(final=True)
                step = a.to(b)

            done = State(final=True)
            enter_empty = waiting.to(s1)
            enter_child = waiting.to(s1.a)
            leave = s1.to(done)

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "enter_empty")

        assert set(sm.configuration_values) == {"s1"}
        assert sm.current_state_value == "s1"
        assert sm.s1.is_active is True
        assert sm.s1.a.is_active is False
        assert [e.id for e in sm.allowed_events] == ["leave"]
        enabled = sm.enabled_events()
        if isawaitable(enabled):
            enabled = await enabled
        assert [e.id for e in enabled] == ["leave"]

        await sm_runner.send(sm, "leave")
        assert set(sm.configuration_values) == {"done"}

        # Explicit entry into a child still enters normally without firing done.state.
        sm2 = await sm_runner.start(Chart)
        await sm_runner.send(sm2, "enter_child")
        assert set(sm2.configuration_values) == {"s1", "a"}
        await sm_runner.send(sm2, "step")
        assert set(sm2.configuration_values) == {"s1", "b"}

    async def test_orthogonal_from_complete_on_enclosing_target(self, sm_runner):
        """With only allow_empty_regions=True, child -> parent still follows SCXML reset."""
        trace: list[str] = []

        class Chart(StateChart):
            allow_empty_regions = True

            class s1(State.Compound, initial=True):
                a = State(initial=True)
                b = State()
                step = a.to(b)

            done = State(final=True)
            reset = s1.b.to(s1)
            done_state_s1 = s1.to(done)

            def on_enter_state(self, state):
                trace.append(f"enter:{state.id}")

            def on_exit_state(self, state):
                trace.append(f"exit:{state.id}")

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "step")
        trace.clear()

        await sm_runner.send(sm, "reset")
        assert set(sm.configuration_values) == {"s1", "a"}
        assert trace == ["exit:b", "exit:s1", "enter:s1", "enter:a"]

    @pytest.mark.parametrize("atomic", [False, True], ids=["non_atomic", "atomic"])
    async def test_parallel_with_one_empty_and_one_active_region(self, sm_runner, atomic):
        class Chart(StateChart):
            allow_empty_regions = True
            atomic_configuration_update = atomic
            validate_disconnected_states = False

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    unused = State()

                class r2(State.Compound):
                    a = State(initial=True)
                    f = State(final=True)
                    finish_r2 = a.to(f, cond="In('r1') and not In('unused')")

            done = State(final=True)
            done_state_p = p.to(done)

        sm = await sm_runner.start(Chart)
        assert set(sm.configuration_values) == {"p", "r1", "r2", "a"}
        await sm_runner.send(sm, "finish_r2")
        assert set(sm.configuration_values) == {"done"}

    async def test_compound_region_directly_targeting_enclosing_parallel(self, sm_runner):
        exits: list[str] = []

        class Chart(StateChart):
            complete_on_enclosing_target = True

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    a = State(initial=True)

                class r2(State.Compound):
                    x = State(initial=True)
                    f = State(final=True)
                    finish_r2 = x.to(f)

            done = State(final=True)
            cancel_r1 = p.r1.to(p)
            done_state_p = p.to(done)

            def on_exit_state(self, state):
                exits.append(state.id)

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "cancel_r1")
        assert exits == ["a"]
        assert set(sm.configuration_values) == {"p", "r1", "r2", "x"}
        await sm_runner.send(sm, "finish_r2")
        assert set(sm.configuration_values) == {"done"}
        assert sm.is_terminated is True

    @pytest.mark.parametrize("atomic", [False, True], ids=["non_atomic", "atomic"])
    async def test_parallel_with_all_empty_regions_fires_done_once(self, sm_runner, atomic):
        fired: list[int] = []

        class Chart(StateChart):
            allow_empty_regions = True
            atomic_configuration_update = atomic
            validate_disconnected_states = False

            waiting = State(initial=True)

            class p(State.Parallel):
                class r1(State.Compound):
                    u1 = State()

                class r2(State.Compound):
                    u2 = State()

            done = State(final=True)
            go = waiting.to(p)
            done_state_p = p.to(done, on=lambda: fired.append(1))

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"done"}
        assert fired == [1]

    async def test_root_parallel_with_all_empty_regions_terminates(self, sm_runner):
        class Chart(StateChart):
            allow_empty_regions = True
            validate_disconnected_states = False

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    u1 = State()

                class r2(State.Compound):
                    u2 = State()

        sm = await sm_runner.start(Chart)
        assert set(sm.configuration_values) == {"p", "r1", "r2"}
        assert sm.is_terminated is True

    async def test_history_on_empty_region_clears_instead_of_recording_empty_list(self, sm_runner):
        class Chart(StateChart):
            allow_empty_regions = True
            validate_disconnected_states = False

            waiting = State(initial=True)

            class s1(State.Compound):
                a = State()
                b = State()
                h = HistoryState()
                hd = HistoryState(type=HistoryType.DEEP)
                step = a.to(b)

            out = State()
            enter_empty = waiting.to(s1)
            enter_a = waiting.to(s1.a)
            leave = s1.to(out)
            resume_shallow = out.to(s1.h)
            resume_deep = out.to(s1.hd)

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "enter_empty")
        assert set(sm.configuration_values) == {"s1"}
        await sm_runner.send(sm, "leave")
        assert "h" not in sm.history_values
        assert "hd" not in sm.history_values

        await sm_runner.send(sm, "resume_shallow")
        assert set(sm.configuration_values) == {"s1"}
        await sm_runner.send(sm, "leave")
        await sm_runner.send(sm, "resume_deep")
        assert set(sm.configuration_values) == {"s1"}

        # Populated visit records history; a subsequent empty visit clears it via pop().
        sm2 = await sm_runner.start(Chart)
        await sm_runner.send(sm2, "enter_a")
        await sm_runner.send(sm2, "step")
        await sm_runner.send(sm2, "leave")
        assert "h" in sm2.history_values
        assert "hd" in sm2.history_values
        await sm_runner.send(sm2, "resume_shallow")
        assert set(sm2.configuration_values) == {"s1", "b"}

        # Re-enter empty, then leave: previously recorded history must be cleared.
        await sm_runner.send(sm2, "leave")
        sm2.current_state_value = "waiting"
        await sm_runner.send(sm2, "enter_empty")
        assert set(sm2.configuration_values) == {"s1"}
        await sm_runner.send(sm2, "leave")
        assert "h" not in sm2.history_values
        assert "hd" not in sm2.history_values
        await sm_runner.send(sm2, "resume_shallow")
        assert set(sm2.configuration_values) == {"s1"}

    async def test_restore_from_model_and_start_value(self, sm_runner):
        class Chart(StateChart):
            allow_empty_regions = True
            validate_disconnected_states = False

            waiting = State(initial=True)

            class s1(State.Compound):
                a = State()

            done = State(final=True)
            go = waiting.to(s1)
            leave = s1.to(done)

        model = Model()
        model.state = "s1"
        sm = await sm_runner.start(Chart, model=model)
        assert set(sm.configuration_values) == {"s1"}
        await sm_runner.send(sm, "leave")
        assert set(sm.configuration_values) == {"done"}

        sm_start = await sm_runner.start(Chart, start_value="s1")
        assert set(sm_start.configuration_values) == {"s1"}

    def test_disconnected_validator_catches_unreachable_child_and_accepts_explicit_entry(self):
        with pytest.raises(InvalidDefinition, match="orphan"):

            class Broken(StateChart):
                allow_empty_regions = True
                waiting = State(initial=True)

                class s1(State.Compound):
                    orphan = State()

                done = State(final=True)
                go = waiting.to(s1)
                leave = s1.to(done)

        class Reachable(StateChart):
            allow_empty_regions = True
            waiting = State(initial=True)

            class s1(State.Compound):
                child = State()

            done = State(final=True)
            go_empty = waiting.to(s1)
            go_child = waiting.to(s1.child)
            leave = s1.to(done)

        assert not Reachable.s1.child.initial

    def test_diagrams_omit_initial_marker_inside_empty_region_compound(self):
        class Chart(StateChart):
            allow_empty_regions = True
            validate_disconnected_states = False

            waiting = State(initial=True)

            class s1(State.Compound):
                a = State()
                b = State(final=True)
                step = a.to(b)

            done = State(final=True)
            enter_s1 = waiting.to(s1)
            leave_s1 = s1.to(done)

        sm = Chart()
        sm.send("enter_s1")

        dot_src = format(sm, "dot")
        mermaid_src = format(sm, "mermaid")
        md_src = format(sm, "md")
        rst_src = format(sm, "rst")

        assert re.search(r"__initial_\d+ -> waiting", dot_src)
        assert not re.search(r"__initial_\d+ -> a\b", dot_src)
        assert "[*] --> waiting" in mermaid_src
        assert "[*] --> a" not in mermaid_src
        assert "class s1 active" in mermaid_src
        assert "S1" in md_src
        assert "S1" in rst_src

    async def test_top_level_still_defaults_to_first_state_while_nested_stays_empty(
        self, sm_runner
    ):
        from statemachine.contrib.diagram.extract import extract

        class Chart(UMLStateMachine):
            validate_disconnected_states = False

            waiting = State()

            class work(State.Compound):
                step = State()

            done = State(final=True)
            start = waiting.to(work)
            done_state_work = work.to(done)

        sm = await sm_runner.start(Chart)
        assert set(sm.configuration_values) == {"waiting"}

        graph = extract(Chart)
        top_by_id = {s.id: s for s in graph.states}
        assert top_by_id["waiting"].is_initial is True
        assert all(not child.is_initial for child in top_by_id["work"].children)

        await sm_runner.send(sm, "start")
        assert set(sm.configuration_values) == {"done"}

    async def test_internal_transition_to_unrecorded_history_empties_and_completes(
        self, sm_runner
    ):
        class Chart(UMLStateMachine):
            validate_disconnected_states = False

            waiting = State(initial=True)

            class s1(State.Compound):
                a = State()
                h = HistoryState()

            done = State(final=True)
            enter_a = waiting.to(s1.a)
            reenter_h = s1.to(s1.h, internal=True)
            done_state_s1 = s1.to(done)

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "enter_a")
        assert set(sm.configuration_values) == {"s1", "a"}
        await sm_runner.send(sm, "reenter_h")
        assert set(sm.configuration_values) == {"done"}

    async def test_parallel_does_not_fire_done_prematurely_when_sibling_initial_ordered_later(
        self, sm_runner
    ):
        class Chart(UMLStateMachine):
            validate_disconnected_states = False

            waiting = State(initial=True)

            class p(State.Parallel):
                class r1(State.Compound):
                    other = State()
                    a = State(initial=True)
                    f1 = State(final=True)
                    finish_r1 = a.to(f1)

                class r2(State.Compound):
                    unused = State()

            done = State(final=True)
            go = waiting.to(p)
            done_state_p = p.to(done)

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"p", "r1", "a", "r2"}
        await sm_runner.send(sm, "finish_r1")
        assert set(sm.configuration_values) == {"done"}

    @pytest.mark.parametrize("atomic", [False, True], ids=["non_atomic", "atomic"])
    async def test_region_done_state_fires_before_parallel_done_state(self, sm_runner, atomic):
        trace: list[str] = []

        class Chart(UMLStateMachine):
            atomic_configuration_update = atomic
            validate_disconnected_states = False

            waiting = State(initial=True)

            class p(State.Parallel):
                class r1(State.Compound):
                    a = State(initial=True)

                class r2(State.Compound):
                    b = State(initial=True)
                    c = State(final=True)

            done = State(final=True)
            go = waiting.to(p)
            complete_both = p.r1.a.to(p) | p.r2.b.to(p)
            done_state_r2 = p.r2.to(p.r2.c, internal=True, on=lambda: trace.append("done_r2"))
            done_state_p = p.to(done, on=lambda: trace.append("done_p"))

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "go")
        await sm_runner.send(sm, "complete_both")
        assert trace == ["done_r2", "done_p"]
        assert set(sm.configuration_values) == {"done"}


class TestCompleteOnEnclosingTarget:
    async def test_descendant_to_enclosing_compound_completes_without_reentry(self, sm_runner):
        trace: list[str] = []

        class Chart(StateChart):
            complete_on_enclosing_target = True

            wait = State(initial=True)

            class s1(State.Compound):
                s1_1 = State(initial=True)
                s1_2 = State()
                s1_1.to(s1_2)

            done = State(final=True)
            start = wait.to(s1)
            cont = s1.s1_2.to(s1, on=lambda: trace.append("effect"))
            done_state_s1 = s1.to(done)

            def on_enter_state(self, state):
                trace.append(f"enter:{state.id}")

            def on_exit_state(self, state):
                trace.append(f"exit:{state.id}")

        sm = await sm_runner.start(Chart)
        trace.clear()
        await sm_runner.send(sm, "start")
        await sm_runner.send(sm, "cont")

        assert set(sm.configuration_values) == {"done"}
        assert trace == [
            "exit:wait",
            "enter:s1",
            "enter:s1_1",
            "exit:s1_1",
            "enter:s1_2",
            "exit:s1_2",
            "effect",
            "exit:s1",
            "enter:done",
        ]

    async def test_orthogonal_from_allow_empty_regions(self, sm_runner):
        """With only complete_on_enclosing_target=True, missing initial still uses first child."""

        class Chart(StateChart):
            complete_on_enclosing_target = True

            class s1(State.Compound, initial=True):
                first = State()
                second = State(final=True)
                step = first.to(second)

        sm = await sm_runner.start(Chart)
        assert set(sm.configuration_values) == {"s1", "first"}

    async def test_descendant_to_enclosing_parallel_completes_only_its_region(self, sm_runner):
        class Chart(StateChart):
            complete_on_enclosing_target = True

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    a = State(initial=True)

                class r2(State.Compound):
                    x = State(initial=True)
                    f = State(final=True)
                    finish_r2 = x.to(f)

            done = State(final=True)
            complete_r1 = p.r1.a.to(p)
            done_state_p = p.to(done)

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "complete_r1")
        assert set(sm.configuration_values) == {"p", "r1", "r2", "x"}

        await sm_runner.send(sm, "finish_r2")
        assert set(sm.configuration_values) == {"done"}

    async def test_compound_region_directly_targeting_enclosing_parallel(self, sm_runner):
        exits: list[str] = []

        class Chart(StateChart):
            complete_on_enclosing_target = True

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    a = State(initial=True)

                class r2(State.Compound):
                    x = State(initial=True)
                    f = State(final=True)
                    finish_r2 = x.to(f)

            done = State(final=True)
            cancel_r1 = p.r1.to(p)
            done_state_p = p.to(done)

            def on_exit_state(self, state):
                exits.append(state.id)

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "cancel_r1")
        assert exits == ["a"]
        assert set(sm.configuration_values) == {"p", "r1", "r2", "x"}
        await sm_runner.send(sm, "finish_r2")
        assert set(sm.configuration_values) == {"done"}

    async def test_direct_atomic_child_of_parallel_falls_back_to_standard_lcca(self, sm_runner):
        """An atomic direct child of a parallel state has no compound region to empty."""
        exits: list[str] = []

        class Chart(StateChart):
            complete_on_enclosing_target = True

            class p(State.Parallel, initial=True):
                ps1 = State()
                ps2 = State()

            reset = p.ps1.to(p)

            def on_exit_state(self, state):
                exits.append(state.id)

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "reset")
        assert "p" in exits
        assert set(sm.configuration_values) == {"p", "ps1", "ps2"}

    async def test_descendant_to_enclosing_compound_stays_empty_without_done_transition(
        self, sm_runner
    ):
        class Chart(StateChart):
            complete_on_enclosing_target = True

            class s1(State.Compound, initial=True):
                a = State(initial=True)

            done = State(final=True)
            empty = s1.a.to(s1)
            leave = s1.to(done)

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "empty")
        assert set(sm.configuration_values) == {"s1"}
        await sm_runner.send(sm, "leave")
        assert set(sm.configuration_values) == {"done"}


class TestEmptyRegionConflictAndDoneData:
    async def test_empty_region_internal_transition_preempts_enclosing_exit(self, sm_runner):
        class Chart(UMLStateMachine):
            validate_disconnected_states = False

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    child = State()

                class r2(State.Compound):
                    a = State(initial=True)

            other = State(final=True)
            ev = p.r1.to(p.r1.child, internal=True) | p.to(other)

        sm = await sm_runner.start(Chart)
        assert set(sm.configuration_values) == {"p", "r1", "r2", "a"}
        await sm_runner.send(sm, "ev")
        assert set(sm.configuration_values) == {"p", "r1", "child", "r2", "a"}
        assert not sm.is_terminated

    async def test_empty_region_internal_transition_conflicts_with_sibling_exit(self, sm_runner):
        class ChartR1First(UMLStateMachine):
            validate_disconnected_states = False

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    child = State()

                class r2(State.Compound):
                    a = State(initial=True)

            other = State(final=True)
            ev = p.r1.to(p.r1.child, internal=True) | p.r2.a.to(other)

        sm1 = await sm_runner.start(ChartR1First)
        await sm_runner.send(sm1, "ev")
        assert set(sm1.configuration_values) == {"p", "r1", "child", "r2", "a"}
        assert not sm1.is_terminated

        class ChartR2First(UMLStateMachine):
            validate_disconnected_states = False

            class p(State.Parallel, initial=True):
                class r2(State.Compound):
                    a = State(initial=True)

                class r1(State.Compound):
                    child = State()

            other = State(final=True)
            ev = p.r1.to(p.r1.child, internal=True) | p.r2.a.to(other)

        sm2 = await sm_runner.start(ChartR2First)
        await sm_runner.send(sm2, "ev")
        assert set(sm2.configuration_values) == {"other"}
        assert sm2.is_terminated

    async def test_empty_region_internal_transition_runs_alongside_sibling_local_transition(
        self, sm_runner
    ):
        class Chart(UMLStateMachine):
            validate_disconnected_states = False

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    child = State()

                class r2(State.Compound):
                    a = State(initial=True)
                    b = State()

            ev = p.r1.to(p.r1.child, internal=True) | p.r2.a.to(p.r2.b)

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "ev")
        assert set(sm.configuration_values) == {"p", "r1", "child", "r2", "b"}

    async def test_atomic_internal_self_does_not_conflict_across_regions(self, sm_runner):
        trace: list[str] = []

        class Chart(UMLStateMachine):
            validate_disconnected_states = False

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    a = State(initial=True)

                class r2(State.Compound):
                    b = State(initial=True)
                    c = State()

            ev = p.r1.a.to.itself(internal=True, on=lambda: trace.append("self")) | p.r2.b.to(
                p.r2.c, on=lambda: trace.append("b_to_c")
            )

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "ev")
        assert set(sm.configuration_values) == {"p", "r1", "a", "r2", "c"}
        assert trace == ["self", "b_to_c"]

    async def test_parallel_merges_and_preserves_donedata_across_regions(self, sm_runner):
        received: list[dict] = []

        class MergedKwargsChart(UMLStateMachine):
            validate_disconnected_states = False

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    a = State(initial=True)
                    f1 = State(final=True, donedata=lambda: {"from_r1": 1})

                class r2(State.Compound):
                    b = State(initial=True)
                    f2 = State(final=True, donedata=lambda: {"from_r2": 2})

            done = State(final=True)
            finish_both = p.r1.a.to(p.r1.f1) | p.r2.b.to(p.r2.f2)
            done_state_p = p.to(done)

            def on_enter_done(self, from_r1=None, from_r2=None):
                received.append({"from_r1": from_r1, "from_r2": from_r2})

        sm0 = await sm_runner.start(MergedKwargsChart)
        await sm_runner.send(sm0, "finish_both")
        assert set(sm0.configuration_values) == {"done"}
        assert received == [{"from_r1": 1, "from_r2": 2}]

        received.clear()

        class KwargsPreservedChart(UMLStateMachine):
            validate_disconnected_states = False

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    a = State(initial=True)
                    f1 = State(final=True, donedata=lambda: {"from_r1": 1})

                class r2(State.Compound):
                    b = State(initial=True)

            done = State(final=True)
            finish_both = p.r1.a.to(p.r1.f1) | p.r2.b.to(p)
            done_state_p = p.to(done)

            def on_enter_done(self, from_r1=None):
                received.append({"from_r1": from_r1})

        sm1 = await sm_runner.start(KwargsPreservedChart)
        await sm_runner.send(sm1, "finish_both")
        assert set(sm1.configuration_values) == {"done"}
        assert received == [{"from_r1": 1}]

        received_args: list[tuple] = []

        class PositionalChart(UMLStateMachine):
            validate_disconnected_states = False

            class p(State.Parallel, initial=True):
                class r1(State.Compound):
                    a = State(initial=True)
                    f1 = State(final=True, donedata=lambda: "payload_r1")

                class r2(State.Compound):
                    b = State(initial=True)

            done = State(final=True)
            finish_both = p.r1.a.to(p.r1.f1) | p.r2.b.to(p)
            done_state_p = p.to(done)

            def on_enter_done(self, *args):
                received_args.append(args)

        sm2 = await sm_runner.start(PositionalChart)
        await sm_runner.send(sm2, "finish_both")
        assert set(sm2.configuration_values) == {"done"}
        assert received_args == [("payload_r1",)]
