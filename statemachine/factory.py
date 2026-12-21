import re
from copy import copy
from copy import deepcopy
from typing import Any
from typing import cast

from . import registry
from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpecList
from .callbacks import SpecReference
from .callbacks import is_unbounded_reference
from .event import Event
from .event import _expand_event_id
from .exceptions import InvalidDefinition
from .graph import disconnected_states
from .graph import iterate_states
from .graph import iterate_states_and_transitions
from .graph import states_without_path_to_final_states
from .i18n import _
from .spec_parser import names_in_boolean_expr
from .state import AnyState
from .state import HistoryState
from .state import State
from .states import States
from .transition import Transition
from .transition_list import TransitionList


def _same_callable(func: Any, other: Any) -> bool:
    return type(func) is type(other) and func == other


def _can_store_apart(existing: Any, owners: list[tuple[State, Any]]) -> bool:
    """Only callbacks held by object can move to a key of their own: a name is still
    reachable through ``self.<name>``, so it must not lose a plain method or attribute."""
    return all(is_unbounded_reference(func) for _, func in owners) and (
        existing is None or isinstance(existing, Event) or is_unbounded_reference(existing)
    )


def _declared_transitions(attrs: dict[str, Any]) -> dict[Transition, None]:
    """Collect each transition once, even when multiple events use it."""
    declared: dict[Transition, None] = {}
    for value in attrs.values():
        if isinstance(value, Transition):
            declared[value] = None
        elif isinstance(value, TransitionList):
            declared.update(dict.fromkeys(value))
        elif isinstance(value, Event) or getattr(value, "is_event", False):
            declared.update(dict.fromkeys(value._transitions or ()))
    return declared


def _remap_transition(transition: Transition, states: dict[int, State]) -> None:
    transition.source = states.get(id(transition.source), transition.source)
    transition._targets = [states.get(id(target), target) for target in transition.targets]
    transition.is_self = transition.target is transition.source


def _copy_inherited_graph(
    states: list[State], copies: dict[int, State], replacements: dict[int, State]
) -> dict[Transition, Transition]:
    """Copy the graph relationships, preserving user values and callback identities."""
    transitions: dict[Transition, Transition] = {}
    for state in states:
        target = copies[id(state)]
        target._defined = False
        target.parent = copies.get(id(state.parent))
        target.states = [copies[id(child)] for child in state.states]
        target.history = [cast(HistoryState, copies[id(child)]) for child in state.history]
        for child in (*target.states, *target.history):
            setattr(target, child.id, child)
        target.transitions = TransitionList()
        for transition in state.transitions:
            # Keep declared event and callback objects, but give their containers to
            # the child. An event alias adds naming-convention specs during setup.
            memo: dict[int, Any] = dict(replacements)
            for referenced in (transition.source, *transition.targets):
                memo.setdefault(id(referenced), referenced)
            for event in transition.events:
                memo[id(event)] = event
            for spec in transition._specs:
                memo[id(spec.func)] = spec.func
                memo[id(spec.cond)] = spec.cond
            cloned = deepcopy(transition, memo)
            target.transitions.add_transitions(cloned)
            transitions[transition] = cloned
    return transitions


def _remap_event_transitions(
    declaration: Transition | TransitionList | None, copies: dict[Transition, Transition]
) -> TransitionList | None:
    if isinstance(declaration, Transition):
        return TransitionList([copies.get(declaration, declaration)])
    if declaration is not None and copies:
        return TransitionList(copies.get(transition, transition) for transition in declaration)
    return declaration


