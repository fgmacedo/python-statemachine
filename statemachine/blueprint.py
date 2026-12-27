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

from collections.abc import Container
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from itertools import count
from typing import Any

from ._body_scope import BodyScope
from ._body_scope import CallbackAttachment
from ._body_scope import EventCallbackAttachment
from ._body_scope import _BodyNamespace
from ._body_scope import current_body_scope
from ._body_scope import pop_body_scope
from ._body_scope import push_body_scope
from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpec
from .callbacks import is_unbounded_reference
from .event import Event
from .event import _expand_event_id
from .event import raise_delayed_internal
from .exceptions import InvalidDefinition
from .i18n import _
from .invoke import normalize_invoke_callbacks
from .state import AnyState
from .state import HistoryState
from .state import HistoryType
from .state import State
from .state import extra_state_attrs
from .state import validate_donedata_final
from .states import States
from .transition import Transition
from .transition_list import TransitionList
from .utils import ensure_iterable

__all__ = [
    "AnyStateRef",
    "BodyScope",
    "CallbackAttachment",
    "CallbackBinding",
    "EventCallbackAttachment",
    "EventSpec",
    "HistoryBlueprint",
    "StateBlueprint",
    "StateChartBlueprint",
    "StatePathRef",
    "StateRef",
    "StateTokenRef",
    "TransitionBlueprint",
    "_BodyNamespace",
    "current_body_scope",
    "has_statechart_declarations",
    "merge_mro_blueprints",
    "next_scope_id",
    "pop_body_scope",
    "push_body_scope",
    "read_body_blueprint",
]

_scope_id_gen = count(1)
next_scope_id = _scope_id_gen.__next__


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
            delay=self.delay,
            internal=self.internal,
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


_ANY_STATE_REF = AnyStateRef()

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
    order: int = 0

    def with_events(self, events: tuple[str, ...]) -> "TransitionBlueprint":
        return TransitionBlueprint(
            source=self.source,
            targets=self.targets,
            events=events,
            unnamed_events=self.unnamed_events,
            inline_event_specs=self.inline_event_specs,
            internal=self.internal,
            initial=self.initial,
            callbacks=self.callbacks,
            scope_id=self.scope_id,
            order=self.order,
        )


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
    state_aliases: tuple[tuple[str, StateRef], ...] = ()
    unnamed_events: tuple[tuple[int, tuple[str, ...]], ...] = ()
    callbacks: tuple[CallbackBinding, ...] = ()
    state_callbacks: tuple[tuple[StateRef, CallbackBinding], ...] = ()
    event_callbacks: tuple[tuple[str, CallbackBinding], ...] = ()
    methods: tuple[tuple[str, Any], ...] = ()
    token: "int | None" = None
    scope_id: "int | None" = None
    origin_scopes: frozenset[int] = field(default_factory=frozenset)
    state_cls: type = State
    extra_attrs: tuple[tuple[str, Any], ...] = ()

    def with_id_and_scope(self, new_id: str, scope_id: int) -> "StateBlueprint":
        return StateBlueprint(
            id=new_id,
            name=self.name,
            value=self.value,
            initial=self.initial,
            final=self.final,
            parallel=self.parallel,
            states=self.states,
            history=self.history,
            transitions=self.transitions,
            events=self.events,
            event_aliases=self.event_aliases,
            state_aliases=self.state_aliases,
            unnamed_events=self.unnamed_events,
            callbacks=self.callbacks,
            state_callbacks=self.state_callbacks,
            event_callbacks=self.event_callbacks,
            methods=self.methods,
            token=self.token,
            scope_id=self.scope_id,
            origin_scopes=self.origin_scopes | {scope_id},
            state_cls=self.state_cls,
            extra_attrs=self.extra_attrs,
        )

    def with_origin_scopes(self, extra_scopes: frozenset[int]) -> "StateBlueprint":
        if extra_scopes <= self.origin_scopes:
            return self
        return StateBlueprint(
            id=self.id,
            name=self.name,
            value=self.value,
            initial=self.initial,
            final=self.final,
            parallel=self.parallel,
            states=self.states,
            history=self.history,
            transitions=self.transitions,
            events=self.events,
            event_aliases=self.event_aliases,
            state_aliases=self.state_aliases,
            unnamed_events=self.unnamed_events,
            callbacks=self.callbacks,
            state_callbacks=self.state_callbacks,
            event_callbacks=self.event_callbacks,
            methods=self.methods,
            token=self.token,
            scope_id=self.scope_id,
            origin_scopes=self.origin_scopes | extra_scopes,
            state_cls=self.state_cls,
            extra_attrs=self.extra_attrs,
        )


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
    if name.startswith("__") and len(name) > 4 and name.endswith("__"):
        return True
    return not name.isidentifier()


