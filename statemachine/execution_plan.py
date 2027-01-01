"""SCXML/UML transition topology and static execution-plan builders.

Provides the single source of truth for Least Common Compound Ancestor (LCCA), transition
domain resolution, entry-set expansion, initial entry states, and static non-history
transition plans shared by :class:`~statemachine.compiler.CompiledStateChart` and
:class:`~statemachine.engines.base.BaseEngine`.
"""

from collections.abc import Callable
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from typing import cast

from .orderedset import OrderedSet
from .state import State
from .transition import Transition


@dataclass(frozen=True, unsafe_hash=True, eq=True)
class StateTransition:
    """Pairs a state to enter or exit with the transition driving that step.

    Equality and hashing depend only on ``state`` so ordered sets deduplicate per state.
    """

    transition: Transition = field(compare=False)
    state: State


@dataclass(frozen=True, slots=True)
class StaticTransitionPlan:
    """Precomputed entry, exit, domain, and history metadata for a non-history transition.

    ``ordered_exit`` is ``None`` when exiting states depend on the active runtime
    configuration (such as parallel ancestors or ``allow_empty_regions``).
    """

    domain: "State | None"
    ordered_entry: tuple[StateTransition, ...]
    entry_states: tuple[State, ...]
    initial_transitions: dict[State, Transition]
    ordered_exit: "tuple[StateTransition, ...] | None"
    exit_states_ordered: OrderedSet[State]
    exit_values: frozenset[Any]
    other_domain_values: frozenset[Any]
    exited_with_history: tuple[State, ...]
    records_root_history: bool
    is_root_domain: bool
    unchanged_config: bool
    has_final: bool


def can_be_active_together(first: State, second: State) -> bool:
    """Whether two targets can coexist, regardless of the recorded history."""
    for history, other in ((first, second), (second, first)):
        parent = history._parent
        if (
            history.is_history
            and parent is not None
            and (other is parent or other.is_descendant(parent))
        ):
            return False

    # Keep supporting explicit entry of an ancestor alongside its descendant.
    if first is second or first.is_descendant(second) or second.is_descendant(first):
        return True
    common = next((a for a in first.ancestors() if second.is_descendant(a)), None)
    return common is not None and common.parallel


def find_lcca(states: list[State]) -> "State | None":
    """Return the Least Common Compound Ancestor containing all ``states``, or ``None``."""
    head, *tail = states
    for ancestor in head.ancestors():
        if ancestor.is_compound and all(state.is_descendant(ancestor) for state in tail):
            return ancestor
    return None


def enclosing_target_domain(transition: Transition) -> "State | None":
    """Return the UML/PSSM domain when a descendant transition targets its enclosing composite."""
    if len(transition.targets) != 1:
        return None
    target = transition.targets[0]
    prev: State = transition.source
    curr = prev._parent
    while curr is not None:
        if curr == target:
            if target.is_compound:
                return target
            return prev if prev.is_compound else None
        prev = curr
        curr = curr._parent
    return None


def chain_named_transitions(state: State) -> tuple[Transition, ...]:
    """Return named transitions from ``state`` up through its non-root ancestors."""
    result: list[Transition] = []
    cur: "State | None" = state
    while cur is not None and not cur._is_root:
        for t in cur.transitions:
            if not t.initial and not t.is_eventless:
                result.append(t)
        cur = cur._parent
    return tuple(result)


def chain_eventless_transitions(state: State) -> tuple[Transition, ...]:
    """Return automatic (eventless) transitions from ``state`` through its non-root ancestors."""
    result: list[Transition] = []
    cur: "State | None" = state
    while cur is not None and not cur._is_root:
        for t in cur.transitions:
            if not t.initial and t.is_eventless:
                result.append(t)
        cur = cur._parent
    return tuple(result)


def resolve_transition_domain(
    root: State,
    transition: Transition,
    complete_on_enclosing_target: bool = False,
    get_effective_targets: "Callable[[Transition], Iterable[State]] | None" = None,
) -> "State | None":
    """Return the lowest compound state bounding all states exited or entered by ``transition``."""
    targets = transition.targets
    if not targets:
        return None
    if complete_on_enclosing_target:
        enclosing = enclosing_target_domain(transition)
        if enclosing is not None:
            return enclosing
    states = targets if get_effective_targets is None else tuple(get_effective_targets(transition))
    if not states:  # pragma: no cover - defensive when history recorded empty set
        return root
    source = transition.source
    if (
        transition.internal
        and source.is_compound
        and all(target.is_descendant(source) for target in targets)
        and all(state == source or state.is_descendant(source) for state in states)
    ):
        return source
    if transition.is_atomic_internal_self:
        return source
    return find_lcca([source, *states]) or root


