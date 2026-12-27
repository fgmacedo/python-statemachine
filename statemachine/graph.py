from collections import deque
from collections.abc import Iterable
from collections.abc import MutableSet
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state import State


def _adjacent_states(state: "State"):
    for t in state.transitions:
        yield from t.targets
    # An un-defaulted history state falls back to its parent's initial child(ren).
    if state.is_history and not state.transitions and state._parent is not None:
        yield from (child for child in state._parent.states if child.initial)
    # Entering a compound/parallel state implicitly enters its initial children.
    yield from (child for child in state.states if child.initial)
    yield from state.history
    # Being in a child state implies being in all ancestor states (excluding internal root).
    if state.parent:
        yield state.parent


def visit_connected_states(state: "State"):
    visit = deque["State"]()
    already_visited = set()
    visit.append(state)
    while visit:
        state = visit.popleft()
        if state in already_visited:
            continue
        already_visited.add(state)
        yield state
        visit.extend(_adjacent_states(state))


def disconnected_states(starting_state: "State", all_states: MutableSet["State"]):
    visitable_states = set(visit_connected_states(starting_state))
    return all_states - visitable_states


def iterate_states_and_transitions(states: Iterable["State"]):
    for state in states:
        yield state
        yield from state.transitions
        if state.states:
            yield from iterate_states_and_transitions(state.states)
        if state.history:
            yield from iterate_states_and_transitions(state.history)


def iterate_states(states: Iterable["State"]):
    for state in states:
        yield state
        if state.states:
            yield from iterate_states(state.states)
        if state.history:
            yield from iterate_states(state.history)


def states_without_path_to_final_states(states: Iterable["State"]):
    return (
        state
        for state in states
        if not state.final and not any(s.final for s in visit_connected_states(state))
    )