def has_statechart_declarations(attrs: Mapping[str, Any]) -> bool:
    """Whether a plain mixin namespace declares states, events, or transitions."""
    return any(
        isinstance(val, (State, States, Event, Transition, TransitionList))
        or getattr(val, "is_event", False)
        for key, val in attrs.items()
        if not _is_ignored_body_key(key)
    )


def _ref_for_state(state: State, known_tokens: Container[int] = ()) -> StateRef:
    if isinstance(state, AnyState):
        return _ANY_STATE_REF
    path = state._blueprint_path
    if path is not None:
        return StatePathRef(path)
    tok = state._token
    return StateTokenRef(tok, "" if tok in known_tokens else repr(state))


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
    known_tokens: Container[int] = (),
) -> TransitionBlueprint:
    ev_items = transition._events._items
    if not ev_items:
        events_tuple = extra_events
        unnamed_tuple: tuple[int, ...] = ()
        inline_specs_tuple: tuple[EventSpec, ...] = ()
    else:
        events: list[str] = []
        unnamed: list[int] = []
        inline_specs: list[EventSpec] = []

        for ev in ev_items:
            if not ev._has_real_id:
                unnamed.append(ev._token)
            else:
                events.append(ev.id)
                inline_specs.append(_event_spec_from_event(ev.id, ev))

        for ev_id in extra_events:
            if ev_id not in events:
                events.append(ev_id)

        events_tuple = tuple(events)
        unnamed_tuple = tuple(unnamed)
        inline_specs_tuple = tuple(inline_specs)

    raw_targets = transition._targets
    if len(raw_targets) == 1:
        target_refs: tuple[StateRef, ...] = (_ref_for_state(raw_targets[0], known_tokens),)
    else:
        target_refs = tuple(_ref_for_state(t, known_tokens) for t in raw_targets)

    spec_items = transition._specs.items
    callbacks = (
        _bindings_from_specs(spec_items, machine_owned_funcs=machine_owned_funcs)
        if spec_items
        else ()
    )

    return TransitionBlueprint(
        source=_ref_for_state(transition.source, known_tokens),
        targets=target_refs,
        events=events_tuple,
        unnamed_events=unnamed_tuple,
        inline_event_specs=inline_specs_tuple,
        internal=transition.internal,
        initial=transition.initial,
        callbacks=callbacks,
        scope_id=scope_id,
        order=transition._order,
    )


def _as_transition_list(value: "Transition | TransitionList | None") -> list[Transition]:
    if value is None:
        return []
    if isinstance(value, TransitionList):
        return value.transitions
    return [value]


def _state_to_blueprint(
    state_id: str,
    state: State,
    *,
    scope_id: int,
    machine_owned_funcs: set[int],
    known_tokens: Container[int],
    bound_transition_index: dict[int, int],
) -> StateBlueprint:
    existing_bp = state._blueprint
    if existing_bp is not None:
        return existing_bp.with_id_and_scope(state_id, scope_id)

    if not state._sealed and not state._id:
        state._set_id(state_id)
    child_scope = next_scope_id()
    child_transitions: list[TransitionBlueprint] = []
    children_list: list[StateBlueprint] = []
    if state.states:
        for child in state.states:
            children_list.append(
                _state_to_blueprint(
                    child.id,
                    child,
                    scope_id=child_scope,
                    machine_owned_funcs=machine_owned_funcs,
                    known_tokens=known_tokens,
                    bound_transition_index=bound_transition_index,
                )
            )
            for t in child.transitions.transitions:
                tid = id(t)
                if tid in bound_transition_index:
                    continue
                bound_transition_index[tid] = -1
                child_transitions.append(
                    _transition_to_blueprint(
                        t,
                        extra_events=(),
                        scope_id=child_scope,
                        machine_owned_funcs=machine_owned_funcs,
                        known_tokens=known_tokens,
                    )
                )
    histories = (
        tuple(
            _history_to_blueprint(
                hist.id,
                hist,
                scope_id=child_scope,
                machine_owned_funcs=machine_owned_funcs,
                known_tokens=known_tokens,
                bound_transition_index=bound_transition_index,
            )
            for hist in state.history
        )
        if state.history
        else ()
    )
    spec_items = state._specs.items
    callbacks = (
        _bindings_from_specs(spec_items, machine_owned_funcs=machine_owned_funcs)
        if spec_items
        else ()
    )
    return StateBlueprint(
        id=state_id,
        name=state.name,
        value=state.value,
        initial=state.initial,
        final=state.final,
        parallel=state.parallel,
        states=tuple(children_list),
        history=histories,
        transitions=tuple(child_transitions),
        callbacks=callbacks,
        token=state._token,
        scope_id=child_scope,
        origin_scopes=frozenset({scope_id}),
        state_cls=type(state),
        extra_attrs=extra_state_attrs(state),
    )