def add_parallel_regions_to_enter(
    info: StateTransition,
    states_to_enter: OrderedSet[StateTransition],
    states_for_default_entry: OrderedSet[StateTransition],
    on_history: "Callable[[StateTransition], None] | None" = None,
) -> bool:
    """Enter every sibling region of parallel state ``info.state`` not already covered."""
    for child in info.state.states:
        if not any(s.state.is_descendant(child) for s in states_to_enter):
            child_info = StateTransition(transition=info.transition, state=child)
            if not add_descendants_to_enter(
                child_info, states_to_enter, states_for_default_entry, on_history
            ):
                return False
    return True


def add_compound_initial_to_enter(
    info: StateTransition,
    states_to_enter: OrderedSet[StateTransition],
    states_for_default_entry: OrderedSet[StateTransition],
    on_history: "Callable[[StateTransition], None] | None" = None,
) -> bool:
    """Expand a compound state's ``initial`` transition targets into ``states_to_enter``."""
    state = info.state
    init_t = next((t for t in state.transitions if t.initial), None)
    if init_t is None:
        return True
    states_for_default_entry.add(StateTransition(transition=init_t, state=state))
    for initial_target in init_t.targets:
        info_init = StateTransition(transition=init_t, state=initial_target)
        if not add_descendants_to_enter(
            info_init, states_to_enter, states_for_default_entry, on_history
        ):
            return False
    for initial_target in init_t.targets:
        info_init = StateTransition(transition=init_t, state=initial_target)
        if not add_ancestors_to_enter(
            info_init, state, states_to_enter, states_for_default_entry, on_history
        ):
            return False
    return True


def add_descendants_to_enter(
    info: StateTransition,
    states_to_enter: OrderedSet[StateTransition],
    states_for_default_entry: OrderedSet[StateTransition],
    on_history: "Callable[[StateTransition], None] | None" = None,
) -> bool:
    """Add ``info.state`` and its default descendants; return ``False`` on unhandled history."""
    state = info.state
    if state.is_history:
        if on_history is None:
            return False
        on_history(info)
        return True
    states_to_enter.add(info)
    if state.parallel:
        return add_parallel_regions_to_enter(
            info, states_to_enter, states_for_default_entry, on_history
        )
    if state.is_compound:
        return add_compound_initial_to_enter(
            info, states_to_enter, states_for_default_entry, on_history
        )
    return True


def add_ancestors_to_enter(
    info: StateTransition,
    ancestor: "State | None",
    states_to_enter: OrderedSet[StateTransition],
    states_for_default_entry: OrderedSet[StateTransition],
    on_history: "Callable[[StateTransition], None] | None" = None,
) -> bool:
    """Add ancestors between ``info.state`` and ``ancestor`` (expanding parallel regions)."""
    for anc in info.state.ancestors(parent=ancestor):
        anc_info = StateTransition(transition=info.transition, state=anc)
        states_to_enter.add(anc_info)
        if anc.parallel and not add_parallel_regions_to_enter(
            anc_info, states_to_enter, states_for_default_entry, on_history
        ):
            return False
    return True


def populate_entry_set(
    transition: Transition,
    domain: "State | None",
    effective_targets: Iterable[State],
    complete_on_enclosing_target: bool,
    states_to_enter: OrderedSet[StateTransition],
    states_for_default_entry: OrderedSet[StateTransition],
    on_history: "Callable[[StateTransition], None] | None" = None,
) -> bool:
    """Populate ``states_to_enter`` for ``transition``; return ``False`` on unhandled history."""
    if (
        domain is not None
        and not domain._is_root
        and (
            domain in transition.targets
            or (
                complete_on_enclosing_target
                and len(transition.targets) == 1
                and domain._parent == transition.targets[0]
            )
        )
    ):
        return True

    for target_state in transition.targets:
        info = StateTransition(transition=transition, state=target_state)
        if not add_descendants_to_enter(
            info, states_to_enter, states_for_default_entry, on_history
        ):
            return False

    for effective_target in effective_targets:
        if effective_target == domain:
            continue
        info = StateTransition(transition=transition, state=effective_target)
        if not add_ancestors_to_enter(
            info, domain, states_to_enter, states_for_default_entry, on_history
        ):
            return False
    return True


