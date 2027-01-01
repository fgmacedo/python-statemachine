"""Single compiler that turns a :class:`StateChartBlueprint` into compiled runtime state graph.

Both Python class declarations and declarative IO formats (SCXML, JSON, YAML, dict) pass
through :func:`compile_blueprint`, guaranteeing uniform semantics, validation, event metadata,
root-state structure, and isolation across subclasses.
"""

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from itertools import combinations
from itertools import count
from typing import Any
from typing import cast

from .blueprint import AnyStateRef
from .blueprint import CallbackBinding
from .blueprint import EventSpec
from .blueprint import HistoryBlueprint
from .blueprint import StateBlueprint
from .blueprint import StateChartBlueprint
from .blueprint import StatePathRef
from .blueprint import StateRef
from .blueprint import StateTokenRef
from .blueprint import TransitionBlueprint
from .callback_names import ambiguous_callback_names
from .callbacks import CallbackGroup
from .callbacks import CallbackSpec
from .callbacks import CallbackSpecList
from .event import Event
from .exceptions import InvalidDefinition
from .execution_plan import StaticTransitionPlan
from .execution_plan import build_static_transition_plan
from .execution_plan import can_be_active_together
from .execution_plan import chain_eventless_transitions
from .execution_plan import chain_named_transitions
from .execution_plan import compute_default_initial_entry_states
from .graph import disconnected_states
from .graph import states_without_path_to_final_states
from .i18n import _
from .state import _STATE_RESERVED_ATTRS
from .state import HistoryState
from .state import State
from .states import States
from .transition import Transition

_MISSING: Any = object()
_MAX_EVENT_MATCH_CACHE = 4096
_EVENT_MATCH_LOCK = threading.Lock()


