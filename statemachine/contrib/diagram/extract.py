from collections import Counter
from collections.abc import Iterable
from typing import TYPE_CHECKING

from ...graph import iterate_states
from .model import ActionType
from .model import DiagramAction
from .model import DiagramGraph
from .model import DiagramState
from .model import DiagramTransition
from .model import StateType

if TYPE_CHECKING:
    from typing import TypeAlias

    from statemachine.state import State
    from statemachine.statemachine import StateChart
    from statemachine.transition import Transition

    # A StateChart class or instance — both expose the same structural metadata.
    MachineRef: TypeAlias = StateChart | type[StateChart]


def _node_ids(states: "Iterable[State]") -> "dict[State, str]":
    """Map each state to a node id: its own id, or its path when other states share that id."""
    all_states = list(iterate_states(states))
    counts = Counter(state.id for state in all_states)
    taken = set(counts)
    result: "dict[State, str]" = {}
    for state in all_states:
        node_id = state.id
        if counts[node_id] > 1:
            ancestors = [ancestor.id for ancestor in state.ancestors()]
            node_id = "_".join([*reversed(ancestors), node_id])
            while node_id in taken:
                node_id += "_"
            taken.add(node_id)
        result[state] = node_id
    return result


def _determine_state_type(state: "State") -> StateType:
    from statemachine.state import HistoryState
    from statemachine.state import HistoryType

    if isinstance(state, HistoryState):
        if state.type == HistoryType.DEEP:
            return StateType.HISTORY_DEEP
        return StateType.HISTORY_SHALLOW
    if getattr(state, "parallel", False):
        return StateType.PARALLEL
    if state.final:
        return StateType.FINAL
    return StateType.REGULAR


def _actions_getter(machine: "MachineRef"):
    from statemachine.callback_names import is_convention_callable
    from statemachine.statemachine import StateChart

    if isinstance(machine, StateChart):

        def getter(grouper):  # pyright: ignore[reportRedeclaration]
            return machine._callbacks.str(grouper.key)
    else:
        scoped_specs = getattr(machine, "_scoped_specs", {})
        protected: frozenset[str] = getattr(machine, "_protected_attrs", frozenset())

        def _has_convention(name: str, scoped_methods: "dict | None") -> bool:
            if scoped_methods is not None and name in scoped_methods:
                return True
            if name in protected:
                return False
            return is_convention_callable(getattr(machine, name, None))

        def getter(grouper):
            entry = scoped_specs.get(grouper.list._uid)
            scoped_methods = entry[1] if entry is not None else None
            return ", ".join(
                str(c)
                for c in grouper
                if not c.is_convention or _has_convention(c.func, scoped_methods)
            )

    return getter


def _extract_state_actions(state: "State", getter) -> list[DiagramAction]:
    actions: list[DiagramAction] = []

    entry = str(getter(state.enter))
    exit_ = str(getter(state.exit))

    if entry:
        actions.append(DiagramAction(type=ActionType.ENTRY, body=entry))
    if exit_:
        actions.append(DiagramAction(type=ActionType.EXIT, body=exit_))

    for transition in state.transitions:
        if transition.is_atomic_internal_self:
            on_text = str(getter(transition.on))
            if on_text:
                actions.append(
                    DiagramAction(type=ActionType.INTERNAL, body=f"{transition.event} / {on_text}")
                )

    return actions


def _extract_state(
    state: "State",
    machine: "MachineRef",
    getter,
    active_values: set,
    node_ids: "dict[State, str]",
) -> DiagramState:
    state_type = _determine_state_type(state)
    is_active = state.value in active_values
    is_parallel_area = bool(state.parent and getattr(state.parent, "parallel", False))

    children: list[DiagramState] = []
    for substate in state.states:
        children.append(_extract_state(substate, machine, getter, active_values, node_ids))
    for history_state in getattr(state, "history", []):
        children.append(_extract_state(history_state, machine, getter, active_values, node_ids))

    actions = _extract_state_actions(state, getter)

    return DiagramState(
        id=node_ids[state],
        name=str(state.name),
        type=state_type,
        actions=actions,
        children=children,
        is_active=is_active,
        is_parallel_area=is_parallel_area,
        is_initial=getattr(state, "initial", False),
    )


def _format_event_names(transition: "Transition") -> str:
    """Build a display string for the events that trigger a transition.

    ``_expand_event_id`` registers both the Python attribute name
    (``done_invoke_X``) and the SCXML dot form (``done.invoke.X``) under the
    same transition.  For diagram display we only want unique *semantic* events,
    keeping the Python attribute name when an alias pair exists.
    """
    events = list(transition.events)
    if not events:
        return ""

    all_ids = {str(e) for e in events}

    seen_ids: set[str] = set()
    display: list[str] = []
    for event in events:
        eid = str(event)
        # Skip dot-form aliases (e.g. "done.invoke.X") when the underscore
        # form ("done_invoke_X") is also registered on this transition.
        if "." in eid and eid.replace(".", "_") in all_ids:
            continue
        if eid not in seen_ids:  # pragma: no branch
            seen_ids.add(eid)
            display.append(str(event.name) if event.name else eid)

    return " ".join(display)


