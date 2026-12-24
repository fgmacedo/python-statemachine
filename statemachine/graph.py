from collections import deque
from collections.abc import Iterable
from collections.abc import MutableSet
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state import State


def _connected_states(state: "State") -> "list[State]":
    connected = [t.target for t in state.transitions if t.target]
    # Traverse the state hierarchy: entering a compound/parallel state
    # implicitly enters its initial children (all children for parallel).
    connected.extend(child for child in state.states if child.initial)
    connected.extend(state.history)
    # Being in a child state implies being in all ancestor states.
    if state.parent:
        connected.append(state.parent)
    return connected


def visit_connected_states(state: "State"):
    visit = deque["State"]([state])
    already_visited = set()
    while visit:
        state = visit.popleft()
        if state in already_visited:
            continue
        already_visited.add(state)
        yield state
        visit.extend(_connected_states(state))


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
    states = list(states)
    # By identity, because a history state equals a state with the same id in another body.
    visited: dict[int, State] = {}
    sources: dict[int, list[State]] = {}
    visit = deque(states)
    while visit:
        state = visit.popleft()
        if id(state) in visited:
            continue
        visited[id(state)] = state
        for connected in _connected_states(state):
            sources.setdefault(id(connected), []).append(state)
            visit.append(connected)

    # Walk the graph backwards, from the final states, only once.
    visit.extend(state for state in visited.values() if state.final)
    with_path = set(map(id, visit))
    while visit:
        for source in sources.get(id(visit.popleft()), ()):
            if id(source) not in with_path:
                with_path.add(id(source))
                visit.append(source)
    return (state for state in states if id(state) not in with_path)
