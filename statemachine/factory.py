import re
import sys
import warnings
from collections.abc import Iterable
from collections.abc import Sequence
from inspect import getattr_static
from typing import Any

from . import registry
from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpecList
from .class_body import ClassBody
from .class_body import Declaration
from .class_body import check_rebound_names
from .class_body import read_declarations
from .event import Event
from .exceptions import InvalidDefinition
from .graph import disconnected_states
from .graph import iterate_states
from .graph import iterate_states_and_transitions
from .graph import states_without_path_to_final_states
from .i18n import _
from .library_names import CLASS_ONLY_NAMES
from .library_names import LIBRARY_NAMES
from .library_names import has_shortcut
from .library_names import kept_message
from .library_names import may_replace
from .library_names import replaced_message
from .library_names import warn_clash
from .spec_parser import names_in_boolean_expr
from .state import State
from .states import States


def _same_callable(func: Any, other: Any) -> bool:
    return type(func) is type(other) and func == other


def _is_chart_root(value: Any) -> bool:
    return isinstance(value, State) and isinstance(value.value, StateMachineMetaclass)


def _warn_state_names(
    chart: "StateMachineMetaclass", declarations: "Iterable[Declaration]"
) -> None:
    for state in iterate_states(s for d in declarations for s in d.states.values()):
        name, compound = state.id, state.parent
        if state._id_is_data or not name:
            continue
        hides_attribute = compound and getattr(compound, name, state) is not state
        if not hides_attribute and name not in LIBRARY_NAMES:
            continue
        subject = _("State {!r} of {}").format(name, chart.__name__)
        hint = _("Use sm.states[{!r}].").format(name)
        if compound and hides_attribute:
            attribute = _("an attribute of every state")
            warn_clash(chart, kept_message(subject, name, hint, repr(compound.id), attribute))
        if name in LIBRARY_NAMES:
            on_instances = name in chart._state_shortcuts and name not in chart._events
            if on_instances or getattr_static(chart, name, None) is state:
                warn_clash(chart, replaced_message(subject, name))
            else:
                warn_clash(chart, kept_message(subject, name, hint, chart.__name__))


def _library_names_on_transitions(chart: "StateMachineMetaclass", body: ClassBody) -> list[Event]:
    """The events with a library name that the class body has on a transition, as in
    ``a.to(b, event="name")``."""
    if LIBRARY_NAMES.isdisjoint(chart._events):
        return []
    transitions = (t for declared in body.declarations for t in declared.all_transitions)
    events = [*body.events_added_to_inherited(), *(e for t in transitions for e in t.events)]
    # An event only on the transition of a history state is not one of the chart.
    return [
        event
        for event in events
        if event.id in LIBRARY_NAMES and event in chart._events and not event._id_is_data
    ]


def _warn_event_names(
    chart: "StateMachineMetaclass",
    declarations: "Sequence[Declaration]",
    on_transitions: "Sequence[Event]",
) -> None:
    ids: dict[str, str] = {event.id: event.id for event in on_transitions}
    for declared in declarations:
        for event in declared.events:
            if not event._id_is_data:
                ids[declared.name] = ids[event.id] = event.id
    send_is_an_event = isinstance(getattr_static(chart, "send", None), Event)
    for name, event_id in ids.items():
        if name not in LIBRARY_NAMES:
            continue
        subject = _("Event {!r} of {}").format(name, chart.__name__)
        if isinstance(getattr_static(chart, name, None), Event):
            warn_clash(chart, replaced_message(subject, name))
        else:
            hint = _("Use sm.send({!r}).").format(event_id)
            if send_is_an_event:
                hint = _("Rename the event 'send' to reach it by id.")
            warn_clash(chart, kept_message(subject, name, hint, chart.__name__))