def _extract_transitions_from_state(
    state: "State", getter, node_ids: "dict[State, str]"
) -> list[DiagramTransition]:
    """Extract transitions from a single state (non-recursive)."""
    result: list[DiagramTransition] = []
    for transition in state.transitions:
        targets = transition.targets if transition.targets else []
        target_ids = [node_ids[t] for t in targets]

        cond_strs = [str(c) for c in transition.cond]
        actions: list[str] = []
        if transition.initial:
            on_text = str(getter(transition.on))
            if on_text:
                actions = [on_text]

        result.append(
            DiagramTransition(
                source=node_ids[transition.source],
                targets=target_ids,
                event=_format_event_names(transition),
                guards=cond_strs,
                actions=actions,
                is_internal=transition.is_atomic_internal_self,
                is_initial=transition.initial,
            )
        )
    return result


def _extract_all_transitions(
    states, getter, node_ids: "dict[State, str]"
) -> list[DiagramTransition]:
    """Recursively extract transitions from all states."""
    result: list[DiagramTransition] = []
    for state in states:
        result.extend(_extract_transitions_from_state(state, getter, node_ids))
        if state.states:
            result.extend(_extract_all_transitions(state.states, getter, node_ids))
        for history_state in getattr(state, "history", []):
            result.extend(_extract_transitions_from_state(history_state, getter, node_ids))
            if history_state.states:  # pragma: no cover
                result.extend(_extract_all_transitions(history_state.states, getter, node_ids))
    return result


def _collect_compound_ids(states: list[DiagramState]) -> set[str]:
    """Collect IDs of states that have children (compound/parallel)."""
    result: set[str] = set()
    for state in states:
        if state.children:
            result.add(state.id)
        result.update(_collect_compound_ids(state.children))
    return result


def _collect_bidirectional_compound_ids(
    transitions: list[DiagramTransition],
    compound_ids: set[str],
) -> set[str]:
    """Find compound states that have both outgoing and incoming explicit edges."""
    outgoing: set[str] = set()
    incoming: set[str] = set()
    for t in transitions:
        if t.is_internal:
            continue
        if t.is_initial:
            continue
        if t.source in compound_ids:
            outgoing.add(t.source)
        for target_id in t.targets:
            if target_id in compound_ids:
                incoming.add(target_id)
    return outgoing & incoming


def _resolve_initial_states(
    states: list[DiagramState],
    initial_transitions: "dict[str, DiagramTransition] | None" = None,
    owner_id: "str | None" = None,
    allow_empty_regions: bool = False,
) -> None:
    """Ensure initial markers match explicit initial transitions or document order.

    Skips parallel areas and history states. When ``owner_id`` has an explicit
    initial transition, only a direct non-history child target is marked
    ``is_initial=True`` (deep, history, or multi-target initials are rendered
    directly from the initial transition). Otherwise falls back to document order
    unless ``allow_empty_regions`` is enabled on a nested compound state.
    """
    for s in states:
        if s.is_parallel_area:
            s.is_initial = False

    candidates = [
        s
        for s in states
        if s.type not in (StateType.HISTORY_SHALLOW, StateType.HISTORY_DEEP)
        and not s.is_parallel_area
    ]

    explicit = initial_transitions.get(owner_id) if (initial_transitions and owner_id) else None
    if explicit is not None:
        target_id = explicit.targets[0] if len(explicit.targets) == 1 else None
        for s in candidates:
            s.is_initial = s.id == target_id
    elif owner_id is None or not allow_empty_regions:
        has_explicit_initial = any(s.is_initial for s in candidates)
        if not has_explicit_initial and candidates:
            candidates[0].is_initial = True

    for state in states:
        if state.children:
            _resolve_initial_states(
                state.children,
                initial_transitions,
                owner_id=state.id,
                allow_empty_regions=allow_empty_regions,
            )


def extract(machine_or_class: "MachineRef") -> DiagramGraph:
    """Extract a DiagramGraph IR from a state machine instance or class.

    Accepts either a class or an instance.  The class is **never** instantiated
    — all structural metadata (states, transitions, name) is available on the
    class itself thanks to the metaclass.  Active-state highlighting is only
    produced when an *instance* is passed.

    Args:
        machine_or_class: A StateMachine/StateChart instance or class.

    Returns:
        A DiagramGraph representing the machine's structure.
    """
    from statemachine.statemachine import StateChart

    if isinstance(machine_or_class, StateChart):
        machine: "MachineRef" = machine_or_class
    elif isinstance(machine_or_class, type) and issubclass(machine_or_class, StateChart):
        machine = machine_or_class
    else:
        raise TypeError(f"Expected a StateChart instance or class, got {type(machine_or_class)}")

    getter = _actions_getter(machine)

    active_values: set = set()
    if isinstance(machine, StateChart) and hasattr(machine, "configuration_values"):
        active_values = set(machine.configuration_values)

    root = getattr(machine, "_root_state", None)
    root_history = root.history if root is not None else []
    node_ids = _node_ids([*machine.states, *root_history])

    states: list[DiagramState] = []
    for state in machine.states:
        states.append(_extract_state(state, machine, getter, active_values, node_ids))

    transitions = _extract_all_transitions(machine.states, getter, node_ids)

    for hist in root_history:
        states.append(_extract_state(hist, machine, getter, active_values, node_ids))
        transitions.extend(_extract_transitions_from_state(hist, getter, node_ids))

    compound_ids = _collect_compound_ids(states)
    bidir_ids = _collect_bidirectional_compound_ids(transitions, compound_ids)
    initial_transitions = {t.source: t for t in transitions if t.is_initial}
    allow_empty_regions = bool(getattr(machine, "allow_empty_regions", False))
    _resolve_initial_states(states, initial_transitions, allow_empty_regions=allow_empty_regions)

    return DiagramGraph(
        name=str(machine.name),
        states=states,
        transitions=transitions,
        compound_state_ids=compound_ids,
        bidirectional_compound_ids=bidir_ids,
    )
