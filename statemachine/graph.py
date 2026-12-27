from collections import deque
from collections.abc import Iterable
from collections.abc import MutableSet
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state import State


def _enqueue_adjacent(current: "State", visit: "deque[State]") -> None:
    transitions = current.transitions.transitions
    if transitions:
        for t in transitions:
            visit.extend(t._targets)
    elif current.is_history and current._parent is not None:
        for child in current._parent.states:
            if child._initial:
                visit.append(child)
    for child in current.states:
        if child._initial:
            visit.append(child)
    visit.extend(current.history)
    parent = current._parent
    if parent is not None and not parent._is_root:
        visit.append(parent)


def _reachable_states(state: "State") -> "set[State]":
    visit = deque["State"]((state,))
    already_visited: set[State] = set()
    add_visited = already_visited.add
    while visit:
        current = visit.popleft()
        if current in already_visited:
            continue
        add_visited(current)
        _enqueue_adjacent(current, visit)
    return already_visited


def visit_connected_states(state: "State"):
    visit = deque["State"]((state,))
    already_visited: set[State] = set()
    add_visited = already_visited.add
    while visit:
        current = visit.popleft()
        if current in already_visited:
            continue
        add_visited(current)
        yield current
        _enqueue_adjacent(current, visit)


def disconnected_states(starting_state: "State", all_states: MutableSet["State"]):
    return all_states - _reachable_states(starting_state)


def iterate_states_and_transitions(states: Iterable["State"]):
    for state in states:
        yield state
        yield from state.transitions
        if state.states:
            yield from iterate_states_and_transitions(state.states)
        if state.history:
            yield from iterate_states_and_transitions(state.history)


def iterate_root_states_and_transitions(root: "State"):
    """Yield every state, history state, and transition below ``root``."""
    yield from iterate_states_and_transitions(root.states)
    if root.history:
        yield from iterate_states_and_transitions(root.history)


def iterate_states(states: Iterable["State"]):
    for state in states:
        yield state
        if state.states:
            yield from iterate_states(state.states)
        if state.history:
            yield from iterate_states(state.history)


def states_without_path_to_final_states(states: Iterable["State"]):
    top_states = list(states)
    all_nodes: set[State] = set()
    discover: deque[State] = deque(iterate_states(top_states))
    reverse: dict[State, list[State]] = {}
    finals: deque[State] = deque()
    adj: deque[State] = deque()

    while discover:
        node = discover.popleft()
        if node in all_nodes:
            continue
        all_nodes.add(node)
        if node.final:
            finals.append(node)
        adj.clear()
        _enqueue_adjacent(node, adj)
        for nxt in adj:
            reverse.setdefault(nxt, []).append(node)
            if nxt not in all_nodes:
                discover.append(nxt)

    can_reach_final: set[State] = set(finals)
    while finals:
        current = finals.popleft()
        for prev in reverse.get(current, ()):
            if prev not in can_reach_final:
                can_reach_final.add(prev)
                finals.append(prev)

    return (state for state in top_states if not state.final and state not in can_reach_final)