def _warn_discarded_attributes(
    chart: "StateMachineMetaclass", declarations: "Sequence[Declaration]"
) -> None:
    for declared in declarations:
        name = declared.name
        if declared.states or declared.events:
            continue
        if name in chart._events:
            if callable(declared.value) and vars(chart)[name] is not declared.value:
                warn_clash(
                    chart,
                    _(
                        "The method {name!r} of {chart} is discarded because {name!r} is an "
                        "event. To run it when the event fires, name it on_{name}."
                    ).format(name=name, chart=chart.__name__),
                )
        elif name in ("name", "id"):
            warn_clash(
                chart,
                _(
                    "The attribute {key!r} in the body of {chart} has no effect: the library sets "
                    "it from the class name. Rename it."
                ).format(key=name, chart=chart.__name__),
            )


def _hides_attribute(chart: "StateMachineMetaclass", name: str) -> bool:
    """Whether a state set as ``name`` on the class would hide anything but a step."""
    is_step = name in vars(StateMachineMetaclass) and name not in LIBRARY_NAMES
    if is_step:
        return any(name in vars(base) for base in chart.__mro__)
    return hasattr(chart, name)


def _is_inherited(chart: "StateMachineMetaclass", state: State) -> bool:
    return any(
        vars(base).get("states_map", {}).get(state.value) is state for base in chart.__mro__[1:]
    )


def _check_reserved_name(
    chart: "StateMachineMetaclass", declarations: "Sequence[Declaration]", reserved: str
) -> None:
    names = {d.name for d in declarations}
    if reserved in names.union(chart._events, (s.id for s in iterate_states(chart.states))):
        raise InvalidDefinition(
            _("The name '{}' is reserved. Rename it in '{}'.").format(reserved, chart.__name__)
        )


def _check_rebound_names(chart: "StateMachineMetaclass", body: ClassBody) -> None:
    for state in iterate_states(chart.states):
        if state._unchecked_body:
            check_rebound_names(state._unchecked_body)
            state._unchecked_body = None
    check_rebound_names(body)


def _check_state_keys(
    chart: "StateMachineMetaclass", declarations: "Sequence[Declaration]"
) -> None:
    """Reject two states with one key, and transitions to states that no chart registered."""

    def place(state: State) -> str:
        return state.parent.id if state.parent else chart.__name__

    # A subclass may declare again a state it inherits, which leaves `chart.states`.
    own_states = (
        state
        for declared in declarations
        for state in declared.states.values()
        if not state.parent
    )
    top_level = {id(state): state for state in (*chart.states, *own_states)}
    by_value: dict[Any, State] = {}
    histories: dict[str, State] = {}
    for state in iterate_states(top_level.values()):
        state._is_registered = True
        if state.is_history:
            other = histories.setdefault(state.id, state)
            if other is not state:
                raise InvalidDefinition(
                    _(
                        "The history state '{}' is declared in both '{}' and '{}'. "
                        "Give each one its own id."
                    ).format(state.id, place(other), place(state))
                )
            continue
        other = by_value.setdefault(state.value, state)
        if other is not state:
            raise InvalidDefinition(
                _(
                    "The value {!r} identifies two states: '{}' in '{}' and '{}' in '{}'. "
                    "Give each state its own id or its own value."
                ).format(
                    state.value,
                    other.id or other.name,
                    place(other),
                    state.id or state.name,
                    place(state),
                )
            )

    for transition in (t for d in declarations for t in d.all_transitions):
        for target in transition.targets:
            if isinstance(target, State) and (target._is_registered or target.value in by_value):
                continue
            raise InvalidDefinition(
                _(
                    "The target of the {} is not a state of '{}'. "
                    "Assign it to a name in the class body."
                ).format(transition, chart.__name__)
            )


def _guards_that_are_events(chart: "StateMachineMetaclass") -> set[str]:
    names: set[str] = set()
    for state in iterate_states(chart.states):
        body = state.parent
        for transition in state.transitions:
            for spec in transition._specs:
                if spec.may_contain_boolean_expression:
                    names.update(
                        name
                        for name in names_in_boolean_expr(spec.attr_name)
                        if not (body and body._keeps_callback(name))
                    )
    return {name for name in names if isinstance(getattr(chart, name, None), Event)}


