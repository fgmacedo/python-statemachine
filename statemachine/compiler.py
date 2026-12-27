"""Single compiler that turns a :class:`StateChartBlueprint` into compiled runtime state graph.

Both Python class declarations and declarative IO formats (SCXML, JSON, YAML, dict) pass
through :func:`compile_blueprint`, guaranteeing uniform semantics, validation, event metadata,
root-state structure, and isolation across subclasses.
"""

from dataclasses import dataclass
from typing import Any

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
from .callbacks import CallbackGroup
from .callbacks import CallbackSpec
from .callbacks import CallbackSpecList
from .callbacks import SpecReference
from .callbacks import is_unbounded_reference
from .event import Event
from .exceptions import InvalidDefinition
from .graph import disconnected_states
from .graph import iterate_root_states_and_transitions
from .graph import iterate_states
from .graph import states_without_path_to_final_states
from .i18n import _
from .spec_parser import names_in_boolean_expr
from .state import _STATE_RESERVED_ATTRS
from .state import HistoryState
from .state import State
from .states import States
from .transition import Transition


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
    abstract: bool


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
        self.all_transitions: list[tuple[State, TransitionBlueprint]] = []
        self.all_state_callbacks: list[tuple[StateRef, CallbackBinding]] = []
        self.all_event_callbacks: list[tuple[str, CallbackBinding]] = []
        self.root: State = self._make_root()

    def _make_root(self) -> State:
        root = State(name=self.blueprint.name, value=self.owner_cls or object())
        root._is_root = True
        root._set_id("__root__")
        return root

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
        self._assign_order_and_initials(self.root)

        initial_state = next(s for s in top_states if s.initial)
        final_states = [s for s in top_states if s.final]

        # 7. Run structural validations uniformly across the tree.
        self._validate(top_states, initial_state)

        # 8. Setup convention callbacks and seal all states against future mutation.
        for visited in iterate_root_states_and_transitions(self.root):
            visited._setup()
        self._seal_tree(self.root)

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
            abstract=False,
        )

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

    @staticmethod
    def _instantiate_state(bp: StateBlueprint) -> State:
        if bp.state_cls is State:
            state = State(
                name=bp.name,
                value=bp.value,
                initial=bp.initial,
                final=bp.final,
                parallel=bp.parallel,
            )
        else:
            state = object.__new__(bp.state_cls)
            State.__init__(
                state,
                name=bp.name,
                value=bp.value,
                initial=bp.initial,
                final=bp.final,
                parallel=bp.parallel,
            )
        if bp.extra_attrs:
            for attr_name, attr_val in bp.extra_attrs:
                setattr(state, attr_name, attr_val)
        return state

    def _materialize_state(
        self, bp: StateBlueprint, *, parent: State, path: tuple[str, ...]
    ) -> State:
        self._validate_state_blueprint(bp)

        state = self._instantiate_state(bp)
        state._set_id(bp.id)
        state._parent = parent
        state._blueprint_path = path
        state._is_declared_initial = bp.initial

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

        for child_bp in bp.states:
            child = self._materialize_state(child_bp, parent=state, path=(*path, child_bp.id))
            state.states.append(child)
            child._initial = child._initial or state.parallel
            if child.id not in _STATE_RESERVED_ATTRS:
                setattr(state, child.id, child)

        for hist_bp in bp.history:
            hist = self._materialize_history(hist_bp, parent=state, path=(*path, hist_bp.id))
            state.history.append(hist)
            if hist.id not in _STATE_RESERVED_ATTRS:
                setattr(state, hist.id, hist)

        state.is_atomic = not bool(state.states)
        return state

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
        if isinstance(ref, StatePathRef):
            state = self.by_path.get(ref.path)
            if state is None:
                raise InvalidDefinition(
                    _("Transition references unknown state path '{}'.").format(".".join(ref.path))
                )
            return state
        if isinstance(ref, StateTokenRef):
            state = self.by_token.get(ref.token)
            if state is None:
                raise InvalidDefinition(
                    _("Transition references state {} which is not declared in '{}'.").format(
                        ref.state_repr, self.blueprint.name
                    )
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
        for eid in resolved:
            self.event_specs.setdefault(eid, EventSpec(id=eid))
        return resolved

    def _prepare_transitions(
        self,
    ) -> list[tuple[TransitionBlueprint, "tuple[str, ...] | list[str]"]]:
        ordered = sorted(self.all_transitions, key=lambda item: item[1].order)
        return [(t_bp, self._resolve_transition_events(t_bp)) for _owner, t_bp in ordered]

    def _resolve_targets(self, bp_targets: tuple[StateRef, ...]) -> "State | list[State] | None":
        if not bp_targets:
            return None
        if len(bp_targets) == 1:
            return self._resolve_ref(bp_targets[0])
        return [self._resolve_ref(t_ref) for t_ref in bp_targets]

    def _resolve_sources(self, t_bp: TransitionBlueprint) -> "list[State] | tuple[State, ...]":
        if isinstance(t_bp.source, AnyStateRef):
            assert t_bp.scope_id is not None
            return [
                s
                for s in self.scope_children.get(t_bp.scope_id, [])
                if not s.final and not s.is_history
            ]
        return (self._resolve_ref(t_bp.source),)

    def _build_compiled_transition(
        self,
        source: State,
        target_arg: "State | list[State] | None",
        resolved_events: "tuple[str, ...] | list[str]",
        event_objs: "list[Event] | None",
        t_bp: TransitionBlueprint,
    ) -> Transition:
        if source.is_history:
            self._validate_history_transition(source, resolved_events, t_bp)
        if t_bp.initial and (
            event_objs is not None
            or any(
                cb.group in (CallbackGroup.COND, CallbackGroup.VALIDATOR) for cb in t_bp.callbacks
            )
        ):
            raise InvalidDefinition("Initial transitions should not have conditions or events.")

        transition = Transition(
            source=source,
            target=target_arg,
            internal=t_bp.internal,
            initial=t_bp.initial,
        )
        if event_objs is not None:
            transition._events._items = list(event_objs)
        if t_bp.callbacks:
            self._apply_callbacks(transition._specs, t_bp.callbacks)
        source.transitions.transitions.append(transition)
        return transition

    def _wire_all_transitions(
        self,
        prepared: list[tuple[TransitionBlueprint, "tuple[str, ...] | list[str]"]],
        events: dict[str, Event],
    ) -> list[Transition]:
        created: list[Transition] = []
        for t_bp, resolved_events in prepared:
            target_arg = self._resolve_targets(t_bp.targets)
            sources = self._resolve_sources(t_bp)
            event_objs: "list[Event] | None" = (
                [events[eid] for eid in resolved_events] if resolved_events else None
            )
            for source in sources:
                created.append(
                    self._build_compiled_transition(
                        source, target_arg, resolved_events, event_objs, t_bp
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

    @staticmethod
    def _apply_callbacks(specs: CallbackSpecList, bindings: tuple[CallbackBinding, ...]) -> None:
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

    def _assign_order_and_initials(self, parent: State, order: int = 1) -> None:
        for state in parent.states:
            state.document_order = order
            order += 1
            if state.states:
                self._assign_order_and_initials(state, order)

        self._check_declared_initials(parent)
        initials = [s for s in parent.states if s.initial]
        if not initials:
            first = parent.states[0]
            first._initial = True
            initials = [first]

        if any(t for t in parent.transitions if t.initial and len(t.targets) > 1):
            return

        self._add_initial_transitions(parent, initials)

    @staticmethod
    def _check_declared_initials(parent: State) -> None:
        declared = [s for s in parent.states if s._is_declared_initial]
        if (
            not parent.parallel
            and len(declared) > 1
            and not any(t.initial for t in parent.transitions)
        ):
            raise InvalidDefinition(
                _(
                    "There should be one and only one initial state. "
                    "Your currently have these: {0}"
                ).format(", ".join(s.id for s in declared))
            )

    @staticmethod
    def _add_initial_transitions(parent: State, initials: list[State]) -> None:
        parent_transitions = parent.transitions.transitions
        if not parent_transitions:
            for initial in initials:
                parent_transitions.append(Transition(parent, initial, initial=True))
            return
        for initial in initials:
            if not any(t.initial and t.target == initial for t in parent_transitions):
                parent_transitions.append(Transition(parent, initial, initial=True))

    def _validate(self, top_states: States, initial_state: State) -> None:
        # 1. Final states must NEVER have outgoing transitions, at ANY level (SCXML & UML).
        invalid_finals = [
            state for state in iterate_states(top_states) if state.final and state.transitions
        ]
        if invalid_finals:
            raise InvalidDefinition(
                _("Cannot declare transitions from final state. Invalid state(s): {}").format(
                    [s.id for s in invalid_finals]
                )
            )

        # 2. Disconnected states check (when enabled).
        if self.blueprint.validate_disconnected_states:
            unreachable = disconnected_states(initial_state, set(self.states_map.values()))
            if unreachable:
                raise InvalidDefinition(
                    _(
                        "There are unreachable states. "
                        "The statemachine graph should have a single component. "
                        "Disconnected states: {}"
                    ).format([s.id for s in unreachable])
                )

        # 3. Trap states check (top-level non-final states without outgoing transitions).
        if self.blueprint.validate_trap_states:
            trap_states = [s for s in top_states if not s.final and not s.transitions]
            if trap_states:
                raise InvalidDefinition(
                    _(
                        "All non-final states should have at least one outgoing transition. "
                        "These states have no outgoing transition: {!r}"
                    ).format([s.id for s in trap_states])
                )

        # 4. Reachability to final states (when final states exist at top level).
        if self.blueprint.validate_final_reachability and any(s.final for s in top_states):
            no_path = list(states_without_path_to_final_states(top_states))
            if no_path:
                raise InvalidDefinition(
                    _(
                        "All non-final states should have at least one path to a final state. "
                        "These states have no path to a final state: {!r}"
                    ).format([s.id for s in no_path])
                )

    def _seal_tree(self, state: State) -> None:
        state._sealed = True
        state._specs._sealed = True
        state._specs._owner = state
        for child in state.states:
            self._seal_tree(child)
        for hist in state.history:
            hist._sealed = True
            hist._specs._sealed = True
            hist._specs._owner = hist


def compile_blueprint(
    blueprint: StateChartBlueprint, *, owner_cls: Any = None
) -> CompiledStateChart:
    """Compile an immutable :class:`StateChartBlueprint` into fresh runtime state objects."""
    return _BlueprintCompiler(blueprint, owner_cls=owner_cls).compile()


def names_resolved_by_name(root_specs: CallbackSpecList, root_state: State) -> set[str]:
    """Return every identifier referenced by string name or boolean expression."""
    names: set[str] = set()
    for specs in (
        root_specs,
        *(v._specs for v in iterate_root_states_and_transitions(root_state)),
    ):
        for spec in specs:
            if spec.may_contain_boolean_expression:
                names.update(names_in_boolean_expr(spec.attr_name))
            elif spec.reference is SpecReference.NAME:
                names.add(spec.attr_name)
    return names


def can_store_apart(existing: Any, owners: list[tuple[State, Any]]) -> bool:
    """Whether callbacks sharing a name can stay isolated by object reference."""
    return all(is_unbounded_reference(func) for _, func in owners) and (
        existing is None or isinstance(existing, Event) or is_unbounded_reference(existing)
    )


def same_callable(func: Any, other: Any) -> bool:
    return type(func) is type(other) and func == other
