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
from itertools import count
from operator import attrgetter
from typing import Any
from typing import NamedTuple

from ._body_scope import BodyScope
from ._body_scope import CallbackAttachment
from ._body_scope import EventCallbackAttachment
from ._body_scope import _BodyNamespace
from ._body_scope import current_body_scope
from ._body_scope import is_ignored_body_key
from ._body_scope import is_statechart_declaration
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
    "iter_blueprint_declarations",
    "merge_mro_blueprints",
    "next_scope_id",
    "pop_body_scope",
    "push_body_scope",
    "read_body_blueprint",
]

_scope_id_gen = count(1)
next_scope_id = _scope_id_gen.__next__
_EXPANDED_EVENT_PREFIXES = ("done_invoke_", "done_state_", "error_")
_TRANSITION_ORDER = attrgetter("order")
_EMPTY_FROZENSET: frozenset[int] = frozenset()
_tuple_new = tuple.__new__
_COMMON_DUNDERS: frozenset[str] = frozenset(
    {
        "__module__",
        "__qualname__",
        "__firstlineno__",
        "__static_attributes__",
        "__doc__",
        "__annotations__",
        "__classcell__",
    }
)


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


class _EventSpecBase(NamedTuple):
    id: str
    name: "str | None" = None
    delay: "float | None" = None
    internal: "bool | None" = None


class EventSpec(_EventSpecBase):
    """Declarative specification of an event id and its explicit metadata.

    ``None`` on ``name`` / ``delay`` / ``internal`` means "not explicitly specified"
    (e.g., a string reference ``event="go"``), so it never overrides or conflicts with
    an explicit ``Event(...)`` declaration.
    """

    __slots__ = ()

    def __new__(
        cls,
        id: str,
        name: "str | None" = None,
        delay: "float | None" = None,
        internal: "bool | None" = None,
    ) -> "EventSpec":
        if delay and internal:
            raise_delayed_internal(id)
        return _tuple_new(cls, (id, name, delay, internal))

    @classmethod
    def _bare(cls, id: str) -> "EventSpec":
        return _tuple_new(cls, (id, None, None, None))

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
        return Event._from_spec(self)


class StatePathRef(NamedTuple):
    """Reference to a state by its canonical path from the root (e.g. ``('shire', 'bag_end')``)."""

    path: tuple[str, ...]


class StateTokenRef(NamedTuple):
    """Reference to an uncompiled Python ``State`` declaration object by identity token."""

    token: int
    state_repr: str = ""


@dataclass(frozen=True, slots=True)
class AnyStateRef:
    """Placeholder source representing ``from_.any()`` in a declaration scope."""


_ANY_STATE_REF = AnyStateRef()

StateRef = StatePathRef | StateTokenRef | AnyStateRef


@dataclass(slots=True)
class TransitionBlueprint:
    """Specification of a single transition."""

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


@dataclass(slots=True)
class HistoryBlueprint:
    """Specification of a :class:`HistoryState`."""

    id: str
    name: str = ""
    value: Any = None
    type: "HistoryType | str" = "shallow"
    transitions: tuple[TransitionBlueprint, ...] = ()
    token: "int | None" = None