@dataclass
class CompiledStateChart:
    """Result of compiling a :class:`StateChartBlueprint`."""

    root: State
    states: States
    states_map: dict[Any, State]
    events: dict[str, Event]
    event_aliases: dict[str, Event]
    state_aliases: dict[str, State]
    nested_event_aliases: frozenset[str]
    initial_state: "State | None"
    final_states: list[State]
    nested_methods: list[tuple[State, str, Any]]
    transition_owners: dict[int, State]
    abstract: bool
    ambiguous_callback_names: frozenset[str] = frozenset()
    has_eventless: bool = False
    has_history: bool = False
    has_inline_callbacks: bool = False
    _default_initial_transitions: "list[Transition] | None" = field(
        default=None, init=False, repr=False, compare=False
    )
    _initial_transitions_by_state: dict[int, Transition] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _default_initial_entry_states: Any = field(
        default=_MISSING, init=False, repr=False, compare=False
    )
    _default_initial_callback_keys: "frozenset[str] | None" = field(
        default=None, init=False, repr=False, compare=False
    )
    _named_chain_cache: dict[int, tuple[Transition, ...]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _eventless_chain_cache: dict[int, tuple[Transition, ...]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _event_match_cache: dict[tuple[int, str], tuple[Transition, ...]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _default_plan_cache: dict[int, "StaticTransitionPlan | None"] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _custom_plan_cache: dict[tuple[int, bool, bool], "StaticTransitionPlan | None"] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def __getstate__(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "states": self.states,
            "states_map": self.states_map,
            "events": self.events,
            "event_aliases": self.event_aliases,
            "state_aliases": self.state_aliases,
            "nested_event_aliases": self.nested_event_aliases,
            "initial_state": self.initial_state,
            "final_states": self.final_states,
            "nested_methods": self.nested_methods,
            "transition_owners": self.transition_owners,
            "abstract": self.abstract,
            "ambiguous_callback_names": self.ambiguous_callback_names,
            "has_eventless": self.has_eventless,
            "has_history": self.has_history,
            "has_inline_callbacks": self.has_inline_callbacks,
        }

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__dict__.update(state)
        self._default_initial_transitions = None
        self._initial_transitions_by_state = {}
        self._default_initial_entry_states = _MISSING
        self._default_initial_callback_keys = None
        self._named_chain_cache = {}
        self._eventless_chain_cache = {}
        self._event_match_cache = {}
        self._default_plan_cache = {}
        self._custom_plan_cache = {}

    def initial_transition_for(self, state: State) -> Transition:
        """Return a cached synthetic ``__initial__`` transition targeting ``state``."""
        sid = id(state)
        cached = self._initial_transitions_by_state.get(sid)
        if cached is not None:
            return cached
        empty_state = State()
        empty_state._parent = self.root
        init_t = Transition(empty_state, state, event="__initial__")
        init_t._specs.clear()
        init_t._specs._uid = 0
        init_t._specs._sealed = True
        self._initial_transitions_by_state[sid] = init_t
        return init_t

    def default_initial_transitions(self) -> list[Transition]:
        """Return the cached singleton ``__initial__`` transition list for ``initial_state``."""
        cached = self._default_initial_transitions
        if cached is not None:
            return cached
        assert self.initial_state is not None
        cached = [self.initial_transition_for(self.initial_state)]
        self._default_initial_transitions = cached
        return cached

    def default_initial_entry_states(self) -> "tuple[State, ...] | None":
        """Return cached document-ordered initial entry states for callback-free sync setup."""
        cached = self._default_initial_entry_states
        if cached is not _MISSING:
            return cast("tuple[State, ...] | None", cached)
        result = compute_default_initial_entry_states(self.initial_state)
        self._default_initial_entry_states = result
        return result

    def default_initial_callback_keys(self, entry_states: tuple[State, ...]) -> frozenset[str]:
        """Return registry keys that would execute during default initial state entry."""
        cached = self._default_initial_callback_keys
        if cached is not None:
            return cached
        raw_keys: set[str] = set()
        for s in entry_states:
            raw_keys.add(s.enter.key)
            raw_keys.add(s.invoke.key)
            for t in s.transitions.transitions:
                if t.initial:
                    raw_keys.add(t.on.key)
        cached = frozenset(raw_keys)
        self._default_initial_callback_keys = cached
        return cached

    def match_event(self, state: State, event_str: str) -> tuple[Transition, ...]:
        """Return transitions matching ``event_str`` from ``state`` and its ancestors."""
        sid = id(state)
        key = (sid, event_str)
        cached = self._event_match_cache.get(key)
        if cached is not None:
            return cached
        named = self._named_chain_cache.get(sid)
        if named is None:
            named = chain_named_transitions(state)
            self._named_chain_cache[sid] = named
        matched = tuple(t for t in named if t.match(event_str))
        if matched or event_str in self.events:
            with _EVENT_MATCH_LOCK:
                if len(self._event_match_cache) >= _MAX_EVENT_MATCH_CACHE:
                    self._event_match_cache.pop(next(iter(self._event_match_cache)), None)
                self._event_match_cache[key] = matched
        return matched

    def eventless_transitions(self, state: State) -> tuple[Transition, ...]:
        """Return cached eventless transitions reachable from ``state`` and its ancestors."""
        sid = id(state)
        cached = self._eventless_chain_cache.get(sid)
        if cached is None:
            cached = chain_eventless_transitions(state)
            self._eventless_chain_cache[sid] = cached
        return cached

    def transition_plan(
        self,
        transition: Transition,
        allow_empty_regions: bool = False,
        complete_on_enclosing_target: bool = False,
    ) -> "StaticTransitionPlan | None":
        """Return a memoized :class:`StaticTransitionPlan` for ``transition``, or ``None``."""
        if not transition.source._sealed and not transition._specs._sealed:
            return build_static_transition_plan(
                self.root,
                transition,
                allow_empty_regions=allow_empty_regions,
                complete_on_enclosing_target=complete_on_enclosing_target,
            )
        tid = id(transition)
        if not allow_empty_regions and not complete_on_enclosing_target:
            cached = self._default_plan_cache.get(tid, _MISSING)
            if cached is not _MISSING:
                return cached
            plan = build_static_transition_plan(self.root, transition)
            self._default_plan_cache[tid] = plan
            return plan
        custom_key = (tid, allow_empty_regions, complete_on_enclosing_target)
        cached = self._custom_plan_cache.get(custom_key, _MISSING)
        if cached is not _MISSING:
            return cached
        plan = build_static_transition_plan(
            self.root,
            transition,
            allow_empty_regions=allow_empty_regions,
            complete_on_enclosing_target=complete_on_enclosing_target,
        )
        self._custom_plan_cache[custom_key] = plan
        return plan


def _bp_has_any_ref(node: StateBlueprint) -> bool:
    for t in node.transitions:
        if type(t.source) is AnyStateRef:
            return True
    return any(_bp_has_any_ref(child) for child in node.states)


class _BlueprintCompiler:
    """Compiles one :class:`StateChartBlueprint` into fresh, sealed runtime objects."""

    def __init__(self, blueprint: StateChartBlueprint, owner_cls: Any = None) -> None:
        self.blueprint = blueprint
        self.owner_cls = owner_cls
        self.states_map: dict[Any, State] = {}
        self.history_map: dict[Any, HistoryState] = {}
        self.by_path: dict[tuple[str, ...], State] = {}
        self.by_token: dict[int, State] = {}
        self.scope_children: dict[int, list[State]] = {}
        self.unnamed_events: dict[int, list[str]] = {}
        self.event_specs: dict[str, EventSpec] = {}
        self.raw_aliases: list[tuple[str, str]] = []
        self.nested_event_aliases: set[str] = set()
        self.nested_methods: list[tuple[State, str, Any]] = []
        self.transition_owners: dict[int, State] = {}
        self.all_transitions: list[tuple[State, TransitionBlueprint]] = []
        self.all_state_callbacks: list[tuple[StateRef, CallbackBinding]] = []
        self.all_event_callbacks: list[tuple[str, CallbackBinding]] = []
        self.has_eventless: bool = False
        self.has_inline_callbacks: bool = False
        self._needs_scope_children: bool = _bp_has_any_ref(blueprint.root)
        self.root: State = self._make_root()

    def _make_root(self) -> State:
        return State._make_root(self.blueprint.name, self.owner_cls or object())

    def compile(self) -> CompiledStateChart:
        broot = self.blueprint.root
        if not broot.states:
            if broot.history:
                raise InvalidDefinition(
                    _("A statechart with a history state must declare at least one state.")
                )
            return CompiledStateChart(
                root=self.root,
                states=States(),
                states_map={},
                events=self._build_events_only(broot),
                event_aliases={},
                state_aliases={},
                nested_event_aliases=frozenset(),
                initial_state=None,
                final_states=[],
                nested_methods=[],
                transition_owners={},
                abstract=True,
            )

        # 1. Materialize the entire state & history tree (fresh State objects).
        top_states = States()
        for child_bp in broot.states:
            child = self._materialize_state(child_bp, parent=self.root, path=(child_bp.id,))
            top_states.append(child)
        for hist_bp in broot.history:
            hist = self._materialize_history(hist_bp, parent=self.root, path=(hist_bp.id,))
            self.root.history.append(hist)

        self.root.states = top_states  # type: ignore[assignment]
        self.root.is_atomic = not bool(top_states)
        lookup = self._build_state_lookup(top_states)
        if lookup:
            top_states._lookup = lookup

        # Collect root-level declarations (events, unnamed events, transitions, callbacks).
        self._collect_body_declarations(broot, owner_state=self.root, is_root=True)

        # 2. Resolve event specs across all transitions and build canonical Event objects.
        resolved_transitions = self._prepare_transitions()
        events = {eid: spec.to_event() for eid, spec in self.event_specs.items()}

        # 3. Wire compiled transitions using canonical Event instances.
        compiled_transitions = self._wire_all_transitions(resolved_transitions, events)

        # 4. Attach state-level and event-level decorator callbacks recorded in subclasses.
        self._wire_state_callbacks()
        self._wire_event_callbacks(compiled_transitions)

        # 5. Build explicit event and nested-state aliases.
        event_aliases = {
            attr_name: events[eid] for attr_name, eid in self.raw_aliases if eid in events
        }
        state_aliases = {alias: self._resolve_ref(ref) for alias, ref in broot.state_aliases}

        # 6. Assign document order and default initial states/transitions across the whole tree.
        self._assign_order_and_initials(self.root, count(1))

        initial_state = next(s for s in top_states._states.values() if s._initial)
        final_states = [s for s in top_states._states.values() if s._final]

        # 7. Run structural validations uniformly across the tree.
        self._validate(top_states, initial_state, bool(final_states))

        # 8. Setup convention callbacks and seal all states against future mutation.
        self._setup_and_seal(self.root)

        ambiguous = (
            ambiguous_callback_names(self.root, events=events)
            if self.blueprint.validate_callback_name_conflicts
            else frozenset()
        )

        return CompiledStateChart(
            root=self.root,
            states=top_states,
            states_map=self.states_map,
            events=events,
            event_aliases=event_aliases,
            state_aliases=state_aliases,
            nested_event_aliases=frozenset(self.nested_event_aliases),
            initial_state=initial_state,
            final_states=final_states,
            nested_methods=self.nested_methods,
            transition_owners=self.transition_owners,
            abstract=False,
            ambiguous_callback_names=ambiguous,
            has_eventless=self.has_eventless,
            has_history=bool(self.history_map),
            has_inline_callbacks=self.has_inline_callbacks,
        )

    def _build_state_lookup(self, top_states: States) -> "dict[str, State | None]":
        lookup: dict[str, State | None] = {}
        for path, state in self.by_path.items():
            if state.is_history or len(path) == 1:
                continue
            lookup[".".join(path)] = state
            bare = state.id
            if bare not in top_states._states:
                lookup[bare] = None if bare in lookup else state
        return lookup

    def _build_events_only(self, broot: StateBlueprint) -> dict[str, Event]:
        for spec in broot.events:
            self._merge_event_spec(spec)
        return {eid: spec.to_event() for eid, spec in self.event_specs.items()}

    @staticmethod
    def _validate_state_blueprint(bp: StateBlueprint) -> None:
        if bp.history and not bp.states:
            raise InvalidDefinition(
                _(
                    "Compound state '{}' with a history state must declare at least one child."
                ).format(bp.id)
            )

    def _materialize_state(
        self, bp: StateBlueprint, *, parent: State, path: tuple[str, ...]
    ) -> State:
        self._validate_state_blueprint(bp)

        state = State._compiled(bp, parent, path)

        if state.value in self.states_map:
            existing = self.states_map[state.value]
            raise InvalidDefinition(
                _(
                    "Duplicate state value {!r}: declared by both '{}' and '{}'. "
                    "Give each state a distinct 'value'."
                ).format(state.value, existing.id, state.id)
            )
        self.states_map[state.value] = state
        self.by_path[path] = state
        if bp.token is not None:
            self.by_token[bp.token] = state

        if self._needs_scope_children:
            for scope_id in bp.origin_scopes:
                self.scope_children.setdefault(scope_id, []).append(state)

        if bp.callbacks:
            self._apply_callbacks(state._specs, bp.callbacks)

        if (
            bp.unnamed_events
            or bp.events
            or bp.event_aliases
            or bp.transitions
            or bp.state_callbacks
            or bp.event_callbacks
            or bp.methods
        ):
            self._collect_body_declarations(bp, owner_state=state, is_root=False)

        if bp.states or bp.history:
            self._materialize_children(state, bp, path)

        return state

    def _materialize_children(
        self, state: State, bp: StateBlueprint, path: tuple[str, ...]
    ) -> None:
        is_parallel = state._parallel
        for child_bp in bp.states:
            child = self._materialize_state(child_bp, parent=state, path=(*path, child_bp.id))
            state.states.append(child)
            if is_parallel:
                child._initial = True
            if child._id not in _STATE_RESERVED_ATTRS:
                setattr(state, child._id, child)

        for hist_bp in bp.history:
            hist = self._materialize_history(hist_bp, parent=state, path=(*path, hist_bp.id))
            state.history.append(hist)
            if hist._id not in _STATE_RESERVED_ATTRS:
                setattr(state, hist._id, hist)

    def _materialize_history(
        self, bp: HistoryBlueprint, *, parent: State, path: tuple[str, ...]
    ) -> HistoryState:
        hist = HistoryState(name=bp.name, value=bp.value, type=bp.type)
        hist._set_id(bp.id)
        hist._parent = parent
        hist._blueprint_path = path
        if hist.value in self.history_map:
            existing = self.history_map[hist.value]
            raise InvalidDefinition(
                _(
                    "Duplicate history state value {!r}: declared by both '{}' and '{}'. "
                    "Give each history state a distinct id or 'value'."
                ).format(hist.value, existing.id, hist.id)
            )
        self.history_map[hist.value] = hist
        self.by_path[path] = hist
        if bp.token is not None:
            self.by_token[bp.token] = hist
        for t_bp in bp.transitions:
            self.all_transitions.append((parent, t_bp))
        return hist

    def _collect_body_declarations(
        self, bp: StateBlueprint, *, owner_state: State, is_root: bool
    ) -> None:
        for tok, ids in bp.unnamed_events:
            existing = self.unnamed_events.setdefault(tok, [])
            existing.extend(eid for eid in ids if eid not in existing)
        for spec in bp.events:
            self._merge_event_spec(spec)
        self.raw_aliases.extend(bp.event_aliases)
        if bp.transitions:
            self.all_transitions.extend((owner_state, t_bp) for t_bp in bp.transitions)
        self.all_state_callbacks.extend(bp.state_callbacks)
        self.all_event_callbacks.extend(bp.event_callbacks)
        if not is_root:
            if bp.event_aliases:
                self.nested_event_aliases.update(attr_name for attr_name, _eid in bp.event_aliases)
            if bp.methods:
                self.nested_methods.extend(
                    (owner_state, attr_name, func) for attr_name, func in bp.methods
                )

    def _merge_event_spec(self, spec: EventSpec) -> None:
        existing = self.event_specs.get(spec.id)
        if existing is None:
            self.event_specs[spec.id] = spec
        elif spec.name is not None or spec.delay is not None or spec.internal is not None:
            self.event_specs[spec.id] = existing.merge(spec)

    def _resolve_ref(self, ref: StateRef) -> State:
        if type(ref) is StateTokenRef:
            state = self.by_token.get(ref.token)
            if state is None:
                raise InvalidDefinition(
                    _("Transition references state {} which is not declared in '{}'.").format(
                        ref.state_repr, self.blueprint.name
                    )
                )
            return state
        if type(ref) is StatePathRef:
            state = self.by_path.get(ref.path)
            if state is None:
                raise InvalidDefinition(
                    _("Transition references unknown state path '{}'.").format(".".join(ref.path))
                )
            return state
        raise InvalidDefinition(
            _("Unexpected AnyState reference in target position.")
        )  # pragma: no cover

    def _resolve_unnamed_event_tokens(self, t_bp: TransitionBlueprint) -> list[str]:
        resolved: list[str] = list(t_bp.events)
        for tok in t_bp.unnamed_events:
            ids = self.unnamed_events.get(tok)
            if not ids:
                raise InvalidDefinition(
                    _(
                        "An event in a transition has no id. Give it one with "
                        "`Event(id=...)`, or bind it to a name in the class body."
                    )
                )
            resolved.extend(eid for eid in ids if eid not in resolved)
        return resolved

    def _resolve_transition_events(
        self, t_bp: TransitionBlueprint
    ) -> "tuple[str, ...] | list[str]":
        for spec in t_bp.inline_event_specs:
            self._merge_event_spec(spec)

        resolved: "tuple[str, ...] | list[str]" = (
            self._resolve_unnamed_event_tokens(t_bp) if t_bp.unnamed_events else t_bp.events
        )
        event_specs = self.event_specs
        for eid in resolved:
            if eid not in event_specs:
                event_specs[eid] = EventSpec._bare(eid)
        return resolved

    def _prepare_transitions(
        self,
    ) -> list[tuple[State, TransitionBlueprint, "tuple[str, ...] | list[str]"]]:
        ordered = sorted(self.all_transitions, key=lambda item: item[1].order)
        return [(owner, t_bp, self._resolve_transition_events(t_bp)) for owner, t_bp in ordered]

    def _resolve_targets(self, bp_targets: tuple[StateRef, ...]) -> "State | list[State] | None":
        if not bp_targets:
            return None
        if len(bp_targets) == 1:
            return self._resolve_ref(bp_targets[0])
        return [self._resolve_ref(t_ref) for t_ref in bp_targets]

    def _resolve_sources(self, t_bp: TransitionBlueprint) -> "list[State] | tuple[State, ...]":
        if type(t_bp.source) is AnyStateRef:
            assert t_bp.scope_id is not None
            return [
                s
                for s in self.scope_children.get(t_bp.scope_id, [])
                if not s.final and not s.is_history
            ]
        return (self._resolve_ref(t_bp.source),)

    @staticmethod
    def _validate_multiple_targets(source: State, targets: list[State]) -> None:
        for first, second in combinations(targets, 2):
            if not can_be_active_together(first, second):
                raise InvalidDefinition(
                    _(
                        "Targets '{}' and '{}' of a transition from '{}' cannot be active "
                        "together; they must be in different regions of a parallel state."
                    ).format(first.id, second.id, source.id)
                )

    def _build_compiled_transition(
        self,
        owner: State,
        source: State,
        target_arg: "State | list[State] | None",
        resolved_events: "tuple[str, ...] | list[str]",
        event_objs: "list[Event] | None",
        t_bp: TransitionBlueprint,
    ) -> Transition:
        if source.is_history:
            self._validate_history_transition(source, resolved_events, t_bp)
        if t_bp.initial:
            self._validate_initial_transition(source, target_arg, event_objs, t_bp)

        if isinstance(target_arg, list):
            self._validate_multiple_targets(source, target_arg)

        transition = Transition._compiled(
            source=source,
            target=target_arg,
            internal=t_bp.internal,
            initial=t_bp.initial,
            events=event_objs,
            order=t_bp.order,
        )
        transition_owner = source if t_bp.initial else owner
        if not transition_owner._is_root:
            self.transition_owners[transition._specs._uid] = transition_owner
        if not source.is_history and not t_bp.initial and event_objs is None:
            self.has_eventless = True
        if t_bp.callbacks:
            self._apply_callbacks(transition._specs, t_bp.callbacks)
        source.transitions.transitions.append(transition)
        return transition

    @staticmethod
    def _validate_initial_transition(
        source: State,
        target_arg: "State | list[State] | None",
        event_objs: "list[Event] | None",
        t_bp: TransitionBlueprint,
    ) -> None:
        if event_objs is not None or any(
            cb.group in (CallbackGroup.COND, CallbackGroup.VALIDATOR) for cb in t_bp.callbacks
        ):
            raise InvalidDefinition(_("Initial transitions should not have conditions or events."))
        if any(cb.group in (CallbackGroup.BEFORE, CallbackGroup.AFTER) for cb in t_bp.callbacks):
            raise InvalidDefinition(
                _("Initial transitions do not support 'before' or 'after' callbacks; use 'on'.")
            )
        if t_bp.internal:
            raise InvalidDefinition(_("Initial transitions cannot be marked internal."))
        if source.parallel:
            raise InvalidDefinition(
                _(
                    "Parallel state '{}' cannot have an initial transition; "
                    "declare initial transitions on its child regions."
                ).format(source.id)
            )
        if not source.is_compound:
            raise InvalidDefinition(
                _("Only compound states can have an initial transition, got '{}'.").format(
                    source.id
                )
            )
        targets = (
            target_arg
            if isinstance(target_arg, list)
            else ([target_arg] if target_arg is not None else [])
        )
        if not targets:
            raise InvalidDefinition(
                _("Initial transition of '{}' must specify a target.").format(source.id)
            )
        for tgt in targets:
            if not tgt.is_descendant(source):
                raise InvalidDefinition(
                    _(
                        "Initial transition of '{}' must target a proper descendant of '{}', "
                        "got '{}'."
                    ).format(source.id, source.id, tgt.id)
                )

    def _wire_all_transitions(
        self,
        prepared: list[tuple[State, TransitionBlueprint, "tuple[str, ...] | list[str]"]],
        events: dict[str, Event],
    ) -> list[Transition]:
        created: list[Transition] = []
        for owner, t_bp, resolved_events in prepared:
            target_arg = self._resolve_targets(t_bp.targets)
            sources = self._resolve_sources(t_bp)
            for source in sources:
                event_objs: "list[Event] | None" = (
                    [events[eid] for eid in resolved_events] if resolved_events else None
                )
                created.append(
                    self._build_compiled_transition(
                        owner, source, target_arg, resolved_events, event_objs, t_bp
                    )
                )
        return created

    def _validate_history_transition(
        self, source: State, events: "tuple[str, ...] | list[str]", t_bp: TransitionBlueprint
    ) -> None:
        if not t_bp.targets:
            raise InvalidDefinition(
                _("History state '{}' default transition must specify a target.").format(source.id)
            )
        if events:
            raise InvalidDefinition(
                _("History state '{}' default transition cannot have an event.").format(source.id)
            )
        if any(cb.group in (CallbackGroup.COND, CallbackGroup.VALIDATOR) for cb in t_bp.callbacks):
            raise InvalidDefinition(
                _("History state '{}' default transition cannot have a guard condition.").format(
                    source.id
                )
            )
        if len(source.transitions) >= 1:
            raise InvalidDefinition(
                _("History state '{}' can have at most one default transition.").format(source.id)
            )

    def _wire_state_callbacks(self) -> None:
        for ref, binding in self.all_state_callbacks:
            state = self._resolve_ref(ref)
            self._apply_callbacks(state._specs, (binding,))

    def _wire_event_callbacks(self, transitions: list[Transition]) -> None:
        for event_id, binding in self.all_event_callbacks:
            matching = [t for t in transitions if any(ev == event_id for ev in t.events)]
            if not matching:
                raise InvalidDefinition(
                    _("Cannot add callback '{}' to event '{}' with no transitions.").format(
                        binding.func, event_id
                    )
                )
            for t in matching:
                self._apply_callbacks(t._specs, (binding,))

    def _apply_callbacks(
        self, specs: CallbackSpecList, bindings: tuple[CallbackBinding, ...]
    ) -> None:
        self.has_inline_callbacks = True
        for binding in bindings:
            spec = CallbackSpec(
                binding.func,
                group=binding.group,
                is_event=binding.is_event,
                priority=binding.priority,
                expected_value=binding.expected_value,
            )
            if binding.is_machine_owned:
                spec.bind_to_machine = True
            specs._add(spec, group=binding.group)

    def _assign_order_and_initials(self, parent: State, order: Iterator[int]) -> None:
        """Number the descendants of ``parent`` depth first and mark the default initials."""
        children = (
            parent.states._states.values() if isinstance(parent.states, States) else parent.states
        )
        declared: list[State] = []
        first_child: "State | None" = None
        for state in children:
            if first_child is None:
                first_child = state
            state.document_order = next(order)
            if state.states:
                self._assign_order_and_initials(state, order)
            if state._is_declared_initial:
                declared.append(state)

        if parent._parallel:
            return

        explicit = [t for t in parent.transitions.transitions if t.initial]
        if self._resolve_explicit_or_empty_initial(parent, declared, explicit):
            return

        initial = declared[0] if declared else first_child
        assert initial is not None
        initial._initial = True
        transition = Transition._compiled(parent, initial, initial=True)
        if not parent._is_root:
            self.transition_owners[transition._specs._uid] = parent
        parent.transitions.transitions.append(transition)

    def _resolve_explicit_or_empty_initial(
        self,
        parent: State,
        declared: list[State],
        explicit: list[Transition],
    ) -> bool:
        if len(explicit) > 1:
            raise InvalidDefinition(
                _("State '{0}' has more than one initial transition.").format(parent.id)
            )
        if explicit and declared:
            raise InvalidDefinition(
                _(
                    "State '{0}' cannot have both an explicit initial transition and "
                    "child state(s) marked initial ({1})."
                ).format(parent.id, ", ".join(s.id for s in declared))
            )
        if len(declared) > 1:
            raise InvalidDefinition(
                _(
                    "There should be one and only one initial state. "
                    "Your currently have these: {0}"
                ).format(", ".join(s.id for s in declared))
            )
        if explicit:
            self._validate_explicit_initial_history(parent, explicit[0])
            return True
        return not declared and not parent._is_root and self.blueprint.allow_empty_regions

    @staticmethod
    def _validate_explicit_initial_history(parent: State, transition: Transition) -> None:
        for tgt in transition.targets:
            if tgt.is_history and tgt._parent is parent:
                if not tgt.transitions or any(ht.target is parent for ht in tgt.transitions):
                    raise InvalidDefinition(
                        _(
                            "Initial transition of '{}' cannot target history state '{}' "
                            "without a default transition to a descendant."
                        ).format(parent.id, tgt.id)
                    )

    def _validate(self, top_states: States, initial_state: State, has_top_final: bool) -> None:
        smap_vals = self.states_map.values()
        for state in smap_vals:
            if state._final and state.transitions.transitions:
                invalid_finals = [
                    s.id for s in smap_vals if s._final and s.transitions.transitions
                ]
                raise InvalidDefinition(
                    _("Cannot declare transitions from final state. Invalid state(s): {}").format(
                        invalid_finals
                    )
                )

        if self.blueprint.validate_disconnected_states:
            unreachable = disconnected_states(
                initial_state, smap_vals, has_history=bool(self.history_map)
            )
            if unreachable:
                raise InvalidDefinition(
                    _(
                        "There are unreachable states. "
                        "The statemachine graph should have a single component. "
                        "Disconnected states: {}"
                    ).format([s.id for s in unreachable])
                )

        if self.blueprint.validate_trap_states:
            top_vals = top_states._states.values()
            for s in top_vals:
                if not s._final and not s.states and not s.transitions.transitions:
                    trap_states = [
                        st.id
                        for st in top_vals
                        if not st._final and not st.states and not st.transitions.transitions
                    ]
                    raise InvalidDefinition(
                        _(
                            "All non-final states should have at least one outgoing transition. "
                            "These states have no outgoing transition: {!r}"
                        ).format(trap_states)
                    )

        if self.blueprint.validate_final_reachability and has_top_final:
            no_path = list(states_without_path_to_final_states(top_states))
            if no_path:
                raise InvalidDefinition(
                    _(
                        "All non-final states should have at least one path to a final state. "
                        "These states have no path to a final state: {!r}"
                    ).format([s.id for s in no_path])
                )

    def _setup_and_seal(self, root: State) -> None:
        root._sealed = True
        root._specs._sealed = True
        root._specs._owner = root
        for child in root.states:
            self._setup_and_seal_node(child)
        for hist in root.history:
            self._setup_and_seal_node(hist)

    def _setup_and_seal_node(self, node: State) -> None:
        node._sealed = True
        specs = node._specs
        specs._sealed = True
        specs._owner = node
        if specs._items:
            node._setup()
        else:
            specs.defer_setup(State._setup, node)
        for t in node.transitions.transitions:
            tspecs = t._specs
            if tspecs._items:
                t._setup()
            else:
                tspecs.defer_setup(Transition._setup, t)
        for child in node.states:
            self._setup_and_seal_node(child)
        for hist in node.history:
            self._setup_and_seal_node(hist)


def compile_blueprint(
    blueprint: StateChartBlueprint, *, owner_cls: Any = None
) -> CompiledStateChart:
    """Compile an immutable :class:`StateChartBlueprint` into fresh runtime state objects."""
    return _BlueprintCompiler(blueprint, owner_cls=owner_cls).compile()
