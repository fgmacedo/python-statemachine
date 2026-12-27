"""Immutable blueprints and class-body capture for statechart definitions.

Every frontend — the Python class DSL (``StateChart``, ``State.Compound``, ``State.Parallel``),
``create_machine_class_from_definition``, and ``statemachine.io`` (SCXML, JSON, YAML) —
lowers its input into a :class:`StateChartBlueprint` made of pure, immutable data.

During Python class-body execution, :class:`BodyScope` (attached to the PEP 3115
``__prepare__`` namespace) captures transitions (including bare statements and
``from_.any()``) and decorators attached to sealed states or compiled events without
mutating any compiled state or base class. Active scope lookup walks the live call stack
to find the innermost :class:`_BodyNamespace`, guaranteeing immediate, deterministic
cleanup on exceptions regardless of traceback retention or GC timing.
"""

import sys
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from itertools import count
from types import FrameType
from typing import TYPE_CHECKING
from typing import Any

from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpec
from .callbacks import is_unbounded_reference
from .event import Event
from .event import _expand_event_id
from .event import raise_delayed_internal
from .exceptions import InvalidDefinition
from .i18n import _
from .transition import Transition
from .transition_list import TransitionList
from .utils import ensure_iterable

if TYPE_CHECKING:
    from .state import HistoryType
    from .state import State

_scope_id_gen = count(1)


def next_scope_id() -> int:
    """Return a fresh unique identifier for a lexical declaration scope."""
    return next(_scope_id_gen)


# ---------------------------------------------------------------------------
# Class-body capture via PEP 3115 (__prepare__) + live call-stack lookup
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CallbackAttachment:
    """A decorator callback recorded against a sealed state inside a class body."""

    target: "State"
    group: CallbackGroup
    func: Any
    priority: CallbackPriority = CallbackPriority.DECORATOR
    expected_value: "bool | None" = None


@dataclass(frozen=True, slots=True)
class EventCallbackAttachment:
    """A decorator callback recorded against a compiled event inside a subclass body."""

    event_id: str
    group: CallbackGroup
    func: Any
    priority: CallbackPriority = CallbackPriority.DECORATOR
    expected_value: "bool | None" = None


class BodyScope:
    """Captures transitions and decorator callbacks evaluated inside a class body."""

    def __init__(self) -> None:
        self.transitions: list[Transition] = []
        self.callback_attachments: list[CallbackAttachment] = []
        self.event_callback_attachments: list[EventCallbackAttachment] = []

    def record_transition(self, transition: Transition) -> None:
        self.transitions.append(transition)

    def record_callback(self, attachment: CallbackAttachment) -> None:
        self.callback_attachments.append(attachment)

    def record_event_callback(self, attachment: EventCallbackAttachment) -> None:
        self.event_callback_attachments.append(attachment)


class _BodyNamespace(dict):
    """Class-body mapping paired with a :class:`BodyScope`."""

    __slots__ = ("_body_scope",)

    def __init__(self, scope: BodyScope) -> None:
        super().__init__()
        self._body_scope = scope


def push_body_scope() -> _BodyNamespace:
    """Create and return a class-body namespace owning a fresh :class:`BodyScope`."""
    return _BodyNamespace(BodyScope())


def pop_body_scope(namespace: Mapping[str, Any]) -> "BodyScope | None":
    """Return the :class:`BodyScope` attached to ``namespace``, if any."""
    return getattr(namespace, "_body_scope", None)


def current_body_scope() -> "BodyScope | None":
    """Return the innermost active :class:`BodyScope` on the live call stack, or ``None``."""
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        local_ns = frame.f_locals
        if isinstance(local_ns, _BodyNamespace):
            return local_ns._body_scope
        frame = frame.f_back
    return None


# ---------------------------------------------------------------------------
# Immutable Blueprint IR
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CallbackBinding:
    """A single callback attached to a state or transition."""

    group: CallbackGroup
    func: Any
    priority: CallbackPriority = CallbackPriority.INLINE
    expected_value: "bool | None" = None
    is_event: bool = False
    is_machine_owned: bool = False