def _history_to_blueprint(
    hist_id: str,
    hist: State,
    *,
    scope_id: int,
    machine_owned_funcs: set[int],
    known_tokens: Container[int],
    bound_transition_index: dict[int, int],
) -> HistoryBlueprint:
    assert isinstance(hist, HistoryState)
    hist_transitions: list[TransitionBlueprint] = []
    for t in hist.transitions.transitions:
        tid = id(t)
        if tid in bound_transition_index:
            continue
        bound_transition_index[tid] = -1
        hist_transitions.append(
            _transition_to_blueprint(
                t,
                extra_events=(),
                scope_id=scope_id,
                machine_owned_funcs=machine_owned_funcs,
                known_tokens=known_tokens,
            )
        )
    return HistoryBlueprint(
        id=hist_id,
        name=hist.name,
        value=hist.value,
        type=hist.type,
        transitions=tuple(hist_transitions),
        token=hist._token,
    )


def _collect_state_obj_descendant_tokens(st: State, target: set[int]) -> None:
    for child in st.states:
        target.add(child._token)
        _collect_state_obj_descendant_tokens(child, target)
    for hist in st.history:
        target.add(hist._token)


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
    token: "int | None" = None,
) -> tuple[StateBlueprint, list[str]]:
    """Read a Python class body (statechart or nested state) into a :class:`StateBlueprint`.

    Returns ``(blueprint, history_default_attr_names)`` where the second item lists
    attribute names bound purely to a history default transition (which declare no event
    and should not remain as attributes on the class).
    """
    scope_id = next_scope_id()
    machine_owned_funcs: set[int] = set()

    # First pass: identify states, history states, duplicate-state bindings, and owned funcs.
    raw_states: list[tuple[str, State]] = []
    seen_tokens: dict[int, str] = {}
    nested_child_tokens: set[int] = set()

    def _register_state_entry(sid: str, st: State) -> None:
        tok = st._token
        if tok in seen_tokens:
            raise InvalidDefinition(
                _("State '{}' is already declared under the name '{}'.").format(
                    sid, seen_tokens[tok]
                )
            )
        seen_tokens[tok] = sid
        raw_states.append((sid, st))
        bp = st._blueprint
        if bp is not None:
            for child in bp.states:
                nested_child_tokens.update(_all_descendant_tokens(child))
            for hist in bp.history:
                if hist.token is not None:
                    nested_child_tokens.add(hist.token)
        elif not st._sealed and (st.states or st.history):
            _collect_state_obj_descendant_tokens(st, nested_child_tokens)

    non_state_items: list[tuple[str, Any]] = []
    for key, val in attrs.items():
        if _is_ignored_body_key(key):
            continue
        if isinstance(val, State):
            _register_state_entry(key, val)
        elif isinstance(val, States):
            for sid, st in val.items():
                _register_state_entry(sid, st)
        else:
            non_state_items.append((key, val))
            if callable(val) and hasattr(val, "__get__") and not isinstance(val, (Event, type)):
                machine_owned_funcs.add(id(val))

    # Classify declared states:
    # - Aliases to nested children (e.g. `home = shire.bag_end` or `home = Base.shire.bag_end`)
    #   are recorded in `state_aliases` so they resolve to the compiled child state.
    # - Already-compiled top-level states from another class cannot be re-declared as new states.
    direct_state_entries: list[tuple[str, State]] = []
    state_aliases: list[tuple[str, StateRef]] = []

    for sid, st in raw_states:
        if st._token in nested_child_tokens:
            state_aliases.append((sid, StateTokenRef(st._token)))
            continue
        if st._sealed and st._blueprint is None:
            if st.parent is not None and st._blueprint_path is not None:
                state_aliases.append((sid, StatePathRef(st._blueprint_path)))
                continue
            raise InvalidDefinition(
                _(
                    "Cannot declare state '{}' using already-compiled state {!r}. "
                    "Create a new State() instance instead."
                ).format(sid, st)
            )
        direct_state_entries.append((sid, st))

    all_known_tokens = seen_tokens.keys() | nested_child_tokens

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
                        known_tokens=seen_tokens,
                    )
                )

    def _add_named_transitions(
        attr_name: str,
        raw_transitions: list[Transition],
        event_specs: list[EventSpec],
        *,
        is_explicit_event_obj: bool,
    ) -> None:
        if (
            raw_transitions
            and raw_transitions[0].source.is_history
            and all(t.source.is_history for t in raw_transitions)
        ):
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
            tid = id(t)
            existing_idx = bound_transition_index.get(tid)
            if existing_idx is not None:
                existing_bp = transitions[existing_idx]
                merged_events = list(existing_bp.events)
                for eid in expanded_ids:
                    if eid not in merged_events:
                        merged_events.append(eid)
                transitions[existing_idx] = existing_bp.with_events(tuple(merged_events))
            else:
                bound_transition_index[tid] = len(transitions)
                transitions.append(
                    _transition_to_blueprint(
                        t,
                        extra_events=expanded_ids,
                        scope_id=scope_id,
                        machine_owned_funcs=machine_owned_funcs,
                        known_tokens=seen_tokens,
                    )
                )

    for key, val in non_state_items:
        if isinstance(val, (Transition, TransitionList)):
            ids = _expand_event_id(key)
            specs = [EventSpec(id=eid) for eid in ids]
            _add_named_transitions(
                key, _as_transition_list(val), specs, is_explicit_event_obj=False
            )
        elif isinstance(val, Event):
            if val._has_real_id:
                ids = [part for part in val.id.split(" ") if part]
                if not ids:
                    raise InvalidDefinition(_("Event '{}' cannot have an empty id.").format(key))
            else:
                ids = _expand_event_id(key)
            specs = [_event_spec_from_event(eid, val) for eid in ids]
            raw_trans = _as_transition_list(val._transitions)
            if not val._has_real_id:
                unnamed_events.append((val._token, tuple(ids)))
            _add_named_transitions(key, raw_trans, specs, is_explicit_event_obj=True)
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

    # Build blueprints for direct states/histories now that named transitions are indexed,
    # so programmatic `State(states=[...], history=[...])` child/history transitions are lowered
    # without duplicating transitions already bound to named events.
    child_states: list[StateBlueprint] = []
    child_histories: list[HistoryBlueprint] = []
    direct_state_objects: list[State] = []

    for sid, st in direct_state_entries:
        direct_state_objects.append(st)
        if st.is_history:
            child_histories.append(
                _history_to_blueprint(
                    sid,
                    st,
                    scope_id=scope_id,
                    machine_owned_funcs=machine_owned_funcs,
                    known_tokens=all_known_tokens,
                    bound_transition_index=bound_transition_index,
                )
            )
        else:
            child_states.append(
                _state_to_blueprint(
                    sid,
                    st,
                    scope_id=scope_id,
                    machine_owned_funcs=machine_owned_funcs,
                    known_tokens=all_known_tokens,
                    bound_transition_index=bound_transition_index,
                )
            )

    # Third pass: capture bare (unassigned) transitions!
    if scope is not None and scope.transitions:
        for t in scope.transitions:
            tid = id(t)
            if tid not in bound_transition_index:
                # Ignore bare transitions created inside a helper called during class-body
                # evaluation (e.g. `invoke=make_child()`) whose endpoints are all foreign.
                src = t.source
                if (
                    not isinstance(src, AnyState)
                    and not src._sealed
                    and src._token not in all_known_tokens
                    and all(
                        not tgt._sealed and tgt._token not in all_known_tokens
                        for tgt in t._targets
                    )
                ):
                    continue
                bound_transition_index[tid] = len(transitions)
                transitions.append(
                    _transition_to_blueprint(
                        t,
                        extra_events=(),
                        scope_id=scope_id,
                        machine_owned_funcs=machine_owned_funcs,
                        known_tokens=all_known_tokens,
                    )
                )
    for st in direct_state_objects:
        st_transitions = st.transitions.transitions
        if not st_transitions:
            continue
        for t in st_transitions:
            tid = id(t)
            if tid not in bound_transition_index:
                bound_transition_index[tid] = len(transitions)
                transitions.append(
                    _transition_to_blueprint(
                        t,
                        extra_events=(),
                        scope_id=scope_id,
                        machine_owned_funcs=machine_owned_funcs,
                        known_tokens=all_known_tokens,
                    )
                )

    if len(transitions) > 1:
        transitions.sort(key=lambda t: t.order)

    # Collect decorator callbacks attached to sealed states or compiled events inside this body.
    state_callbacks: list[tuple[StateRef, CallbackBinding]] = []
    event_callbacks: list[tuple[str, CallbackBinding]] = []
    if scope is not None:
        if scope.callback_attachments:
            for att in scope.callback_attachments:
                state_callbacks.append(
                    (
                        _ref_for_state(att.target, seen_tokens),
                        CallbackBinding(
                            group=att.group,
                            func=att.func,
                            priority=att.priority,
                            expected_value=att.expected_value,
                            is_machine_owned=id(att.func) in machine_owned_funcs,
                        ),
                    )
                )
        if scope.event_callback_attachments:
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
    if enter is not None:
        for item in ensure_iterable(enter):
            own_callbacks.append(CallbackBinding(group=CallbackGroup.ENTER, func=item))
    if exit is not None:
        for item in ensure_iterable(exit):
            own_callbacks.append(CallbackBinding(group=CallbackGroup.EXIT, func=item))
    if invoke is not None:
        for item in ensure_iterable(normalize_invoke_callbacks(invoke)):
            own_callbacks.append(CallbackBinding(group=CallbackGroup.INVOKE, func=item))
    if donedata is not None:
        validate_donedata_final(final)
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
        state_aliases=tuple(state_aliases),
        unnamed_events=tuple(unnamed_events),
        callbacks=tuple(own_callbacks),
        state_callbacks=tuple(state_callbacks),
        event_callbacks=tuple(event_callbacks),
        methods=tuple(methods),
        token=token,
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
    return tuple(s.with_origin_scopes(extra_scopes) for s in states)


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
    merged_history: list[HistoryBlueprint] = []
    member_owners: dict[str, str] = {}

    # A plain Python mixin (no `__blueprint__`) acts as if mixed into the earliest
    # concrete StateChart class in the lineage that inherits from it.
    scope_owners: dict[type, type] = {}
    for other_cls, _other_bp in entries:
        if other_cls is own_cls or hasattr(other_cls, "__blueprint__"):
            scope_owners[other_cls] = other_cls
        else:
            host = next(
                (
                    candidate
                    for candidate, _cbp in entries
                    if (candidate is own_cls or hasattr(candidate, "__blueprint__"))
                    and issubclass(candidate, other_cls)
                ),
                own_cls,
            )
            scope_owners[other_cls] = host

    for cls_entry, bp in entries:
        sub_scopes = frozenset(
            other_bp.scope_id
            for other_cls, other_bp in entries
            if other_bp.scope_id is not None and issubclass(scope_owners[other_cls], cls_entry)
        )
        for st in _tag_root_children_with_scopes(bp.states, sub_scopes):
            if st.id in member_owners:
                raise InvalidDefinition(
                    _(
                        "State '{}' in '{}' is already inherited from '{}'. "
                        "Redeclaring an inherited state is not supported."
                    ).format(st.id, cls_entry.__name__, member_owners[st.id])
                )
            member_owners[st.id] = cls_entry.__name__
            merged_states.append(st)

        for hist in bp.history:
            if hist.id in member_owners:
                raise InvalidDefinition(
                    _(
                        "History state '{}' in '{}' is already inherited from '{}'. "
                        "Redeclaring an inherited history state is not supported."
                    ).format(hist.id, cls_entry.__name__, member_owners[hist.id])
                )
            member_owners[hist.id] = cls_entry.__name__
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
        state_aliases=tuple(sa for r in roots for sa in r.state_aliases),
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
