from collections import deque
from collections.abc import Iterable
from collections.abc import Sized
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state import State


def _enqueue_adjacent(current: "State", visit: "deque[State] | list[State]") -> None:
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
    if current.history:
        visit.extend(current.history)
    parent = current._parent
    if parent is not None and not parent._is_root:
        visit.append(parent)


def _reachable_state_ids(state: "State") -> "set[int]":
    stack: list[State] = [state]
    already_visited: set[int] = set()
    add_visited = already_visited.add
    pop = stack.pop
    while stack:
        current = pop()
        cid = id(current)
        if cid in already_visited:
            continue
        add_visited(cid)
        _enqueue_adjacent(current, stack)
    return already_visited


def visit_connected_states(state: "State"):
    visit = deque["State"]((state,))
    already_visited: set[int] = set()
    add_visited = already_visited.add
    while visit:
        current = visit.popleft()
        cid = id(current)
        if cid in already_visited:
            continue
        add_visited(cid)
        yield current
        _enqueue_adjacent(current, visit)


def disconnected_states(
    starting_state: "State",
    all_states: Iterable["State"],
    *,
    has_history: bool = True,
):
    reachable_ids = _reachable_state_ids(starting_state)
    if not has_history and isinstance(all_states, Sized) and len(reachable_ids) == len(all_states):
        return set()
    return {s for s in all_states if id(s) not in reachable_ids}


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
    all_node_ids: set[int] = set()
    discover: deque[State] = deque(iterate_states(top_states))
    reverse: dict[int, list[int]] = {}
    finals: deque[int] = deque()
    adj: deque[State] = deque()

    while discover:
        node = discover.popleft()
        nid = id(node)
        if nid in all_node_ids:
            continue
        all_node_ids.add(nid)
        if node.final:
            finals.append(nid)
        adj.clear()
        _enqueue_adjacent(node, adj)
        for nxt in adj:
            nxt_id = id(nxt)
            reverse.setdefault(nxt_id, []).append(nid)
            if nxt_id not in all_node_ids:
                discover.append(nxt)

    can_reach_final: set[int] = set(finals)
    while finals:
        current_id = finals.popleft()
        for prev_id in reverse.get(current_id, ()):
            if prev_id not in can_reach_final:
                can_reach_final.add(prev_id)
                finals.append(prev_id)

    return (state for state in top_states if not state.final and id(state) not in can_reach_final)