@dataclass(frozen=True, slots=True)
class EventSpec:
    """Declarative specification of an event id and its explicit metadata.

    ``None`` on ``name`` / ``delay`` / ``internal`` means "not explicitly specified"
    (e.g., a string reference ``event="go"``), so it never overrides or conflicts with
    an explicit ``Event(...)`` declaration.
    """

    id: str
    name: "str | None" = None
    delay: "float | None" = None
    internal: "bool | None" = None

    def __post_init__(self) -> None:
        if self.delay and self.internal:
            raise_delayed_internal(self.id)

    def merge(self, other: "EventSpec") -> "EventSpec":
        """Merge two declarations for the same event id, rejecting explicit conflicts."""
        if self.name is not None and other.name is not None and self.name != other.name:
            raise InvalidDefinition(
                _("Event '{}' has conflicting names: {!r} and {!r}.").format(
                    self.id, self.name, other.name
                )
            )
        if self.delay is not None and other.delay is not None and self.delay != other.delay:
            raise InvalidDefinition(
                _("Event '{}' has conflicting delays: {!r} and {!r}.").format(
                    self.id, self.delay, other.delay
                )
            )
        if (
            self.internal is not None
            and other.internal is not None
            and self.internal != other.internal
        ):
            raise InvalidDefinition(
                _("Event '{}' has conflicting 'internal' settings: {!r} and {!r}.").format(
                    self.id, self.internal, other.internal
                )
            )
        return EventSpec(
            id=self.id,
            name=self.name if self.name is not None else other.name,
            delay=self.delay if self.delay is not None else other.delay,
            internal=self.internal if self.internal is not None else other.internal,
        )

    def to_event(self) -> Event:
        return Event(
            id=self.id,
            name=self.name,
            delay=self.delay if self.delay is not None else 0,
            internal=self.internal if self.internal is not None else False,
        )


@dataclass(frozen=True, slots=True)
class StatePathRef:
    """Reference to a state by its canonical path from the root (e.g. ``('shire', 'bag_end')``)."""

    path: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StateTokenRef:
    """Reference to an uncompiled Python ``State`` declaration object by identity token."""

    token: int
    state_repr: str = ""


@dataclass(frozen=True, slots=True)
class AnyStateRef:
    """Placeholder source representing ``from_.any()`` in a declaration scope."""


StateRef = StatePathRef | StateTokenRef | AnyStateRef


@dataclass(frozen=True, slots=True)
class TransitionBlueprint:
    """Immutable specification of a single transition."""

    source: StateRef
    targets: tuple[StateRef, ...] = ()
    events: tuple[str, ...] = ()
    unnamed_events: tuple[int, ...] = ()
    inline_event_specs: tuple[EventSpec, ...] = ()
    internal: bool = False
    initial: bool = False
    callbacks: tuple[CallbackBinding, ...] = ()
    scope_id: "int | None" = None


@dataclass(frozen=True, slots=True)
class HistoryBlueprint:
    """Immutable specification of a :class:`HistoryState`."""

    id: str
    name: str = ""
    value: Any = None
    type: "HistoryType | str" = "shallow"
    transitions: tuple[TransitionBlueprint, ...] = ()
    token: "int | None" = None


@dataclass(frozen=True, slots=True)
class StateBlueprint:
    """Immutable specification of a state (root, compound, parallel, or atomic)."""

    id: str
    name: str = ""
    value: Any = None
    initial: bool = False
    final: bool = False
    parallel: bool = False
    states: tuple["StateBlueprint", ...] = ()
    history: tuple[HistoryBlueprint, ...] = ()
    transitions: tuple[TransitionBlueprint, ...] = ()
    events: tuple[EventSpec, ...] = ()
    event_aliases: tuple[tuple[str, str], ...] = ()
    unnamed_events: tuple[tuple[int, tuple[str, ...]], ...] = ()
    callbacks: tuple[CallbackBinding, ...] = ()
    state_callbacks: tuple[tuple[StateRef, CallbackBinding], ...] = ()
    event_callbacks: tuple[tuple[str, CallbackBinding], ...] = ()
    methods: tuple[tuple[str, Any], ...] = ()
    token: "int | None" = None
    scope_id: "int | None" = None
    origin_scopes: frozenset[int] = field(default_factory=frozenset)


