"""Tests for graph traversal and O(N) final-state reachability analysis."""

import time

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.graph import states_without_path_to_final_states
from statemachine.graph import visit_connected_states
from statemachine.io import create_machine_class_from_definition

from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


class TestGraphReachability:
    def test_visit_connected_states_traverses_transitions_hierarchy_and_history(self):
        class Chart(StateChart):
            class outer(State.Compound, initial=True):
                a = State(initial=True)
                b = State()
                h = HistoryState()
                go = a.to(b)

            done = State(final=True)
            finish = outer.to(done)
            back = outer.b.to(outer.h)

        visited_ids = {s.id for s in visit_connected_states(Chart.outer)}
        assert {"outer", "a", "b", "h", "done"} <= visited_ids

    def test_states_without_path_to_final_states_handles_cycles_and_dead_ends(self):
        with pytest.raises(InvalidDefinition, match="no path to a final state"):

            class DeadCycle(StateChart):
                a = State(initial=True)
                b = State()
                c = State()
                done = State(final=True)

                to_done = a.to(done)
                to_trap = a.to(b)
                loop_bc = b.to(c) | c.to(b)

    def test_states_without_path_to_final_states_follows_multi_target_and_history_edges(self):
        cls = create_machine_class_from_definition(
            "MultiTargetFinalPath",
            states={
                "start": {"initial": True, "on": {"go": [{"target": "r1_end r2_end"}]}},
                "p": {
                    "parallel": True,
                    "states": {
                        "r1": {
                            "states": {
                                "r1_a": {"initial": True, "on": {"e1": [{"target": "r1_end"}]}},
                                "r1_end": {"final": True},
                            }
                        },
                        "r2": {
                            "states": {
                                "r2_a": {"initial": True, "on": {"e2": [{"target": "r2_end"}]}},
                                "r2_end": {"final": True},
                            }
                        },
                    },
                    "on": {"exit_p": [{"target": "done"}]},
                },
                "done": {"final": True},
            },
        )
        assert list(states_without_path_to_final_states(cls.states)) == []

    def test_states_without_path_to_final_states_follows_root_history_default_and_undefaulted(
        self,
    ):
        class UndefaultedRootHistory(StateChart):
            validate_trap_states = False
            start = State(initial=True)
            mid = State()
            done = State(final=True)
            h = HistoryState()

            to_mid = start.to(mid)
            to_done = start.to(done)
            via_h = mid.to(h)

        assert list(states_without_path_to_final_states(UndefaultedRootHistory.states)) == []

        class DefaultedRootHistory(StateChart):
            validate_trap_states = False
            start = State(initial=True)
            mid = State()
            done = State(final=True)
            h = HistoryState()
            h.to(done)

            to_mid = start.to(mid)
            via_h = mid.to(h)

        assert list(states_without_path_to_final_states(DefaultedRootHistory.states)) == []

    def test_states_without_path_to_final_states_scales_linearly_on_large_chain(self):
        n = 1000
        states_def: dict[str, dict] = {
            f"s{i}": {"on": {"next": [{"target": f"s{i + 1}"}]}} for i in range(n)
        }
        states_def["s0"]["initial"] = True
        states_def[f"s{n}"] = {"final": True}

        t0 = time.perf_counter()
        cls = create_machine_class_from_definition("LargeLinearChain", states=states_def)
        elapsed = time.perf_counter() - t0

        assert len(cls.states) == n + 1
        assert list(states_without_path_to_final_states(cls.states)) == []
        assert elapsed < 5.0

    def test_states_without_path_to_final_states_distinguishes_equal_id_name_states(self):
        with pytest.raises(InvalidDefinition, match="no path to a final state"):

            class BrokenChart(StateChart):
                class good(State.Compound, initial=True):
                    idle = State(value="good_idle", initial=True)
                    done = State(value="good_done", final=True)
                    finish = idle.to(done)

                class trap(State.Compound):
                    idle = State(value="trap_idle", initial=True)
                    stay = idle.to.itself()

                top_done = State(final=True)
                enter_trap = good.to(trap)
                exit_good = good.to(top_done)

        class ValidChart(StateChart):
            validate_disconnected_states = False

            class box1(State.Compound, initial=True):
                idle = State(value="b1_idle", initial=True)
                stay = idle.to.itself()

            class box2(State.Compound):
                idle = State(value="b2_idle", initial=True)

            top_done = State(final=True)
            move = box1.to(box2)
            finish = box2.idle.to(top_done)

        assert list(states_without_path_to_final_states(s for s in ValidChart.states)) == []
        assert list(states_without_path_to_final_states([])) == []