def compute_default_initial_entry_states(
    initial_state: "State | None",
) -> "tuple[State, ...] | None":
    """Return document-ordered default initial states when free of history and final states."""
    if initial_state is None:
        return None
    states_to_enter: OrderedSet[StateTransition] = OrderedSet()
    states_for_default_entry: OrderedSet[StateTransition] = OrderedSet()
    root_info = StateTransition(transition=cast(Transition, None), state=initial_state)
    if not add_descendants_to_enter(root_info, states_to_enter, states_for_default_entry):
        return None
    ordered = sorted(states_to_enter, key=lambda x: x.state.document_order)
    entry_states = tuple(OrderedSet(info.state for info in ordered))
    if any(s.final for s in entry_states):
        return None
    return entry_states


def _descendant_values_excluding(domain: State, excluded: frozenset[Any]) -> frozenset[Any]:
    values: set[Any] = set()
    todo = list(domain.states)
    while todo:
        child = todo.pop()
        if child.value not in excluded:
            values.add(child.value)
        if child.states:
            todo.extend(child.states)
    return frozenset(values)


def _build_static_exit_plan(
    root: State,
    domain: "State | None",
    transition: Transition,
    may_have_empty_regions: bool,
    ordered_entry: tuple[StateTransition, ...],
) -> tuple[
    "tuple[StateTransition, ...] | None",
    OrderedSet[State],
    frozenset[Any],
    frozenset[Any],
    tuple[State, ...],
    bool,
    bool,
]:
    ordered_exit: "tuple[StateTransition, ...] | None" = None
    exit_states_ordered: OrderedSet[State] = OrderedSet()
    exit_values: frozenset[Any] = frozenset()
    other_domain_values: frozenset[Any] = frozenset()
    exited_with_history: tuple[State, ...] = ()
    records_root_history = False
    unchanged_config = False

    if domain is None or transition.is_atomic_internal_self:
        ordered_exit = ()
        unchanged_config = not ordered_entry
    elif not may_have_empty_regions and transition.source.is_atomic and not domain.parallel:
        chain: list[State] = []
        cur: "State | None" = transition.source
        while cur is not None and cur is not domain and not cur.parallel:
            chain.append(cur)
            cur = cur._parent
        if cur is domain:
            chain.sort(key=lambda s: s.document_order, reverse=True)
            ordered_exit = tuple(StateTransition(transition=transition, state=s) for s in chain)
            exit_states_ordered = OrderedSet(chain)
            exit_values = frozenset(s.value for s in chain)
            if domain is not root:
                other_domain_values = _descendant_values_excluding(domain, exit_values)
            exited_with_history = tuple(s for s in chain if s.history)
            records_root_history = bool(root.history) and any(s._parent is root for s in chain)

    return (
        ordered_exit,
        exit_states_ordered,
        exit_values,
        other_domain_values,
        exited_with_history,
        records_root_history,
        unchanged_config,
    )


def build_static_transition_plan(
    root: State,
    transition: Transition,
    *,
    allow_empty_regions: bool = False,
    complete_on_enclosing_target: bool = False,
) -> "StaticTransitionPlan | None":
    """Compile a static transition plan, or return ``None`` if entry reaches a history state."""
    if any(t.is_history for t in transition.targets):
        return None

    domain = resolve_transition_domain(root, transition, complete_on_enclosing_target)
    states_to_enter: OrderedSet[StateTransition] = OrderedSet()
    states_for_default_entry: OrderedSet[StateTransition] = OrderedSet()
    if not populate_entry_set(
        transition,
        domain,
        transition.targets,
        complete_on_enclosing_target,
        states_to_enter,
        states_for_default_entry,
    ):
        return None

    ordered_entry = tuple(sorted(states_to_enter, key=lambda x: x.state.document_order))
    entry_states = tuple(OrderedSet(info.state for info in ordered_entry))
    initial_transitions = {i.state: i.transition for i in states_for_default_entry}
    may_have_empty_regions = allow_empty_regions or complete_on_enclosing_target
    (
        ordered_exit,
        exit_states_ordered,
        exit_values,
        other_domain_values,
        exited_with_history,
        records_root_history,
        unchanged_config,
    ) = _build_static_exit_plan(root, domain, transition, may_have_empty_regions, ordered_entry)

    return StaticTransitionPlan(
        domain=domain,
        ordered_entry=ordered_entry,
        entry_states=entry_states,
        initial_transitions=initial_transitions,
        ordered_exit=ordered_exit,
        exit_states_ordered=exit_states_ordered,
        exit_values=exit_values,
        other_domain_values=other_domain_values,
        exited_with_history=exited_with_history,
        records_root_history=records_root_history,
        is_root_domain=domain is root,
        unchanged_config=unchanged_config,
        has_final=any(s.final for s in entry_states),
    )
