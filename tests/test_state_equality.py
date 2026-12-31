"""States are identified by their ``value``, so states that share an id stay distinct."""

import copy
import pickle
import subprocess
import sys
from unittest import mock

import pytest
from statemachine.contrib.diagram.extract import extract
from statemachine.contrib.diagram.model import DiagramGraph
from statemachine.contrib.diagram.model import DiagramState
from statemachine.io import create_machine_class_from_definition
from statemachine.orderedset import OrderedSet

from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import UMLStateMachine


class Order(StateChart):
    draft = State("Draft", value=1, initial=True)
    paid = State("Paid", value=2, final=True)
    pay = draft.to(paid)


class ExpressOrder(Order):
    pass


class Regions(StateChart):
    off = State(initial=True)

    class p(State.Parallel):
        class a(State.Compound):
            idle = State("Idle", value="a_idle", initial=True)
            busy = State("Busy", value="a_busy")
            go_a = idle.to(busy)

        class b(State.Compound):
            idle = State("Idle", value="b_idle", initial=True)
            busy = State("Busy", value="b_busy")
            go_b = idle.to(busy)

    enter = off.to(p)
    leave = p.to(off)
    leave_from_b = p.b.busy.to(off)
    go_both = p.a.idle.to(p.a.busy) | p.b.idle.to(p.b.busy)

    def __init__(self, **kwargs):
        self.trace: list[str] = []
        super().__init__(**kwargs)

    def on_enter_state(self, state):
        self.trace.append(f"enter {state.value}")

    def on_exit_state(self, state):
        self.trace.append(f"exit {state.value}")


class UMLRegions(Regions, UMLStateMachine):
    pass


class TestMeaningOfEquality:
    def test_same_state_through_class_instance_and_subclass(self):
        sm = Order()
        other = Order()

        views = [Order.draft, ExpressOrder.draft, sm.draft, other.draft, ExpressOrder().draft]

        assert all(left == right for left in views for right in views)
        assert len(set(views)) == 1

    @pytest.mark.parametrize("duplicate", [copy.copy, copy.deepcopy])
    @pytest.mark.parametrize("state", [Order.draft, Order().draft, Regions.p.a.idle])
    def test_copy_is_equal_and_has_the_same_hash(self, duplicate, state):
        copied = duplicate(state)

        assert copied == state
        assert hash(copied) == hash(state)

    def test_pickled_state_hashes_like_its_value_in_another_process(self):
        script = (
            "import pickle, sys;"
            "state = pickle.loads(sys.stdin.buffer.read());"
            "assert state == 'only'; assert hash(state) == hash('only')"
        )
        subprocess.run(
            [sys.executable, "-c", script], input=pickle.dumps(State(value="only")), check=True
        )

    def test_same_id_and_name_with_another_value_is_another_state(self):
        assert Regions.p.a.idle != Regions.p.b.idle
        assert len(OrderedSet([Regions.p.a.idle, Regions.p.b.idle])) == 2

    def test_state_equals_its_raw_value_and_agrees_on_the_hash(self):
        sm = Order()

        assert Order.draft == 1
        assert sm.draft == 1
        assert Order.draft != 2
        assert hash(Order.draft) == hash(sm.draft) == hash(1)
        assert 1 in sm.configuration
        assert sm.configuration == {1}

    def test_states_without_a_value_are_equal_only_to_themselves(self):
        state = State("Draft")
        same_state = state

        assert state == same_state
        assert state != State("Draft")
        assert state != None  # noqa: E711
        assert len({state, State("Draft")}) == 2

    def test_root_is_equal_only_to_itself(self):
        root = Order._root_state

        assert root == Order()._engine._root
        assert root != ExpressOrder._root_state
        assert root != root.value
        assert Order.draft != root
        assert State(value=root.value) != root

    def test_history_state_is_not_the_state_with_the_same_value(self):
        class Player(StateChart):
            class playing(State.Compound):
                track = State(initial=True)
                h = HistoryState(value="playing")

        assert Player.playing != Player.playing.h
        assert Player().playing.h == Player.playing.h

    @pytest.mark.parametrize("state", [State("Draft"), Order.draft])
    def test_comparison_with_another_type_lets_it_answer(self, state):
        assert state == mock.ANY
        assert mock.ANY == state