@dataclass(frozen=True, slots=True)
class StateChartBlueprint:
    """Complete, format-neutral, immutable blueprint of a statechart."""

    name: str
    root: StateBlueprint
    start_configuration_values: tuple[Any, ...] = ()
    validate_disconnected_states: bool = True
    validate_trap_states: bool = True
    validate_final_reachability: bool = True


# ---------------------------------------------------------------------------
# Helpers to lower Python class bodies into a StateBlueprint
# ---------------------------------------------------------------------------


def _is_ignored_body_key(name: str) -> bool:
    """Ignore Python dunders and synthetic non-identifier keys (e.g. pytest ``@py_assert*``)."""
    return not name.isidentifier() or (
        len(name) > 4 and name.startswith("__") and name.endswith("__")
    )


def has_statechart_declarations(attrs: Mapping[str, Any]) -> bool:
    """Whether a plain mixin namespace declares states, events, or transitions."""
    from .state import State
    from .states import States

    return any(
        isinstance(val, (State, States, Event, Transition, TransitionList))
        for key, val in attrs.items()
        if not _is_ignored_body_key(key)
    )


def _ref_for_state(state: "State") -> StateRef:
    from .state import AnyState

    if isinstance(state, AnyState):
        return AnyStateRef()
    path = getattr(state, "_blueprint_path", None)
    if path is not None:
        return StatePathRef(path)
    return StateTokenRef(getattr(state, "_token", id(state)), repr(state))


def _bindings_from_specs(
    specs: Iterable[CallbackSpec], *, machine_owned_funcs: set[int]
) -> tuple[CallbackBinding, ...]:
    result: list[CallbackBinding] = []
    for spec in specs:
        if spec.is_convention:  # pragma: no cover - declaration specs have no conventions
            continue
        is_owned = callable(spec.func) and id(spec.func) in machine_owned_funcs
        result.append(
            CallbackBinding(
                group=spec.group,
                func=spec.func,
                priority=spec.priority,
                expected_value=spec.expected_value,
                is_event=spec.is_event,
                is_machine_owned=is_owned,
            )
        )
    return tuple(result)


def _event_spec_from_event(event_id: str, event: Event) -> EventSpec:
    return EventSpec(
        id=event_id,
        name=event._explicit_name,
        delay=event._explicit_delay,
        internal=event._explicit_internal,
    )


def _transition_to_blueprint(
    transition: Transition,
    *,
    extra_events: tuple[str, ...] = (),
    scope_id: int,
    machine_owned_funcs: set[int],
) -> TransitionBlueprint:
    events: list[str] = []
    unnamed: list[int] = []
    inline_specs: list[EventSpec] = []

    for ev in transition.events:
        if not ev._has_real_id:
            unnamed.append(ev._token)
        else:
            events.append(ev.id)
            inline_specs.append(_event_spec_from_event(ev.id, ev))

    for ev_id in extra_events:
        if ev_id not in events:
            events.append(ev_id)

    return TransitionBlueprint(
        source=_ref_for_state(transition.source),
        targets=tuple(_ref_for_state(t) for t in transition.targets),
        events=tuple(events),
        unnamed_events=tuple(unnamed),
        inline_event_specs=tuple(inline_specs),
        internal=transition.internal,
        initial=transition.initial,
        callbacks=_bindings_from_specs(transition._specs, machine_owned_funcs=machine_owned_funcs),
        scope_id=scope_id,
    )


def _as_transition_list(value: "Transition | TransitionList | None") -> list[Transition]:
    if value is None:
        return []
    if isinstance(value, TransitionList):
        return list(value.transitions)
    return [value]


def _retag_blueprint_id(bp: StateBlueprint, new_id: str, scope_id: int) -> StateBlueprint:
    return replace(
        bp,
        id=new_id,
        origin_scopes=bp.origin_scopes | {scope_id},
    )


