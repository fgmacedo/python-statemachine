from statemachine.graph import states_without_path_to_final_states

from statemachine import State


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

        assert states_without_path_to_final_states(states) == []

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

        assert states_without_path_to_final_states([child, parent, end]) == []

    def test_states_may_be_an_iterator(self):
        a, end = flat_states("a", "end", final="end")

        assert ids(states_without_path_to_final_states(iter([a, end]))) == ["a"]