@pytest.mark.timeout(5)
class TestSharedIdsAcrossStates:
    async def test_flat_configuration_accepts_raw_values(self, sm_runner):
        sm = await sm_runner.start(Order)
        assert 1 in sm.configuration

        await sm_runner.send(sm, "pay")

        assert sm.configuration == {2}

    @pytest.mark.parametrize("cls", [Regions, UMLRegions])
    async def test_every_region_is_entered_and_exited(self, sm_runner, cls):
        sm = await sm_runner.start(cls)
        sm.trace.clear()

        await sm_runner.send(sm, "enter")
        assert list(sm.configuration_values) == ["p", "a", "a_idle", "b", "b_idle"]
        assert sm.p.a.idle.is_active
        assert sm.p.b.idle.is_active

        await sm_runner.send(sm, "leave")
        assert list(sm.configuration_values) == ["off"]
        entered, exited = sm.trace[1:6], sm.trace[6:-1]
        assert entered == ["enter p", "enter a", "enter a_idle", "enter b", "enter b_idle"]
        assert sorted(exited) == ["exit a", "exit a_idle", "exit b", "exit b_idle", "exit p"]

    @pytest.mark.parametrize("cls", [Regions, UMLRegions])
    async def test_regions_move_independently(self, sm_runner, cls):
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "enter")

        await sm_runner.send(sm, "go_b")
        assert set(sm.configuration_values) == {"p", "a", "a_idle", "b", "b_busy"}

        await sm_runner.send(sm, "go_a")
        assert set(sm.configuration_values) == {"p", "a", "a_busy", "b", "b_busy"}

    @pytest.mark.parametrize("cls", [Regions, UMLRegions])
    async def test_one_event_moves_both_regions(self, sm_runner, cls):
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "enter")

        await sm_runner.send(sm, "go_both")

        assert set(sm.configuration_values) == {"p", "a", "a_busy", "b", "b_busy"}

    @pytest.mark.parametrize("cls", [Regions, UMLRegions])
    async def test_transition_out_of_the_second_region(self, sm_runner, cls):
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "enter")
        await sm_runner.send(sm, "go_b")

        await sm_runner.send(sm, "leave_from_b")

        assert list(sm.configuration_values) == ["off"]

    async def test_parallel_completes_only_when_every_region_is_final(self, sm_runner):
        class Build(StateChart):
            class p(State.Parallel, initial=True):
                class lint(State.Compound):
                    linting = State(initial=True)
                    done = State(value="lint_done", final=True)
                    lint_ok = linting.to(done)

                class test(State.Compound):
                    testing = State(initial=True)
                    done = State(value="test_done", final=True)
                    test_ok = testing.to(done)

            published = State(final=True)
            done_state_p = p.to(published)

        sm = await sm_runner.start(Build)

        await sm_runner.send(sm, "lint_ok")
        assert set(sm.configuration_values) == {"p", "lint", "lint_done", "test", "testing"}

        await sm_runner.send(sm, "test_ok")
        assert list(sm.configuration_values) == ["published"]

    async def test_compound_nested_in_a_compound_with_the_same_id(self, sm_runner):
        class Nested(StateChart):
            off = State(initial=True)

            class run(State.Compound):
                warmup = State(initial=True)

                class run(State.Compound, value="inner_run"):
                    slow = State(initial=True)
                    fast = State()

            start = off.to(run.run.fast)
            stop = run.to(off)

        sm = await sm_runner.start(Nested)

        await sm_runner.send(sm, "start")
        assert set(sm.configuration_values) == {"run", "inner_run", "fast"}

        await sm_runner.send(sm, "stop")
        assert list(sm.configuration_values) == ["off"]

    @pytest.mark.parametrize("history_type", ["shallow", "deep"])
    async def test_history_restores_the_region_that_recorded_it(self, sm_runner, history_type):
        class Resumable(StateChart):
            off = State(initial=True)

            class p(State.Parallel):
                class a(State.Compound):
                    idle = State("Idle", value="a_idle", initial=True)
                    busy = State("Busy", value="a_busy")
                    h = HistoryState(value="a_h", type=history_type)
                    go_a = idle.to(busy)

                class b(State.Compound):
                    idle = State("Idle", value="b_idle", initial=True)
                    busy = State("Busy", value="b_busy")
                    h = HistoryState(value="b_h", type=history_type)
                    go_b = idle.to(busy)

            enter = off.to(p)
            leave = p.to(off)
            resume_b = off.to(p.b.h)

        sm = await sm_runner.start(Resumable)
        for event in ("enter", "go_b", "leave", "resume_b"):
            await sm_runner.send(sm, event)

        assert set(sm.configuration_values) == {"p", "a", "a_idle", "b", "b_busy"}

    async def test_internal_transition_to_history_with_the_value_of_its_parent(self, sm_runner):
        class Player(StateChart):
            class playing(State.Compound, initial=True):
                track_1 = State(initial=True)
                track_2 = State()
                h = HistoryState(value="playing")
                skip = track_1.to(track_2)

            restart = playing.to(playing.h, internal=True)

        sm = await sm_runner.start(Player)
        await sm_runner.send(sm, "skip")

        await sm_runner.send(sm, "restart")

        assert set(sm.configuration_values) == {"playing", "track_1"}

    async def test_leaving_a_state_keeps_the_invocation_of_the_other_region(self, sm_runner):
        def wait(ctx):
            ctx.cancelled.wait(timeout=3)

        class Workers(StateChart):
            class p(State.Parallel, initial=True):
                class a(State.Compound):
                    idle = State("A idle", value="a_idle", initial=True, invoke=wait)
                    busy = State(value="a_busy")
                    go_a = idle.to(busy)

                class b(State.Compound):
                    idle = State("B idle", value="b_idle", initial=True, invoke=wait)
                    busy = State(value="b_busy")
                    go_b = idle.to(busy)

        sm = await sm_runner.start(Workers)
        await sm_runner.sleep(0.05)
        invocations = list(sm._engine._invoke_manager._active.values())
        assert len(invocations) == 2

        await sm_runner.send(sm, "go_a")
        assert [inv.ctx.cancelled.is_set() for inv in invocations] == [True, False]

        await sm_runner.send(sm, "go_b")
        assert [inv.ctx.cancelled.is_set() for inv in invocations] == [True, True]

    async def test_leaving_a_state_keeps_the_pending_invocation_of_the_other_region(
        self, sm_runner
    ):
        invoked: list[str] = []

        class Workers(StateChart):
            class p(State.Parallel, initial=True):
                class a(State.Compound):
                    idle = State(value="a_idle", initial=True, invoke=lambda: invoked.append("a"))
                    busy = State(value="a_busy")
                    idle.to(busy)

                class b(State.Compound):
                    idle = State(value="b_idle", initial=True, invoke=lambda: invoked.append("b"))

        await sm_runner.start(Workers)
        await sm_runner.sleep(0.05)

        assert invoked == ["b"]