def _state_to_blueprint(
    state_id: str,
    state: "State",
    *,
    scope_id: int,
    machine_owned_funcs: set[int],
) -> StateBlueprint:
    existing_bp: "StateBlueprint | None" = getattr(state, "_blueprint", None)
    if existing_bp is not None:
        return _retag_blueprint_id(existing_bp, state_id, scope_id)

    child_scope = next_scope_id()
    children = tuple(
        _state_to_blueprint(
            child.id,
            child,
            scope_id=child_scope,
            machine_owned_funcs=machine_owned_funcs,
        )
        for child in state.states
    )
    histories = tuple(_history_to_blueprint(hist.id, hist) for hist in state.history)
    return StateBlueprint(
        id=state_id,
        name=state.name,
        value=state.value,
        initial=state.initial,
        final=state.final,
        parallel=state.parallel,
        states=children,
        history=histories,
        callbacks=_bindings_from_specs(state._specs, machine_owned_funcs=machine_owned_funcs),
        token=getattr(state, "_token", id(state)),
        scope_id=child_scope,
        origin_scopes=frozenset({scope_id}),
    )


def _history_to_blueprint(hist_id: str, hist: "State") -> HistoryBlueprint:
    from .state import HistoryState

    assert isinstance(hist, HistoryState)
    return HistoryBlueprint(
        id=hist_id,
        name=hist.name,
        value=hist.value,
        type=hist.type,
        token=getattr(hist, "_token", id(hist)),
    )


def _all_descendant_tokens(bp: StateBlueprint) -> set[int]:
    tokens: set[int] = set()
    if bp.token is not None:
        tokens.add(bp.token)
    for child in bp.states:
        tokens.update(_all_descendant_tokens(child))
    for hist in bp.history:
        if hist.token is not None:
            tokens.add(hist.token)
    return tokens


def _collect_machine_owned_funcs(
    items: list[tuple[str, Any]], scope: "BodyScope | None"
) -> set[int]:
    from .state import State

    owned: set[int] = set()
    for _key, val in items:
        if callable(val) and not isinstance(val, (State, Event, type)):
            owned.add(id(val))
    if scope is not None:
        for att in scope.callback_attachments:
            if callable(att.func):
                owned.add(id(att.func))
        for eatt in scope.event_callback_attachments:
            if callable(eatt.func):
                owned.add(id(eatt.func))
    return owned