@dataclass(slots=True)
class StateBlueprint:
    """Specification of a state (root, compound, parallel, or atomic)."""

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
    origin_scopes: frozenset[int] = _EMPTY_FROZENSET
    state_cls: type = State
    extra_attrs: tuple[tuple[str, Any], ...] = ()
    from_enum: bool = False

    @classmethod
    def _make_leaf(
        cls,
        id: str,
        *,
        name: str,
        value: Any,
        initial: bool,
        final: bool,
        parallel: bool,
        callbacks: tuple[CallbackBinding, ...],
        token: "int | None",
        origin_scopes: frozenset[int],
        state_cls: type = State,
        extra_attrs: tuple[tuple[str, Any], ...] = (),
        from_enum: bool = False,
    ) -> "StateBlueprint":
        bp = object.__new__(cls)
        bp.id = id
        bp.name = name
        bp.value = value
        bp.initial = initial
        bp.final = final
        bp.parallel = parallel
        bp.states = ()
        bp.history = ()
        bp.transitions = ()
        bp.events = ()
        bp.event_aliases = ()
        bp.state_aliases = ()
        bp.unnamed_events = ()
        bp.callbacks = callbacks
        bp.state_callbacks = ()
        bp.event_callbacks = ()
        bp.methods = ()
        bp.token = token
        bp.scope_id = None
        bp.origin_scopes = origin_scopes
        bp.state_cls = state_cls
        bp.extra_attrs = extra_attrs
        bp.from_enum = from_enum
        return bp

    def with_id_and_scope(self, new_id: str, scope_id: int) -> "StateBlueprint":
        cp = object.__new__(StateBlueprint)
        cp.id = new_id
        cp.name = self.name
        cp.value = self.value
        cp.initial = self.initial
        cp.final = self.final
        cp.parallel = self.parallel
        cp.states = self.states
        cp.history = self.history
        cp.transitions = self.transitions
        cp.events = self.events
        cp.event_aliases = self.event_aliases
        cp.state_aliases = self.state_aliases
        cp.unnamed_events = self.unnamed_events
        cp.callbacks = self.callbacks
        cp.state_callbacks = self.state_callbacks
        cp.event_callbacks = self.event_callbacks
        cp.methods = self.methods
        cp.token = self.token
        cp.scope_id = self.scope_id
        cp.origin_scopes = self.origin_scopes | {scope_id}
        cp.state_cls = self.state_cls
        cp.extra_attrs = self.extra_attrs
        cp.from_enum = self.from_enum
        return cp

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
            from_enum=self.from_enum,
        )


@dataclass(slots=True)
class StateChartBlueprint:
    """Complete, format-neutral blueprint of a statechart."""

    name: str
    root: StateBlueprint
    start_configuration_values: tuple[Any, ...] = ()
    validate_disconnected_states: bool = True
    validate_trap_states: bool = True
    validate_final_reachability: bool = True
    validate_callback_name_conflicts: bool = True
    allow_empty_regions: bool = False
    complete_on_enclosing_target: bool = False


# ---------------------------------------------------------------------------
# Helpers to lower Python class bodies into a StateBlueprint
# ---------------------------------------------------------------------------


def has_statechart_declarations(attrs: Mapping[str, Any]) -> bool:
    """Whether a plain mixin namespace declares states, events, or transitions."""
    return any(
        is_statechart_declaration(val)
        for key, val in attrs.items()
        if not is_ignored_body_key(key)
    )


def iter_blueprint_declarations(
    node: StateBlueprint, *, is_root: bool = True
) -> Iterable[tuple[str, str, "str | None"]]:
    """Yield ``(kind, attr_name, target_id)`` for class-body declarations under ``node``."""
    for st in node.states:
        if not st.from_enum:
            yield ("State", st.id, st.id)
        yield from iter_blueprint_declarations(st, is_root=False)
    if is_root:
        for hist in node.history:
            yield ("History state", hist.id, None)
    for alias, _ref in node.state_aliases:
        yield ("State alias", alias, None)
    for ev in node.events:
        yield ("Event", ev.id, ev.id)
    for alias, eid in node.event_aliases:
        yield ("Event", alias, eid)
    for t in node.transitions:
        for eid in t.events:
            yield ("Event", eid, eid)


def _ref_for_state(state: State, known_tokens: Container[int] = ()) -> StateRef:
    path = state._blueprint_path
    if path is not None:
        return _tuple_new(StatePathRef, (path,))
    if type(state) is not State and isinstance(state, AnyState):
        return _ANY_STATE_REF
    tok = state._token
    return _tuple_new(StateTokenRef, (tok, "" if tok in known_tokens else repr(state)))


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


def _extract_transition_events(
    ev_items: list[Event], extra_events: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[int, ...], tuple[EventSpec, ...]]:
    if not ev_items:
        return extra_events, (), ()

    events: list[str] = []
    unnamed: list[int] = []
    inline_specs: list[EventSpec] = []

    for ev in ev_items:
        if not ev._has_real_id:
            unnamed.append(ev._token)
        else:
            events.append(ev.id)
            inline_specs.append(_event_spec_from_event(ev.id, ev))

    events.extend(ev_id for ev_id in extra_events if ev_id not in events)
    return tuple(events), tuple(unnamed), tuple(inline_specs)