def _flatten(states: list[DiagramState]) -> list[DiagramState]:
    return [found for state in states for found in (state, *_flatten(state.children))]


class TestDiagram:
    @staticmethod
    def _edges(graph: DiagramGraph) -> set[tuple[str, str, str]]:
        return {
            (t.source, target, t.event)
            for t in graph.transitions
            if not t.is_initial
            for target in t.targets
        }

    def test_states_sharing_an_id_get_their_own_nodes(self):
        graph = extract(Regions)

        ids = [state.id for state in _flatten(graph.states)]
        assert ids == ["off", "p", "a", "p.a.idle", "p.a.busy", "b", "p.b.idle", "p.b.busy"]
        assert {("p.a.idle", "p.a.busy", "Go a"), ("p.b.idle", "p.b.busy", "Go b")} <= self._edges(
            graph
        )

    def test_each_region_marks_its_own_active_state(self):
        sm = Regions()
        sm.send("enter")
        sm.send("go_b")

        active = {state.id for state in _flatten(extract(sm).states) if state.is_active}

        assert active == {"p", "a", "p.a.idle", "b", "p.b.busy"}

    def test_mermaid_highlights_the_active_state_of_each_region(self):
        sm = Regions()
        sm.send("enter")
        sm.send("go_b")

        lines = format(sm, "mermaid").splitlines()

        highlighted = [line.split()[1] for line in lines if line.startswith("    class ")]
        assert highlighted == ["p_a_idle", "a", "p_b_busy", "b", "p"]

    def test_qualified_node_id_avoids_an_existing_id(self):
        Clash = create_machine_class_from_definition(
            "Clash",
            states={
                "idle": {"initial": True, "on": {"go": [{"target": "p"}]}},
                "p": {
                    "on": {"restart": [{"target": "p"}]},
                    "states": {
                        "idle": {
                            "value": "inner",
                            "initial": True,
                            "on": {"next": [{"target": "p.idle"}]},
                        },
                        "p.idle": {},
                    },
                },
            },
        )

        ids = [state.id for state in _flatten(extract(Clash).states)]

        assert ids == ["idle", "p", "p.idle_", "p.idle"]

    def test_top_level_state_keeps_its_id(self):
        class Nested(StateChart):
            class run(State.Compound, initial=True):
                class run(State.Compound, value="inner", initial=True):
                    fast = State(initial=True)

        assert [state.id for state in _flatten(extract(Nested).states)] == [
            "run",
            "run.run",
            "fast",
        ]

    def test_paths_that_join_to_the_same_text_get_distinct_ids(self):
        Joined = create_machine_class_from_definition(
            "Joined",
            states={
                "p": {
                    "initial": True,
                    "on": {"go": [{"target": "p.a"}]},
                    "states": {
                        "a.b": {
                            "initial": True,
                            "states": {"idle": {"value": 1, "initial": True}},
                        }
                    },
                },
                "p.a": {
                    "on": {"back": [{"target": "p"}]},
                    "states": {
                        "b": {
                            "initial": True,
                            "states": {"idle": {"value": 2, "initial": True}},
                        }
                    },
                },
            },
        )

        ids = [state.id for state in _flatten(extract(Joined).states)]

        assert ids == ["p", "a.b", "p.a.b.idle", "p.a", "b", "p.a.b.idle_"]