def read_body_blueprint(  # noqa: C901
    *,
    state_id: str,
    attrs: Mapping[str, Any],
    scope: "BodyScope | None" = None,
    nested: bool = False,
    name: str = "",
    value: Any = None,
    initial: bool = False,
    final: bool = False,
    parallel: bool = False,
    enter: Any = None,
    exit: Any = None,
    invoke: Any = None,
    donedata: Any = None,
) -> tuple[StateBlueprint, list[str]]:
    """Read a Python class body (statechart or nested state) into a :class:`StateBlueprint`.

    Returns ``(blueprint, history_default_attr_names)`` where the second item lists
    attribute names bound purely to a history default transition (which declare no event
    and should not remain as attributes on the class).
    """
    from .invoke import normalize_invoke_callbacks
    from .state import HistoryState
    from .state import State
    from .states import States

    scope_id = next_scope_id()
    body_items = [(k, v) for k, v in attrs.items() if not _is_ignored_body_key(k)]
    machine_owned_funcs = _collect_machine_owned_funcs(body_items, scope)

    # First pass: identify states, history states, and duplicate-state bindings.
    raw_states: list[tuple[str, State]] = []
    seen_tokens: dict[int, str] = {}
    nested_child_tokens: set[int] = set()

    def _register_state_entry(sid: str, st: State) -> None:
        tok = getattr(st, "_token", id(st))
        if tok in seen_tokens:
            raise InvalidDefinition(
                _("State '{}' is already declared under the name '{}'.").format(
                    sid, seen_tokens[tok]
                )
            )
        seen_tokens[tok] = sid
        raw_states.append((sid, st))
        bp = getattr(st, "_blueprint", None)
        if bp is not None:
            for child in bp.states:
                nested_child_tokens.update(_all_descendant_tokens(child))
            for hist in bp.history:
                if hist.token is not None:
                    nested_child_tokens.add(hist.token)

    non_state_items: list[tuple[str, Any]] = []
    for key, val in body_items:
        if isinstance(val, States):
            for sid, st in val.items():
                _register_state_entry(sid, st)
        elif isinstance(val, State):
            _register_state_entry(key, val)
        else:
            non_state_items.append((key, val))

    # Filter out states that are already children of a compound/parallel declared in this body
    # (e.g., `home = shire.bag_end`) so they are never re-parented or duplicated.
    child_states: list[StateBlueprint] = []
    child_histories: list[HistoryBlueprint] = []
    direct_state_objects: list[State] = []

    for sid, st in raw_states:
        tok = getattr(st, "_token", id(st))
        if tok in nested_child_tokens or st._parent is not None:
            continue
        direct_state_objects.append(st)
        if isinstance(st, HistoryState):
            child_histories.append(_history_to_blueprint(sid, st))
        else:
            child_states.append(
                _state_to_blueprint(
                    sid, st, scope_id=scope_id, machine_owned_funcs=machine_owned_funcs
                )
            )

    # Second pass: read events, transitions, callbacks, methods, and reject invalid nested attrs.
    transitions: list[TransitionBlueprint] = []
    events: list[EventSpec] = []
    event_aliases: list[tuple[str, str]] = []
    unnamed_events: list[tuple[int, tuple[str, ...]]] = []
    methods: list[tuple[str, Any]] = []
    history_default_attrs: list[str] = []

    # Track object identities of transitions bound to named declarations so:
    # - binding the same TransitionList to two names (`flee = escape = ...`) joins all event
    #   ids onto one TransitionBlueprint instead of duplicating the transition, and
    # - remaining transitions in `scope` or `state.transitions` are treated as bare.
    bound_transition_index: dict[int, int] = {}

    def _add_history_defaults(
        attr_name: str, raw_transitions: list[Transition], *, is_explicit_event_obj: bool
    ) -> None:
        if is_explicit_event_obj:
            raise InvalidDefinition(
                _("History state default transition '{}' cannot be wrapped in an Event.").format(
                    attr_name
                )
            )
        history_default_attrs.append(attr_name)
        for t in raw_transitions:
            if id(t) not in bound_transition_index:
                bound_transition_index[id(t)] = len(transitions)
                transitions.append(
                    _transition_to_blueprint(
                        t,
                        extra_events=(),
                        scope_id=scope_id,
                        machine_owned_funcs=machine_owned_funcs,
                    )
                )

    def _add_named_transitions(
        attr_name: str,
        raw_transitions: list[Transition],
        event_specs: list[EventSpec],
        *,
        is_explicit_event_obj: bool,
    ) -> None:
        if raw_transitions and all(t.source.is_history for t in raw_transitions):
            _add_history_defaults(
                attr_name, raw_transitions, is_explicit_event_obj=is_explicit_event_obj
            )
            return

        expanded_ids = tuple(spec.id for spec in event_specs)
        events.extend(event_specs)
        for spec in event_specs:
            if attr_name != spec.id and (attr_name, spec.id) not in event_aliases:
                event_aliases.append((attr_name, spec.id))

        for t in raw_transitions:
            existing_idx = bound_transition_index.get(id(t))
            if existing_idx is not None:
                existing_bp = transitions[existing_idx]
                merged_events = list(existing_bp.events)
                for eid in expanded_ids:
                    if eid not in merged_events:
                        merged_events.append(eid)
                transitions[existing_idx] = replace(existing_bp, events=tuple(merged_events))
            else:
                bound_transition_index[id(t)] = len(transitions)
                transitions.append(
                    _transition_to_blueprint(
                        t,
                        extra_events=expanded_ids,
                        scope_id=scope_id,
                        machine_owned_funcs=machine_owned_funcs,
                    )
                )

    for key, val in non_state_items:
        if isinstance(val, Event):
            ids = (
                [part for part in val.id.split(" ") if part]
                if val._has_real_id
                else _expand_event_id(key)
            )
            specs = [_event_spec_from_event(eid, val) for eid in ids]
            raw_trans = _as_transition_list(val._transitions)
            if not val._has_real_id:
                unnamed_events.append((val._token, tuple(ids)))
            _add_named_transitions(key, raw_trans, specs, is_explicit_event_obj=True)
        elif isinstance(val, (Transition, TransitionList)):
            ids = _expand_event_id(key)
            specs = [EventSpec(id=eid) for eid in ids]
            _add_named_transitions(
                key, _as_transition_list(val), specs, is_explicit_event_obj=False
            )
        elif is_unbounded_reference(val):
            methods.append((val.attr_name, val))
            if getattr(val, "is_event", False):
                ids = _expand_event_id(key)
                specs = [EventSpec(id=eid) for eid in ids]
                _add_named_transitions(
                    key,
                    _as_transition_list(getattr(val, "_transitions", None)),
                    specs,
                    is_explicit_event_obj=False,
                )
        elif callable(val) and not isinstance(val, type):
            methods.append((key, val))
        elif nested:
            raise InvalidDefinition(
                _(
                    "Attribute '{}' cannot be declared inside nested state '{}'. "
                    "Declare data attributes and properties on the StateChart class instead."
                ).format(key, state_id or name or "compound")
            )

    # Third pass: capture bare (unassigned) transitions!
    bare_candidates: list[Transition] = []
    if scope is not None:
        bare_candidates.extend(scope.transitions)
    for st in direct_state_objects:
        bare_candidates.extend(st.transitions)

    for t in bare_candidates:
        if id(t) in bound_transition_index:
            continue
        bound_transition_index[id(t)] = len(transitions)
        transitions.append(
            _transition_to_blueprint(
                t,
                extra_events=(),
                scope_id=scope_id,
                machine_owned_funcs=machine_owned_funcs,
            )
        )

    # Collect decorator callbacks attached to sealed states or compiled events inside this body.
    state_callbacks: list[tuple[StateRef, CallbackBinding]] = []
    event_callbacks: list[tuple[str, CallbackBinding]] = []
    if scope is not None:
        for att in scope.callback_attachments:
            state_callbacks.append(
                (
                    _ref_for_state(att.target),
                    CallbackBinding(
                        group=att.group,
                        func=att.func,
                        priority=att.priority,
                        expected_value=att.expected_value,
                        is_machine_owned=id(att.func) in machine_owned_funcs,
                    ),
                )
            )
        for eatt in scope.event_callback_attachments:
            event_callbacks.append(
                (
                    eatt.event_id,
                    CallbackBinding(
                        group=eatt.group,
                        func=eatt.func,
                        priority=eatt.priority,
                        expected_value=eatt.expected_value,
                        is_machine_owned=id(eatt.func) in machine_owned_funcs,
                    ),
                )
            )

    # Inline state callbacks (for nested State.Compound / State.Parallel kwargs).
    own_callbacks: list[CallbackBinding] = []
    for group, raw in (
        (CallbackGroup.ENTER, enter),
        (CallbackGroup.EXIT, exit),
        (CallbackGroup.INVOKE, normalize_invoke_callbacks(invoke)),
    ):
        if raw is not None:
            for item in ensure_iterable(raw):
                own_callbacks.append(CallbackBinding(group=group, func=item))
    if donedata is not None:
        if not final:
            raise InvalidDefinition(_("'donedata' can only be specified on final states."))
        for item in ensure_iterable(donedata):
            own_callbacks.append(CallbackBinding(group=CallbackGroup.ENTER, func=item))

    blueprint = StateBlueprint(
        id=state_id,
        name=name,
        value=value,
        initial=initial,
        final=final,
        parallel=parallel,
        states=tuple(child_states),
        history=tuple(child_histories),
        transitions=tuple(transitions),
        events=tuple(events),
        event_aliases=tuple(event_aliases),
        unnamed_events=tuple(unnamed_events),
        callbacks=tuple(own_callbacks),
        state_callbacks=tuple(state_callbacks),
        event_callbacks=tuple(event_callbacks),
        methods=tuple(methods),
        scope_id=scope_id,
        origin_scopes=frozenset({scope_id}),
    )
    return blueprint, history_default_attrs