def _transition_to_blueprint(
    transition: Transition,
    *,
    extra_events: tuple[str, ...] = (),
    scope_id: int,
    machine_owned_funcs: set[int],
    known_tokens: Container[int] = (),
) -> TransitionBlueprint:
    events_tuple, unnamed_tuple, inline_specs_tuple = _extract_transition_events(
        transition._events._items, extra_events
    )

    raw_targets = transition._targets
    if len(raw_targets) == 1:
        target_refs: tuple[StateRef, ...] = (_ref_for_state(raw_targets[0], known_tokens),)
    else:
        target_refs = tuple(_ref_for_state(t, known_tokens) for t in raw_targets)

    spec_items = transition._specs._items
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
    from_enum: bool = False,
    origin_scopes: "frozenset[int] | None" = None,
) -> StateBlueprint:
    existing_bp = state._blueprint
    if existing_bp is not None:
        return existing_bp.with_id_and_scope(state_id, scope_id)

    if not state._sealed and not state._id:
        state._set_id(state_id)
    resolved_scopes = frozenset({scope_id}) if origin_scopes is None else origin_scopes
    spec_items = state._specs._items
    callbacks = (
        _bindings_from_specs(spec_items, machine_owned_funcs=machine_owned_funcs)
        if spec_items
        else ()
    )
    state_cls = type(state)
    extras = () if state_cls is State and not state.__dict__ else extra_state_attrs(state)
    if not state.states and not state.history:
        return StateBlueprint._make_leaf(
            state_id,
            name=state.name,
            value=state.value,
            initial=state._initial,
            final=state._final,
            parallel=state._parallel,
            callbacks=callbacks,
            token=state._token,
            origin_scopes=resolved_scopes,
            state_cls=state_cls,
            extra_attrs=extras,
            from_enum=from_enum,
        )

    child_scope = next_scope_id()
    child_origin_scopes = frozenset({child_scope})
    child_transitions: list[TransitionBlueprint] = []
    children_list: list[StateBlueprint] = []
    for child in state.states:
        children_list.append(
            _state_to_blueprint(
                child.id,
                child,
                scope_id=child_scope,
                machine_owned_funcs=machine_owned_funcs,
                known_tokens=known_tokens,
                bound_transition_index=bound_transition_index,
                origin_scopes=child_origin_scopes,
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
    histories = tuple(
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
        origin_scopes=resolved_scopes,
        state_cls=state_cls,
        extra_attrs=extras,
        from_enum=from_enum,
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


def _collect_bp_descendant_tokens(bp: StateBlueprint, target: set[int]) -> None:
    if bp.token is not None:
        target.add(bp.token)
    for child in bp.states:
        _collect_bp_descendant_tokens(child, target)
    for hist in bp.history:
        if hist.token is not None:
            target.add(hist.token)


def _all_descendant_tokens(bp: StateBlueprint) -> set[int]:
    tokens: set[int] = set()
    _collect_bp_descendant_tokens(bp, tokens)
    return tokens


@dataclass(slots=True)
class StateBodyOptions:
    """Optional state metadata and inline callbacks passed to :func:`read_body_blueprint`."""

    value: Any = None
    initial: bool = False
    final: bool = False
    parallel: bool = False
    enter: Any = None
    exit: Any = None
    invoke: Any = None
    donedata: Any = None


_DEFAULT_BODY_OPTIONS = StateBodyOptions()
_INITIAL_BODY_OPTIONS = StateBodyOptions(initial=True)
_PARALLEL_BODY_OPTIONS = StateBodyOptions(parallel=True)
_PARALLEL_INITIAL_BODY_OPTIONS = StateBodyOptions(parallel=True, initial=True)
_PREBUILT_EMPTY_CALLBACK_OPTIONS = (
    _DEFAULT_BODY_OPTIONS,
    _INITIAL_BODY_OPTIONS,
    _PARALLEL_BODY_OPTIONS,
    _PARALLEL_INITIAL_BODY_OPTIONS,
)


def _is_foreign_bare_transition(t: Transition, known_tokens: Container[int]) -> bool:
    src = t.source
    return (
        not isinstance(src, AnyState)
        and not src._sealed
        and src._token not in known_tokens
        and all(not tgt._sealed and tgt._token not in known_tokens for tgt in t._targets)
    )


def _collect_inline_callbacks(options: StateBodyOptions) -> tuple[CallbackBinding, ...]:
    callbacks: list[CallbackBinding] = []
    if options.enter is not None:
        callbacks.extend(
            CallbackBinding(group=CallbackGroup.ENTER, func=item)
            for item in ensure_iterable(options.enter)
        )
    if options.exit is not None:
        callbacks.extend(
            CallbackBinding(group=CallbackGroup.EXIT, func=item)
            for item in ensure_iterable(options.exit)
        )
    if options.invoke is not None:
        callbacks.extend(
            CallbackBinding(group=CallbackGroup.INVOKE, func=item)
            for item in ensure_iterable(options.invoke)
        )
    if options.donedata is not None:
        validate_donedata_final(options.final)
        callbacks.extend(
            CallbackBinding(group=CallbackGroup.ENTER, func=item)
            for item in ensure_iterable(options.donedata)
        )
    return tuple(callbacks)


class _BodyBlueprintReader:
    """Reads a Python class body into an immutable :class:`StateBlueprint`."""

    __slots__ = (
        "state_id",
        "nested",
        "name",
        "token",
        "options",
        "scope",
        "scope_id",
        "machine_owned_funcs",
        "raw_states",
        "seen_tokens",
        "from_enum_tokens",
        "nested_child_tokens",
        "non_state_items",
        "direct_state_entries",
        "state_aliases",
        "all_known_tokens",
        "transitions",
        "events",
        "event_aliases",
        "unnamed_events",
        "methods",
        "history_default_attrs",
        "bound_transition_index",
    )

    def __init__(
        self,
        *,
        state_id: str,
        scope: "BodyScope | None",
        nested: bool,
        name: str,
        token: "int | None",
        options: StateBodyOptions,
    ) -> None:
        self.state_id = state_id
        self.scope = scope
        self.nested = nested
        self.name = name
        self.token = token
        self.options = options
        self.scope_id = next_scope_id()
        self.machine_owned_funcs: set[int] = set()
        self.raw_states: list[tuple[str, State]] = []
        self.seen_tokens: dict[int, str] = {}
        self.from_enum_tokens: set[int] = set()
        self.nested_child_tokens: set[int] = set()
        self.non_state_items: list[tuple[str, Any]] = []
        self.direct_state_entries: list[tuple[str, State]] = []
        self.state_aliases: list[tuple[str, StateRef]] = []
        self.all_known_tokens: Container[int] = ()
        self.transitions: list[TransitionBlueprint] = []
        self.events: list[EventSpec] = []
        self.event_aliases: list[tuple[str, str]] = []
        self.unnamed_events: list[tuple[int, tuple[str, ...]]] = []
        self.methods: list[tuple[str, Any]] = []
        self.history_default_attrs: list[str] = []
        self.bound_transition_index: dict[int, int] = {}

    def read(self, attrs: Mapping[str, Any]) -> tuple[StateBlueprint, list[str]]:
        own_origin_scopes = frozenset({self.scope_id})
        self._scan_attrs(attrs)
        self._classify_states()
        self._process_non_state_items()
        child_states, child_histories = self._build_direct_state_blueprints(own_origin_scopes)
        self._collect_bare_transitions()
        if len(self.transitions) > 1:
            self.transitions.sort(key=_TRANSITION_ORDER)
        state_callbacks, event_callbacks = self._collect_scope_callbacks()
        own_callbacks = (
            ()
            if self.options in _PREBUILT_EMPTY_CALLBACK_OPTIONS
            else _collect_inline_callbacks(self.options)
        )

        blueprint = object.__new__(StateBlueprint)
        blueprint.id = self.state_id
        blueprint.name = self.name
        blueprint.value = self.options.value
        blueprint.initial = self.options.initial
        blueprint.final = self.options.final
        blueprint.parallel = self.options.parallel
        blueprint.states = tuple(child_states)
        blueprint.history = tuple(child_histories) if child_histories else ()
        blueprint.transitions = tuple(self.transitions) if self.transitions else ()
        blueprint.events = tuple(self.events) if self.events else ()
        blueprint.event_aliases = tuple(self.event_aliases) if self.event_aliases else ()
        blueprint.state_aliases = tuple(self.state_aliases) if self.state_aliases else ()
        blueprint.unnamed_events = tuple(self.unnamed_events) if self.unnamed_events else ()
        blueprint.callbacks = own_callbacks
        blueprint.state_callbacks = state_callbacks
        blueprint.event_callbacks = event_callbacks
        blueprint.methods = tuple(self.methods) if self.methods else ()
        blueprint.token = self.token
        blueprint.scope_id = self.scope_id
        blueprint.origin_scopes = own_origin_scopes
        blueprint.state_cls = State
        blueprint.extra_attrs = ()
        blueprint.from_enum = False
        return blueprint, self.history_default_attrs

    def _register_state_entry(self, sid: str, st: State) -> None:
        tok = st._token
        if tok in self.seen_tokens:
            raise InvalidDefinition(
                _("State '{}' is already declared under the name '{}'.").format(
                    sid, self.seen_tokens[tok]
                )
            )
        self.seen_tokens[tok] = sid
        self.raw_states.append((sid, st))
        bp = st._blueprint
        if bp is not None:
            for child in bp.states:
                _collect_bp_descendant_tokens(child, self.nested_child_tokens)
            for hist in bp.history:
                if hist.token is not None:
                    self.nested_child_tokens.add(hist.token)
        elif not st._sealed and (st.states or st.history):
            _collect_state_obj_descendant_tokens(st, self.nested_child_tokens)

    def _scan_attrs(self, attrs: Mapping[str, Any]) -> None:
        for key, val in attrs.items():
            if key in _COMMON_DUNDERS:
                continue
            if key[0] == "_" and is_ignored_body_key(key):
                continue
            val_type = type(val)
            if val_type is State or isinstance(val, State):
                self._register_state_entry(key, val)
            elif val_type is States or isinstance(val, States):
                is_from_enum = getattr(val, "_from_enum", False)
                for sid, st in val.items():
                    if is_from_enum:
                        self.from_enum_tokens.add(st._token)
                    self._register_state_entry(sid, st)
            else:
                if not key.isidentifier():
                    continue
                self.non_state_items.append((key, val))
                if (
                    callable(val)
                    and hasattr(val, "__get__")
                    and not isinstance(val, (Event, type))
                ):
                    self.machine_owned_funcs.add(id(val))

    def _classify_states(self) -> None:
        for sid, st in self.raw_states:
            if st._token in self.nested_child_tokens:
                self.state_aliases.append((sid, StateTokenRef(st._token)))
            elif st._sealed and st._blueprint is None:
                if st.parent is not None and st._blueprint_path is not None:
                    self.state_aliases.append((sid, StatePathRef(st._blueprint_path)))
                else:
                    raise InvalidDefinition(
                        _(
                            "Cannot declare state '{}' using already-compiled state {!r}. "
                            "Create a new State() instance instead."
                        ).format(sid, st)
                    )
            else:
                self.direct_state_entries.append((sid, st))
        self.all_known_tokens = (
            self.seen_tokens.keys() | self.nested_child_tokens
            if self.nested_child_tokens
            else self.seen_tokens
        )

    def _add_history_defaults(
        self, attr_name: str, raw_transitions: list[Transition], *, is_explicit_event_obj: bool
    ) -> None:
        if is_explicit_event_obj:
            raise InvalidDefinition(
                _("History state default transition '{}' cannot be wrapped in an Event.").format(
                    attr_name
                )
            )
        self.history_default_attrs.append(attr_name)
        for t in raw_transitions:
            if id(t) not in self.bound_transition_index:
                self.bound_transition_index[id(t)] = len(self.transitions)
                self.transitions.append(
                    _transition_to_blueprint(
                        t,
                        extra_events=(),
                        scope_id=self.scope_id,
                        machine_owned_funcs=self.machine_owned_funcs,
                        known_tokens=self.seen_tokens,
                    )
                )

    def _bind_transition_events(self, t: Transition, expanded_ids: tuple[str, ...]) -> None:
        tid = id(t)
        existing_idx = self.bound_transition_index.get(tid)
        if existing_idx is not None:
            existing_bp = self.transitions[existing_idx]
            merged = (
                *existing_bp.events,
                *(e for e in expanded_ids if e not in existing_bp.events),
            )
            self.transitions[existing_idx] = existing_bp.with_events(merged)
            return
        self.bound_transition_index[tid] = len(self.transitions)
        self.transitions.append(
            _transition_to_blueprint(
                t,
                extra_events=expanded_ids,
                scope_id=self.scope_id,
                machine_owned_funcs=self.machine_owned_funcs,
                known_tokens=self.seen_tokens,
            )
        )

    def _add_named_transitions(
        self,
        attr_name: str,
        raw_transitions: list[Transition],
        event_specs: list[EventSpec],
        *,
        is_explicit_event_obj: bool,
    ) -> None:
        if raw_transitions and all(t.source.is_history for t in raw_transitions):
            self._add_history_defaults(
                attr_name, raw_transitions, is_explicit_event_obj=is_explicit_event_obj
            )
            return

        expanded_ids = tuple(spec.id for spec in event_specs)
        self.events.extend(event_specs)
        for spec in event_specs:
            if attr_name != spec.id and (attr_name, spec.id) not in self.event_aliases:
                self.event_aliases.append((attr_name, spec.id))

        for t in raw_transitions:
            self._bind_transition_events(t, expanded_ids)

    def _process_event_item(self, key: str, val: Event) -> None:
        if val._has_real_id:
            ids = [part for part in val.id.split(" ") if part]
            if not ids:
                raise InvalidDefinition(_("Event '{}' cannot have an empty id.").format(key))
        else:
            ids = _expand_event_id(key)
            self.unnamed_events.append((val._token, tuple(ids)))
        specs = [_event_spec_from_event(eid, val) for eid in ids]
        self._add_named_transitions(
            key, _as_transition_list(val._transitions), specs, is_explicit_event_obj=True
        )

    def _try_fast_add_transition(self, key: str, val: "Transition | TransitionList") -> bool:
        if key.startswith(_EXPANDED_EVENT_PREFIXES):
            return False
        if isinstance(val, TransitionList):
            ts = val.transitions
            if len(ts) != 1:
                return False
            t = ts[0]
        else:
            t = val
        tid = id(t)
        if t.source.is_history or tid in self.bound_transition_index or t._events._items:
            return False
        self.events.append(EventSpec._bare(key))
        self.bound_transition_index[tid] = len(self.transitions)
        raw_targets = t._targets
        known = self.all_known_tokens
        target_refs: tuple[StateRef, ...] = (
            (_ref_for_state(raw_targets[0], known),)
            if len(raw_targets) == 1
            else tuple(_ref_for_state(tgt, known) for tgt in raw_targets)
        )
        spec_items = t._specs._items
        callbacks = (
            _bindings_from_specs(spec_items, machine_owned_funcs=self.machine_owned_funcs)
            if spec_items
            else ()
        )
        tbp = object.__new__(TransitionBlueprint)
        tbp.source = _ref_for_state(t.source, known)
        tbp.targets = target_refs
        tbp.events = (key,)
        tbp.unnamed_events = ()
        tbp.inline_event_specs = ()
        tbp.internal = t.internal
        tbp.initial = t.initial
        tbp.callbacks = callbacks
        tbp.scope_id = self.scope_id
        tbp.order = t._order
        self.transitions.append(tbp)
        return True

    def _process_non_state_items(self) -> None:
        for key, val in self.non_state_items:
            if isinstance(val, (Transition, TransitionList)):
                if self._try_fast_add_transition(key, val):
                    continue
                specs = [EventSpec(id=eid) for eid in _expand_event_id(key)]
                self._add_named_transitions(
                    key, _as_transition_list(val), specs, is_explicit_event_obj=False
                )
            elif isinstance(val, Event):
                self._process_event_item(key, val)
            elif is_unbounded_reference(val):
                self.methods.append((val.attr_name, val))
                if getattr(val, "is_event", False):
                    specs = [EventSpec(id=eid) for eid in _expand_event_id(key)]
                    self._add_named_transitions(
                        key,
                        _as_transition_list(getattr(val, "_transitions", None)),
                        specs,
                        is_explicit_event_obj=False,
                    )
            elif callable(val) and not isinstance(val, type):
                self.methods.append((key, val))
            elif self.nested:
                raise InvalidDefinition(
                    _(
                        "Attribute '{}' cannot be declared inside nested state '{}'. "
                        "Declare data attributes and properties on the StateChart class instead."
                    ).format(key, self.state_id or self.name or "compound")
                )

    def _build_direct_state_blueprints(
        self,
        own_origin_scopes: frozenset[int],
    ) -> tuple[list[StateBlueprint], list[HistoryBlueprint]]:
        child_states: list[StateBlueprint] = []
        child_histories: list[HistoryBlueprint] = []
        for sid, st in self.direct_state_entries:
            if st.is_history:
                child_histories.append(
                    _history_to_blueprint(
                        sid,
                        st,
                        scope_id=self.scope_id,
                        machine_owned_funcs=self.machine_owned_funcs,
                        known_tokens=self.all_known_tokens,
                        bound_transition_index=self.bound_transition_index,
                    )
                )
            else:
                child_states.append(
                    _state_to_blueprint(
                        sid,
                        st,
                        scope_id=self.scope_id,
                        machine_owned_funcs=self.machine_owned_funcs,
                        known_tokens=self.all_known_tokens,
                        bound_transition_index=self.bound_transition_index,
                        from_enum=st._token in self.from_enum_tokens,
                        origin_scopes=own_origin_scopes,
                    )
                )
        return child_states, child_histories

    def _record_bare_transition(self, t: Transition) -> None:
        tid = id(t)
        if tid in self.bound_transition_index:
            return
        self.bound_transition_index[tid] = len(self.transitions)
        self.transitions.append(
            _transition_to_blueprint(
                t,
                extra_events=(),
                scope_id=self.scope_id,
                machine_owned_funcs=self.machine_owned_funcs,
                known_tokens=self.all_known_tokens,
            )
        )

    def _collect_bare_transitions(self) -> None:
        if self.scope is not None:
            bound = self.bound_transition_index
            known = self.all_known_tokens
            for t in self.scope.transitions:
                if id(t) not in bound and not _is_foreign_bare_transition(t, known):
                    self._record_bare_transition(t)
        for _sid, st in self.direct_state_entries:
            for t in st.transitions.transitions:
                self._record_bare_transition(t)

    def _collect_scope_callbacks(
        self,
    ) -> tuple[
        tuple[tuple[StateRef, CallbackBinding], ...],
        tuple[tuple[str, CallbackBinding], ...],
    ]:
        if self.scope is None or (
            not self.scope.callback_attachments and not self.scope.event_callback_attachments
        ):
            return (), ()
        state_cbs = tuple(
            (
                _ref_for_state(att.target, self.seen_tokens),
                CallbackBinding(
                    group=att.group,
                    func=att.func,
                    priority=att.priority,
                    expected_value=att.expected_value,
                    is_machine_owned=id(att.func) in self.machine_owned_funcs,
                ),
            )
            for att in self.scope.callback_attachments
        )
        event_cbs = tuple(
            (
                eatt.event_id,
                CallbackBinding(
                    group=eatt.group,
                    func=eatt.func,
                    priority=eatt.priority,
                    expected_value=eatt.expected_value,
                    is_machine_owned=id(eatt.func) in self.machine_owned_funcs,
                ),
            )
            for eatt in self.scope.event_callback_attachments
        )
        return state_cbs, event_cbs


def read_body_blueprint(
    *,
    state_id: str,
    attrs: Mapping[str, Any],
    scope: "BodyScope | None" = None,
    nested: bool = False,
    name: str = "",
    token: "int | None" = None,
    options: StateBodyOptions = _DEFAULT_BODY_OPTIONS,
) -> tuple[StateBlueprint, list[str]]:
    """Read a Python class body (statechart or nested state) into a :class:`StateBlueprint`.

    Returns ``(blueprint, history_default_attr_names)`` where the second item lists
    attribute names bound purely to a history default transition (which declare no event
    and should not remain as attributes on the class).
    """
    return _BodyBlueprintReader(
        state_id=state_id,
        scope=scope,
        nested=nested,
        name=name,
        token=token,
        options=options,
    ).read(attrs)


# ---------------------------------------------------------------------------
# Pure algebraic merge along Python MRO (diamond-safe, mutation-free)
# ---------------------------------------------------------------------------


def _tag_root_children_with_scopes(
    states: tuple[StateBlueprint, ...], extra_scopes: frozenset[int]
) -> tuple[StateBlueprint, ...]:
    return tuple(s.with_origin_scopes(extra_scopes) for s in states)


def _compute_scope_owners(
    entries: list[tuple[type, StateBlueprint]], own_cls: type
) -> dict[type, type]:
    """Map each class in ``entries`` to its effective ``StateChart`` host for ``from_.any()``."""
    concrete_classes = [
        cls for cls, _bp in entries if cls is own_cls or hasattr(cls, "__blueprint__")
    ]
    owners: dict[type, type] = {}
    for cls, _bp in entries:
        if cls in concrete_classes:
            owners[cls] = cls
        else:
            owners[cls] = next(
                (host for host in concrete_classes if issubclass(host, cls)),
                own_cls,
            )
    return owners


def _record_unique_member(
    member_id: str,
    kind: str,
    owner_name: str,
    member_owners: dict[str, str],
) -> None:
    if member_id in member_owners:
        raise InvalidDefinition(
            _(
                "{} '{}' in '{}' is already inherited from '{}'. "
                "Redeclaring an inherited {} is not supported."
            ).format(kind, member_id, owner_name, member_owners[member_id], kind.lower())
        )
    member_owners[member_id] = owner_name


def _merge_tuples(tuples: list[tuple[Any, ...]]) -> tuple[Any, ...]:
    non_empty = [t for t in tuples if t]
    if not non_empty:
        return ()
    if len(non_empty) == 1:
        return non_empty[0]
    return tuple(item for t in non_empty for item in t)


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
    validate_callback_name_conflicts: bool = True,
    allow_empty_regions: bool = False,
    complete_on_enclosing_target: bool = False,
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
            validate_callback_name_conflicts=validate_callback_name_conflicts,
            allow_empty_regions=allow_empty_regions,
            complete_on_enclosing_target=complete_on_enclosing_target,
        )

    merged_states: list[StateBlueprint] = []
    merged_history: list[HistoryBlueprint] = []
    member_owners: dict[str, str] = {}
    any_source_scopes = {
        bp.scope_id
        for _cls, bp in entries
        if bp.scope_id is not None
        and any(isinstance(t.source, AnyStateRef) for t in bp.transitions)
    }
    scope_owners = _compute_scope_owners(entries, own_cls) if any_source_scopes else None

    for cls_entry, bp in entries:
        owner_name = cls_entry.__name__
        if scope_owners is None:
            states_to_add = bp.states
        else:
            sub_scopes = frozenset(
                other_bp.scope_id
                for other_cls, other_bp in entries
                if other_bp.scope_id in any_source_scopes
                and issubclass(scope_owners[other_cls], cls_entry)
            )
            states_to_add = _tag_root_children_with_scopes(bp.states, sub_scopes)

        for st in states_to_add:
            _record_unique_member(st.id, "State", owner_name, member_owners)
            merged_states.append(st)

        for hist in bp.history:
            _record_unique_member(hist.id, "History state", owner_name, member_owners)
            merged_history.append(hist)

    roots = [bp for _cls, bp in entries]
    combined_root = StateBlueprint(
        id=own_root.id,
        name=own_root.name,
        value=own_root.value,
        states=tuple(merged_states),
        history=tuple(merged_history),
        transitions=_merge_tuples([r.transitions for r in roots]),
        events=_merge_tuples([r.events for r in roots]),
        event_aliases=_merge_tuples([r.event_aliases for r in roots]),
        state_aliases=_merge_tuples([r.state_aliases for r in roots]),
        unnamed_events=_merge_tuples([r.unnamed_events for r in roots]),
        callbacks=own_root.callbacks,
        state_callbacks=_merge_tuples([r.state_callbacks for r in roots]),
        event_callbacks=_merge_tuples([r.event_callbacks for r in roots]),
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
        validate_callback_name_conflicts=validate_callback_name_conflicts,
        allow_empty_regions=allow_empty_regions,
        complete_on_enclosing_target=complete_on_enclosing_target,
    )
