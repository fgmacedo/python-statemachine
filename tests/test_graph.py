import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.graph import states_without_path_to_final_states

from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


def ids(states):
    return [state.id for state in states]


def flat_states(*names, final):
    return [State(final=name == final)._set_id(name) for name in names]


class TestStatesWithoutPathToFinalStates:
    def test_cycle_that_leaves_to_a_final_state(self):
        a, b, c = states = flat_states("a", "b", "c", final="c")
        a.to(b)
        b.to(a)
        b.to(c)

        assert ids(states_without_path_to_final_states(states)) == []

    def test_cycle_without_exit_and_a_state_that_only_leads_to_it(self):
        a, b, c, d, end = states = flat_states("a", "b", "c", "d", "end", final="end")
        a.to(b, end)
        b.to(c)
        c.to(d)
        d.to(c)

        assert ids(states_without_path_to_final_states(states)) == ["b", "c", "d"]

    def test_transition_of_the_parent_is_a_path_for_the_children(self):
        child = State(initial=True)._set_id("child")
        parent = State(states=[child])._set_id("parent")
        end = State(final=True)._set_id("end")
        parent.to(end)

        assert ids(states_without_path_to_final_states([child, parent, end])) == []

    def test_states_may_be_an_iterator(self):
        a, end = flat_states("a", "end", final="end")

        assert ids(states_without_path_to_final_states(iter([a, end]))) == ["a"]

    async def test_history_with_the_id_of_a_state_on_the_path(self, sm_runner):
        class Order(StateChart):
            a = State(initial=True)
            w = State()

            class z(State.Compound):
                class m(State.Compound):
                    x = State(initial=True)
                    stay = x.to(x)

            class c(State.Compound):
                c1 = State(initial=True)
                c9 = State()
                x = HistoryState()
                default = x.to(c9)
                stay = c1.to(c1)

            end = State(final=True)
            s1 = a.to(z)
            s2 = z.to(c.x)
            s3 = c.c9.to(w)
            s4 = w.to(z.m.x)
            s5 = w.to(end)

        sm = await sm_runner.start(Order)
        for event in ("s1", "s2", "s3", "s5"):
            await sm_runner.send(sm, event)
        assert sm.configuration_values == {"end"}

    def test_history_with_the_id_of_the_final_state(self):
        with pytest.raises(InvalidDefinition, match=r"no path to a final state: \['c'\]"):

            class Order(StateChart):
                a = State(initial=True)

                class c(State.Compound):
                    c1 = State(initial=True)
                    x = HistoryState()
                    stay = c1.to(c1)
                    default = x.to(c1)

                x = State(final=True)
                go = a.to(c)
                leave = a.to(x)