def _warn_guards_that_are_events(chart: "StateMachineMetaclass", bases: tuple[type]) -> None:
    inherited: set[str] = set()
    for base in bases:
        if isinstance(base, StateMachineMetaclass):
            inherited |= _guards_that_are_events(base)
    for name in sorted(_guards_that_are_events(chart) - inherited):
        warn_clash(
            chart,
            _(
                "The guard {name!r} of {chart} is also an event: evaluating the guard may send "
                "the event. Rename one of them."
            ).format(name=name, chart=chart.__name__),
        )


def chart_root(chart: "StateMachineMetaclass") -> State:
    """The compound state whose body is the chart's class body.

    Its id is reserved, so it never equals a user state, and it is not part of the configuration.
    """
    return chart.__statechart__


class StateMachineMetaclass(type):
    """Metaclass for constructing StateMachine classes.

    The steps are called as ``type(cls).step(cls)``: a lookup through the class would find a
    state, event or method of the user with the same name first.
    """

    @classmethod
    def __prepare__(  # type: ignore[override]
        mcs, classname: str, bases: "tuple[type, ...]", /, **kwargs: Any
    ) -> ClassBody:
        return ClassBody(classname, bases)

    validate_disconnected_states: bool = True
    """If `True`, the state machine will validate that there are no unreachable states."""

    validate_trap_states: bool = True
    """If ``True``, non-final states without outgoing transitions raise ``InvalidDefinition``."""

    validate_final_reachability: bool = True
    """If ``True`` and final states exist, non-final states without a path to any final
    state raise ``InvalidDefinition``."""

    def __new__(mcs, name: str, bases: tuple[type], attrs: dict[str, Any], /, **kwargs: Any):
        clashes = read_declarations({k: v for k, v in attrs.items() if k in LIBRARY_NAMES})
        kept = {
            declared.name
            for declared in clashes
            for item in (*declared.events[:1], declared.states.get(declared.name))
            if item is not None and not may_replace(declared.name, item)
        }
        body = {k: v for k, v in attrs.items() if k not in kept}
        # `type.__new__` takes the module from the calling frame, which would be this one.
        caller = sys._getframe(1).f_globals.get("__name__")
        body.setdefault("__module__", caller or (bases[0].__module__ if bases else __name__))
        return super().__new__(mcs, name, bases, body, **kwargs)

    def __init__(
        cls,
        name: str,
        bases: tuple[type],
        attrs: dict[str, Any],
    ) -> None:
        super().__init__(name, bases, attrs)
        if _is_chart_root(attrs.get("__statechart__")):
            # `dataclass(slots=True)`, for one, builds the class again from its `__dict__`.
            attrs = {
                key: value
                for key, value in attrs.items()
                if key != "__statechart__" and not (key in ("name", "id") and type(value) is str)
            }
        body = attrs if isinstance(attrs, ClassBody) else ClassBody(name)
        if body is not attrs:
            body.update(attrs)
        registry.register(cls)
        cls.name = cls.__name__
        cls.id = cls.name.lower()
        cls.states: States = States()
        root = State(value=cls)._set_id("__statechart__")
        root.states = cls.states  # type: ignore[assignment]
        cls.states_map: dict[Any, State] = {}
        """Map of ``state.value`` to the corresponding :ref:`state`."""

        cls._abstract = True
        cls._events: dict[str, Event] = {}
        cls._protected_attrs: set = set()
        cls._state_shortcuts: set[str] = set()
        """Ids of the states that a machine exposes as attributes."""
        cls._events_to_update: dict[Event, list[Event]] = {}
        cls._specs = CallbackSpecList()
        cls._specs.grouper(CallbackGroup.PREPARE).add(
            "prepare_event", priority=CallbackPriority.GENERIC, is_convention=True
        )
        type(cls)._warn_deprecated_attributes(bases, body)
        type(cls).add_inherited(cls, bases)
        type(cls).add_from_attributes(cls, body)
        on_transitions = _library_names_on_transitions(cls, body)
        for event in on_transitions:
            # `add_state` leaves the names on an inherited state to the library.
            if may_replace(event.id, event) and not isinstance(vars(cls).get(event.id), Event):
                type(cls).add_event(cls, event)
        type(cls)._collect_class_listeners(cls, body, bases)
        type(cls)._update_event_references(cls)
        declarations = body.declarations
        _check_reserved_name(cls, declarations, root.id)
        cls.__statechart__ = root
        _check_rebound_names(cls, body)
        _warn_state_names(cls, declarations)
        _warn_event_names(cls, declarations, on_transitions)
        if not body.data:
            _warn_discarded_attributes(cls, declarations)

        if not cls.states:
            return

        _check_state_keys(cls, declarations)
        type(cls)._initials_by_document_order(cls, list(cls.states), root)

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

        type(cls)._check(cls)
        type(cls)._setup(cls)
        type(cls)._unpack_builders_callbacks(cls, body)
        if not body.data:
            _warn_guards_that_are_events(cls, bases)
        type(cls)._expand_docstring(cls)

    @staticmethod
    def _warn_deprecated_attributes(bases: tuple[type], attrs: dict[str, Any]) -> None:
        is_subclass = any(isinstance(base, StateMachineMetaclass) for base in bases)
        if is_subclass and "enable_self_transition_entries" in attrs:
            warnings.warn(
                "`enable_self_transition_entries` is deprecated and has no effect since 3.3.0. "
                "Use `internal=True` for a self-transition that skips exit and entry actions.",
                DeprecationWarning,
                stacklevel=3,
            )

    _STATECHART_RE = re.compile(r"\{statechart:(\w+)\}")

    def _expand_docstring(cls) -> None:
        """Replace ``{statechart:FORMAT}`` placeholders in the class docstring."""
        doc = cls.__doc__
        if not doc or not type(cls)._STATECHART_RE.search(doc):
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

        cls.__doc__ = type(cls)._STATECHART_RE.sub(_replace, doc)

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
                type(cls)._initials_by_document_order(cls, s.states, s, order)
            if s.initial:
                initials.append(s)

        if not initials:
            initials = [s for s in states if not s.is_history][:1]
            for initial in initials:
                initial._initial = True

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
        """Bind on the chart each callback name that a single nested body declares.

        A name that is already taken stays in the bodies that declare it, where only the
        states inside find it.
        """
        declared: dict[str, list[tuple[State, Any]]] = {}
        taken: set[str] = set()
        for state in iterate_states(cls.states):
            taken.update(state._scoped_callbacks, {state.id})
            for name, func in state._callbacks.items():
                declared.setdefault(name, []).append((state, func))
            state._callbacks = {}

        library = [base for base in cls.__mro__ if isinstance(base, StateMachineMetaclass)][-1]
        on_instances = {*dir(library), *LIBRARY_NAMES} - CLASS_ONLY_NAMES if declared else set()
        for name, owners in declared.items():
            func = owners[0][1]
            existing = cls.__dict__.get(name)
            rivals = [other for _state, other in owners] + ([] if existing is None else [existing])
            if name not in taken | on_instances and all(_same_callable(func, r) for r in rivals):
                setattr(cls, name, func)
                continue
            if name == "prepare_event":
                bodies = [state.id for state, _func in owners] + (
                    [cls.__name__] if existing else []
                )
                raise InvalidDefinition(
                    _(
                        "Callback 'prepare_event' is declared in more than one body: {}. "
                        "It runs for every event of the chart, so declare it only once."
                    ).format(", ".join(bodies))
                )
            for state, func in owners:
                state._scoped_callbacks[name] = func
                if name in on_instances:
                    warn_clash(
                        cls,
                        kept_message(
                            _("The function {!r} in the body of {!r}").format(name, state.id),
                            name,
                            _("Only the states inside {!r} find it by name.").format(state.id),
                            owner=cls.__name__,
                        ),
                    )

    def _check(cls):
        has_states = bool(cls.states)
        cls._abstract = not has_states

        # do not validate the base abstract classes
        if cls._abstract:  # pragma: no cover
            return

        type(cls)._check_initial_state(cls)
        type(cls)._check_final_states(cls)
        type(cls)._check_disconnected_state(cls)
        type(cls)._check_trap_states(cls)
        type(cls)._check_reachable_final_states(cls)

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
            visited._add_convention_callbacks()

        cls._protected_attrs = {
            "__statechart__",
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
        } | ({s.id for s in cls.states} & cls._state_shortcuts)

    def _collect_class_listeners(cls, attrs: dict[str, Any], bases: tuple[type]):
        """Collect class-level listener declarations from attrs and MRO.

        Listeners declared on parent classes are prepended (MRO order),
        unless the child sets ``listeners_inherit = False``.
        """
        # An event or state named `listeners` is not a declaration of listeners.
        attrs = {d.name: d.value for d in read_declarations(attrs) if not (d.states or d.events)}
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

    def add_inherited(cls, bases):
        for base in bases:
            for state in getattr(base, "states", []):
                type(cls).add_state(cls, state.id, state)

            events = getattr(base, "_events", {})
            for event in events.values():
                inherited = Event(id=event.id, name=event.name)
                inherited._id_is_data = not isinstance(getattr(base, event.id, None), Event)
                type(cls).add_event(cls, event=inherited)

    def add_from_attributes(cls, attrs):
        for declared in read_declarations(attrs):
            for state_id, state in declared.states.items():
                type(cls).add_state(cls, state_id, state)

            if declared.callback_name:
                # The event takes the name of the function it decorates, which stays
                # reachable under the unique name the callback machinery looks up.
                setattr(cls, declared.callback_name, declared.value)

            old_event = declared.value if isinstance(declared.value, Event) else None
            for event in declared.events:
                if declared.transitions:
                    event._transitions = declared.transitions
                type(cls).add_event(cls, event=event, old_event=old_event)
            # Ensure the event is accessible by the Python attribute name
            if old_event is not None and declared.name not in declared.events:
                if has_shortcut(cls, declared.name, event):
                    setattr(cls, declared.name, event)

    def add_state(cls, id, state: State):
        state._set_id(id)
        cls.states_map[state.value] = state
        if has_shortcut(cls, id, state):
            cls._state_shortcuts.add(id)
        if not state.parent:
            cls.states.append(state)
            if id in cls._state_shortcuts and not _hides_attribute(cls, id):
                setattr(cls, id, state)

        # also register all events associated directly with transitions
        for event in state.transitions.unique_events:
            if event.id in LIBRARY_NAMES and _is_inherited(cls, state):
                # A sibling class may have added it. The names of the base come from its events.
                event = event._as_data()
            type(cls).add_event(cls, event)

        for substate in state.states:
            type(cls).add_state(cls, substate.id, substate)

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

        is_new = event not in cls._events
        if is_new:
            cls._events[event.id] = event
        elif event.id in LIBRARY_NAMES:
            # A class body may ask for a name that an inherited or document event left alone.
            bound = vars(cls).get(event.id)
            is_new = not (isinstance(bound, Event) and bound._has_real_id)
        if is_new and has_shortcut(cls, event.id, event):
            setattr(cls, event.id, cls._events[event.id])

        if old_event is not None:
            cls._events_to_update.setdefault(old_event, []).append(event)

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
        return list(self._events.values())