# ---------------------------------------------------------------------------
# Pure algebraic merge along Python MRO (diamond-safe, mutation-free)
# ---------------------------------------------------------------------------


def _tag_root_children_with_scopes(
    states: tuple[StateBlueprint, ...], extra_scopes: frozenset[int]
) -> tuple[StateBlueprint, ...]:
    return tuple(replace(s, origin_scopes=s.origin_scopes | extra_scopes) for s in states)


def merge_mro_blueprints(
    ancestors: Iterable[tuple[type, StateBlueprint]],
    own_cls: type,
    own_root: StateBlueprint,
    *,
    name: str,
    start_configuration_values: tuple[Any, ...] = (),
    validate_disconnected_states: bool = True,
    validate_trap_states: bool = True,
    validate_final_reachability: bool = True,
) -> StateChartBlueprint:
    """Merge per-class own blueprints in MRO order (base-first) without duplicating diamonds.

    Each ancestor's top-level states receive the ``scope_id`` of every subclass in the lineage
    that inherits from that ancestor, so ``from_.any()`` declared in a subclass covers its
    inherited states without leaking across unrelated sibling bases in multiple inheritance.
    """
    entries: list[tuple[type, StateBlueprint]] = [*ancestors, (own_cls, own_root)]
    if len(entries) == 1:
        return StateChartBlueprint(
            name=name,
            root=own_root,
            start_configuration_values=start_configuration_values,
            validate_disconnected_states=validate_disconnected_states,
            validate_trap_states=validate_trap_states,
            validate_final_reachability=validate_final_reachability,
        )

    merged_states: list[StateBlueprint] = []
    state_owners: dict[str, str] = {}
    merged_history: list[HistoryBlueprint] = []
    history_owners: dict[str, str] = {}

    for cls_entry, bp in entries:
        sub_scopes = frozenset(
            other_bp.scope_id
            for other_cls, other_bp in entries
            if other_bp.scope_id is not None
            and (
                issubclass(other_cls, cls_entry)
                or (not hasattr(other_cls, "__blueprint__") and issubclass(cls_entry, other_cls))
            )
        )
        for st in _tag_root_children_with_scopes(bp.states, sub_scopes):
            if st.id in state_owners:
                raise InvalidDefinition(
                    _(
                        "State '{}' in '{}' is already inherited from '{}'. "
                        "Redeclaring an inherited state is not supported."
                    ).format(st.id, cls_entry.__name__, state_owners[st.id])
                )
            state_owners[st.id] = cls_entry.__name__
            merged_states.append(st)

        for hist in bp.history:
            if hist.id in history_owners:
                raise InvalidDefinition(
                    _(
                        "History state '{}' in '{}' is already inherited from '{}'. "
                        "Redeclaring an inherited history state is not supported."
                    ).format(hist.id, cls_entry.__name__, history_owners[hist.id])
                )
            history_owners[hist.id] = cls_entry.__name__
            merged_history.append(hist)

    roots = [bp for _cls, bp in entries]
    combined_root = StateBlueprint(
        id=own_root.id,
        name=own_root.name,
        value=own_root.value,
        states=tuple(merged_states),
        history=tuple(merged_history),
        transitions=tuple(t for r in roots for t in r.transitions),
        events=tuple(e for r in roots for e in r.events),
        event_aliases=tuple(a for r in roots for a in r.event_aliases),
        unnamed_events=tuple(u for r in roots for u in r.unnamed_events),
        callbacks=own_root.callbacks,
        state_callbacks=tuple(sc for r in roots for sc in r.state_callbacks),
        event_callbacks=tuple(ec for r in roots for ec in r.event_callbacks),
        methods=own_root.methods,
        scope_id=own_root.scope_id,
        origin_scopes=own_root.origin_scopes,
    )

    return StateChartBlueprint(
        name=name,
        root=combined_root,
        start_configuration_values=start_configuration_values,
        validate_disconnected_states=validate_disconnected_states,
        validate_trap_states=validate_trap_states,
        validate_final_reachability=validate_final_reachability,
    )