class StateMachineMetaclass(type):
    "Metaclass for constructing StateMachine classes"

    validate_disconnected_states: bool = True
    """If `True`, the state machine will validate that there are no unreachable states."""

    validate_trap_states: bool = True
    """If ``True``, non-final states without outgoing transitions raise ``InvalidDefinition``."""

    validate_final_reachability: bool = True
    """If ``True`` and final states exist, non-final states without a path to any final
    state raise ``InvalidDefinition``."""

    def __init__(
        cls,
        name: str,
        bases: tuple[type],
        attrs: dict[str, Any],
    ) -> None:
        super().__init__(name, bases, attrs)
        registry.register(cls)
        cls.name = cls.__name__
        cls.id = cls.name.lower()
        # TODO: Experiment with the IDEA of a root state
        # cls.root = State(id=cls.id, name=cls.name)
        cls.states: States = States()
        cls.states_map: dict[Any, State] = {}
        """Map of ``state.value`` to the corresponding :ref:`state`."""

        cls._abstract = True
        cls._events: dict[Event, None] = {}  # used Dict to preserve order and avoid duplicates
        cls._protected_attrs: set = set()
        cls._events_to_update: dict[Event, list[Event]] = {}
        cls._specs = CallbackSpecList()
        cls.prepare = cls._specs.grouper(CallbackGroup.PREPARE).add(
            "prepare_event", priority=CallbackPriority.GENERIC, is_convention=True
        )
        inherited, transition_copies = cls._localize_inherited_graph(attrs, bases)
        cls.add_inherited(bases, inherited)
        cls.add_from_attributes(attrs, transition_copies)
        cls._collect_class_listeners(attrs, bases)
        cls._update_event_references()

        if not cls.states:
            return

        cls._initials_by_document_order(list(cls.states), parent=None)

        initials = [s for s in cls.states if s.initial]
        parallels = [s.id for s in cls.states if s.parallel]
        root_only_has_parallels = len(cls.states) == len(parallels)

        if len(initials) != 1 and not root_only_has_parallels:
            raise InvalidDefinition(
                _(
                    "There should be one and only one initial state. "
                    "Your currently have these: {0}"
                ).format(", ".join(s.id for s in initials))
            )

        if initials:
            cls.initial_state = initials[0]
        else:  # pragma: no cover
            cls.initial_state = None

        cls.final_states: list[State] = [state for state in cls.states if state.final]

        cls._check()
        cls._setup()
        cls._unpack_builders_callbacks(attrs)
        cls._expand_docstring()

    _STATECHART_RE = re.compile(r"\{statechart:(\w+)\}")

    def _expand_docstring(cls) -> None:
        """Replace ``{statechart:FORMAT}`` placeholders in the class docstring."""
        doc = cls.__doc__
        if not doc or not cls._STATECHART_RE.search(doc):
            return

        from .contrib.diagram.formatter import formatter

        def _replace(match: "re.Match[str]") -> str:
            fmt = match.group(1)
            rendered = formatter.render(cls, fmt)  # type: ignore[arg-type]

            # Respect the indentation of the placeholder line.
            line_start = doc.rfind("\n", 0, match.start())
            if line_start == -1:
                indent = ""
            else:
                indent_match = re.match(r"[ \t]*", doc[line_start + 1 : match.start()])
                indent = indent_match.group() if indent_match else ""

            if indent:
                lines = rendered.split("\n")
                rendered = lines[0] + "\n" + "\n".join(indent + line for line in lines[1:])

            return rendered

        cls.__doc__ = cls._STATECHART_RE.sub(_replace, doc)

    def __format__(cls, fmt: str) -> str:
        from .contrib.diagram.formatter import formatter

        return formatter.render(cls, fmt)  # type: ignore[arg-type]

    def _initials_by_document_order(  # noqa: C901
        cls, states: list[State], parent: "State | None" = None, order: int = 1
    ):
        """Set initial state by document order if no explicit initial state is set"""
        initials: list[State] = []
        for s in states:
            s.document_order = order
            order += 1
            if s.states:
                cls._initials_by_document_order(s.states, s, order)
            if s.initial:
                initials.append(s)

        if not initials and states:
            initial = states[0]
            initial._initial = True
            initials.append(initial)

        if not parent:
            return

        # If parent already has a multi-target initial transition (e.g., from SCXML initial
        # attribute targeting multiple parallel regions), don't create default initial transitions.
        if any(t for t in parent.transitions if t.initial and len(t.targets) > 1):
            return

        for initial in initials:
            if not any(t for t in parent.transitions if t.initial and t.target == initial):
                parent.to(initial, initial=True)

        if not parent.parallel:
            return

        for state in states:
            state._initial = True
            if not any(t for t in parent.transitions if t.initial and t.target == state):
                parent.to(state, initial=True)  # pragma: no cover

    def _unpack_builders_callbacks(cls, attrs: dict[str, Any]):
        names_resolved_by_name = cls._names_resolved_by_name()
        relocated: dict[Any, str] = {}
        for attr_name, owners in cls._nested_callbacks().items():
            existing = cls.__dict__.get(attr_name)
            owners = [(s, f) for s, f in owners if not _same_callable(f, existing)]
            if not owners:
                continue
            if existing is None and len(owners) == 1:
                setattr(cls, attr_name, owners[0][1])
                continue
            if attr_name in names_resolved_by_name or not _can_store_apart(existing, owners):
                cls._raise_callback_collision(attr_name, existing, owners, attrs)
            for state, func in owners:
                relocated[func] = f"{state.id}:{attr_name}"
                setattr(cls, relocated[func], func)
        own_states = [value for value in attrs.values() if isinstance(value, State)]
        cls._update_lookup_names(relocated, own_states)

    def _nested_callbacks(cls) -> dict[str, list[tuple[State, Any]]]:
        """Distinct callables declared under each name, with the state body declaring them."""
        claims: dict[str, list[tuple[State, Any]]] = {}
        for state in iterate_states(cls.states):
            if state._callbacks:
                for attr_name, func in state._callbacks.items():
                    owners = claims.setdefault(attr_name, [])
                    if not any(_same_callable(func, other) for _, other in owners):
                        owners.append((state, func))
                state._callbacks = None
        return claims

    def _update_lookup_names(cls, relocated: dict[Any, str], own_states: list[State]):
        """Inherited states share their specs with the base class, which must keep its own."""
        if not relocated:
            return
        for visited in iterate_states_and_transitions(own_states):
            for spec in visited._specs:
                if spec.reference is SpecReference.CALLABLE and spec.func in relocated:
                    spec.lookup_name = relocated[spec.func]

    def _all_specs(cls):
        yield cls._specs
        for visited in iterate_states_and_transitions(cls.states):
            yield visited._specs

    def _names_resolved_by_name(cls) -> set[str]:
        names: set[str] = set()
        for specs in cls._all_specs():
            for spec in specs:
                if spec.may_contain_boolean_expression:
                    names.update(names_in_boolean_expr(spec.attr_name))
                elif spec.reference is SpecReference.NAME:
                    names.add(spec.attr_name)
        return names

    def _raise_callback_collision(
        cls,
        attr_name: str,
        existing: Any,
        owners: list[tuple[State, Any]],
        attrs: dict[str, Any],
    ):
        class_body_names = set(attrs)
        class_body_names.update(
            value.attr_name for value in attrs.values() if getattr(value, "attr_name", None)
        )
        state, func = owners[0]
        if existing is None:
            conflict = _("is declared in both the '{}' and the '{}' state bodies").format(
                state.id, owners[1][0].id
            )
        elif isinstance(existing, Event):
            conflict = _("in the '{}' state body clashes with the event '{}'").format(
                state.id, existing.id
            )
        elif attr_name in class_body_names:
            conflict = _("is declared in both the '{}' state body and the '{}' class body").format(
                state.id, cls.__name__
            )
        else:
            conflict = _("in the '{}' state body clashes with the '{}' attribute of '{}'").format(
                state.id, attr_name, cls.__name__
            )
        name = func.__name__ if getattr(func, "is_event", False) else attr_name
        raise InvalidDefinition(
            _(
                "Callback '{}' {}. Nested state bodies share the class namespace. "
                "Rename one of them."
            ).format(name, conflict)
        )

    def _check(cls):
        has_states = bool(cls.states)
        cls._abstract = not has_states

        # do not validate the base abstract classes
        if cls._abstract:  # pragma: no cover
            return

        cls._check_initial_state()
        cls._check_final_states()
        cls._check_disconnected_state()
        cls._check_trap_states()
        cls._check_reachable_final_states()

    def _check_initial_state(cls):
        initials = [s for s in cls.states if s.initial]
        if len(initials) != 1:  # pragma: no cover
            raise InvalidDefinition(
                _(
                    "There should be one and only one initial state. "
                    "You currently have these: {!r}"
                ).format([s.id for s in initials])
            )
        # TODO: Check if this is still needed
        # if not initials[0].transitions.transitions:
        #     raise InvalidDefinition(_("There are no transitions."))

    def _check_final_states(cls):
        final_state_with_invalid_transitions = [
            state for state in cls.final_states if state.transitions
        ]

        if final_state_with_invalid_transitions:
            raise InvalidDefinition(
                _("Cannot declare transitions from final state. Invalid state(s): {}").format(
                    [s.id for s in final_state_with_invalid_transitions]
                )
            )

    def _check_trap_states(cls):
        if not cls.validate_trap_states:
            return
        trap_states = [s for s in cls.states if not s.final and not s.transitions]
        if trap_states:
            raise InvalidDefinition(
                _(
                    "All non-final states should have at least one outgoing transition. "
                    "These states have no outgoing transition: {!r}"
                ).format([s.id for s in trap_states])
            )

    def _check_reachable_final_states(cls):
        if not cls.validate_final_reachability:
            return
        if not any(s.final for s in cls.states):
            return  # No need to check final reachability
        disconnected_states = list(states_without_path_to_final_states(cls.states))
        if disconnected_states:
            raise InvalidDefinition(
                _(
                    "All non-final states should have at least one path to a final state. "
                    "These states have no path to a final state: {!r}"
                ).format([s.id for s in disconnected_states])
            )

    def _check_disconnected_state(cls):
        if not cls.validate_disconnected_states:
            return
        assert cls.initial_state
        states = disconnected_states(cls.initial_state, set(cls.states_map.values()))
        if states:
            raise InvalidDefinition(
                _(
                    "There are unreachable states. "
                    "The statemachine graph should have a single component. "
                    "Disconnected states: {}"
                ).format([s.id for s in states])
            )

    def _setup(cls):
        for visited in iterate_states_and_transitions(cls.states):
            visited._setup()

        cls._protected_attrs = {
            "_abstract",
            "model",
            "state_field",
            "start_value",
            "initial_state",
            "final_states",
            "states",
            "_events",
            "states_map",
            "send",
        } | {s.id for s in cls.states}

    def _collect_class_listeners(cls, attrs: dict[str, Any], bases: tuple[type]):
        """Collect class-level listener declarations from attrs and MRO.

        Listeners declared on parent classes are prepended (MRO order),
        unless the child sets ``listeners_inherit = False``.
        """
        class_listeners: list[Any] = []
        if attrs.get("listeners_inherit", True):
            for base in reversed(bases):
                class_listeners.extend(getattr(base, "_class_listeners", []))
        for entry in attrs.get("listeners", []):
            if entry is None or isinstance(entry, (str, int, float, bool)):
                raise InvalidDefinition(
                    _(
                        "Invalid entry in 'listeners': {!r}. "
                        "Expected a class, callable, or listener instance."
                    ).format(entry)
                )
            class_listeners.append(entry)
        cls._class_listeners: list[Any] = class_listeners

    def _localize_inherited_graph(
        cls, attrs: dict[str, Any], bases: tuple[type, ...]
    ) -> tuple[dict[int, State], dict[Transition, Transition]]:
        """Copy graph structure before attaching transitions that extend a base class."""
        declared = _declared_transitions(attrs)
        if not declared:
            return {}, {}
        states = list(
            iterate_states(state for base in bases for state in getattr(base, "states", ()))
        )
        if not states:
            return {}, {}

        # A declaration may use a state from a grandparent whose graph was already extended.
        active_states = {state.value: state for state in states}
        original_states = {
            id(state): active_states[state.value]
            for base in cls.__mro__[1:]
            for state in iterate_states(getattr(base, "states", ()))
            if state.value in active_states
        }
        if not any(
            id(t.source) in original_states or isinstance(t.source, AnyState) for t in declared
        ):
            return {}, {}

        copies = {id(state): copy(state) for state in states}
        replacements = {identity: copies[id(state)] for identity, state in original_states.items()}
        replacements.update(copies)

        transition_copies = _copy_inherited_graph(states, copies, replacements)

        for value in attrs.values():
            roots = (
                [value] if isinstance(value, State) else value if isinstance(value, States) else ()
            )
            for item in iterate_states_and_transitions(roots):
                if isinstance(item, Transition):
                    _remap_transition(item, replacements)
        for transition in declared:
            if transition in transition_copies:
                continue
            inherited_source = id(transition.source) in replacements
            _remap_transition(transition, replacements)
            if inherited_source:
                transition.source.transitions.add_transitions(transition)
        return copies, transition_copies

    def add_inherited(cls, bases, copies):
        for base in bases:
            for state in getattr(base, "states", []):
                inherited = copies.get(id(state), state)
                if inherited is not state and state.id not in cls.__dict__:
                    setattr(cls, state.id, inherited)
                cls.add_state(state.id, inherited)

            events = getattr(base, "_events", {})
            for event in events:
                cls.add_event(event=Event(id=event.id, name=event.name))

    def add_from_attributes(cls, attrs, transition_copies):  # noqa: C901
        for key, value in attrs.items():
            if isinstance(value, States):
                cls._add_states_from_dict(value)
            if isinstance(value, State):
                cls.add_state(key, value)
            elif isinstance(value, (Transition, TransitionList)):
                transitions = _remap_event_transitions(value, transition_copies)
                for event_id in _expand_event_id(key):
                    cls.add_event(event=Event(transitions=transitions, id=event_id))
            elif isinstance(value, (Event,)):
                event_ids = [value.id] if value._has_real_id else _expand_event_id(key)
                for event_id in event_ids:
                    new_event = Event(
                        transitions=_remap_event_transitions(
                            value._transitions, transition_copies
                        ),
                        id=event_id,
                        name=value.name,
                        delay=value.delay,
                        internal=value.internal,
                    )
                    cls.add_event(event=new_event, old_event=value)
                # Ensure the event is accessible by the Python attribute name
                if key not in event_ids:
                    setattr(cls, key, new_event)
            elif getattr(value, "attr_name", None):
                cls._add_unbounded_callback(key, value, transition_copies)

    def _add_states_from_dict(cls, states):
        for state_id, state in states.items():
            cls.add_state(state_id, state)

    def _add_unbounded_callback(cls, attr_name, func, transition_copies):
        # if func is an event, the `attr_name` will be replaced by an event trigger,
        # so we'll also give the ``func`` a new unique name to be used by the callback
        # machinery that is stored at ``func.attr_name``
        setattr(cls, func.attr_name, func)
        if func.is_event:
            transitions = _remap_event_transitions(func._transitions, transition_copies)
            for event_id in _expand_event_id(attr_name):
                cls.add_event(event=Event(transitions, id=event_id))

    def add_state(cls, id, state: State):
        state._set_id(id)
        cls.states_map[state.value] = state
        if not state.parent:
            cls.states.append(state)
            if not hasattr(cls, id):
                setattr(cls, id, state)

        # also register all events associated directly with transitions
        for event in state.transitions.unique_events:
            cls.add_event(event)

        for substate in state.states:
            cls.add_state(substate.id, substate)

    def add_event(
        cls,
        event: Event,
        old_event: "Event | None" = None,
    ):
        if not event._has_real_id:
            cls._events_to_update.setdefault(event, [])
            return

        transitions = event._transitions
        if transitions is not None:
            transitions._on_event_defined(event=event, states=list(cls.states))

        if event not in cls._events:
            cls._events[event] = None
            setattr(cls, event.id, event)

        if old_event is not None:
            cls._events_to_update.setdefault(old_event, []).append(event)

        return cls._events[event]

    def _update_event_references(cls):
        for old_event, new_events in cls._events_to_update.items():
            for state in cls.states:
                for transition in state.transitions:
                    if old_event in transition._events:
                        if not new_events:
                            raise InvalidDefinition(
                                _("An event in the '{}' has no id.").format(transition)
                            )
                        transition.events._replace(old_event, new_events)

        cls._events_to_update = {}

    @property
    def events(self):
        return list(self._events)
