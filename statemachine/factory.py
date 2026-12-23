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
from .class_body import declared_transitions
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
from .transition import Transition


def _same_callable(func: Any, other: Any) -> bool:
    return type(func) is type(other) and func == other


def _is_chart_root(value: Any) -> bool:
    return isinstance(value, State) and isinstance(value.value, StateMachineMetaclass)


def _warn_deprecated_attributes(bases: tuple[type], attrs: dict[str, Any]) -> None:
    is_subclass = any(isinstance(base, StateMachineMetaclass) for base in bases)
    if is_subclass and "enable_self_transition_entries" in attrs:
        warnings.warn(
            "`enable_self_transition_entries` is deprecated and has no effect since 3.3.0. "
            "Use `internal=True` for a self-transition that skips exit and entry actions.",
            DeprecationWarning,
            stacklevel=3,
        )


def _collect_class_listeners(
    chart: "StateMachineMetaclass", declarations: "Iterable[Declaration]", bases: tuple[type]
):
    """Collect class-level listener declarations from the class body and MRO.

    Listeners declared on parent classes are prepended (MRO order),
    unless the child sets ``listeners_inherit = False``.
    """
    body = {d.name: d.value for d in declarations if not (d.states or d.events)}
    class_listeners: list[Any] = []
    if body.get("listeners_inherit", True):
        for base in reversed(bases):
            class_listeners.extend(getattr(base, "_class_listeners", []))
    for entry in body.get("listeners", []):
        if entry is None or isinstance(entry, (str, int, float, bool)):
            raise InvalidDefinition(
                _(
                    "Invalid entry in 'listeners': {!r}. "
                    "Expected a class, callable, or listener instance."
                ).format(entry)
            )
        class_listeners.append(entry)
    chart._class_listeners = class_listeners


def _add_inherited(chart: "StateMachineMetaclass", bases: "tuple[type, ...]") -> None:
    for base in bases:
        for state in getattr(base, "states", []):
            _add_state(chart, state.id, state, events_are_data=True)

        for event in getattr(base, "_events", {}).values():
            has_attribute = isinstance(getattr(base, event.id, None), Event)
            _add_event(chart, Event(id=event.id, name=event.name), id_is_data=not has_attribute)


def _add_transitions_to_inherited(chart: "StateMachineMetaclass") -> "list[Transition]":
    """Register the events of the transitions that this class body adds to inherited states.

    Must run before the states of the class body are added.
    """
    added = [
        transition
        for state in iterate_states(chart.states)
        for transition in state.transitions
        if not transition._is_registered
    ]
    for transition in added:
        # Set here because a class that is rejected leaves the transition on the shared state.
        transition._is_registered = True
        for event in transition.events:
            _add_event(chart, event)
    return added


def _add_declarations(
    chart: "StateMachineMetaclass", declarations: "Iterable[Declaration]", are_data: bool = False
) -> None:
    for declared in declarations:
        for state_id, state in declared.states.items():
            _add_state(chart, state_id, state, events_are_data=are_data)

        if declared.callback_name:
            # The event takes the name of the function it decorates, which stays
            # reachable under the unique name the callback machinery looks up.
            setattr(chart, declared.callback_name, declared.value)

        old_event = declared.value if isinstance(declared.value, Event) else None
        for event in declared.events:
            if declared.transitions:
                event._transitions = declared.transitions
            _add_event(chart, event, old_event=old_event, id_is_data=are_data)
        # Ensure the event is accessible by the Python attribute name
        if old_event is not None and declared.name not in declared.events:
            event = declared.events[-1]
            if has_shortcut(chart, declared.name, event, id_is_data=are_data):
                setattr(chart, declared.name, event)


def _add_state(
    chart: "StateMachineMetaclass", id: str, state: State, events_are_data: bool = False
) -> None:
    state._set_id(id)
    chart.states_map[state.value] = state
    if has_shortcut(chart, id, state, id_is_data=state._id_is_data):
        chart._state_shortcuts.add(id)
    if not state.parent:
        chart.states.append(state)
        if id in chart._state_shortcuts and not hasattr(chart, id):
            setattr(chart, id, state)

    # also register all events associated directly with transitions
    for event in state.transitions.unique_events:
        _add_event(chart, event, id_is_data=events_are_data)

    for substate in state.states:
        _add_state(chart, substate.id, substate, events_are_data=events_are_data)


def _add_event(
    chart: "StateMachineMetaclass",
    event: Event,
    old_event: "Event | None" = None,
    id_is_data: bool = False,
) -> None:
    if not event._has_real_id:
        chart._events_to_update.setdefault(event, [])
        return

    transitions = event._transitions
    if transitions is not None:
        transitions._on_event_defined(event=event, states=list(chart.states))

    is_new = event not in chart._events
    if is_new:
        chart._events[event.id] = event
    # A class body may ask for a library name that an event inherited from a document left alone.
    if (is_new or event.id in LIBRARY_NAMES) and has_shortcut(
        chart, event.id, event, id_is_data=id_is_data
    ):
        setattr(chart, event.id, chart._events[event.id])

    if old_event is not None:
        chart._events_to_update.setdefault(old_event, []).append(event)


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
            warn_clash(kept_message(subject, name, hint, repr(compound.id), attribute))
        if name in LIBRARY_NAMES:
            if name in chart._state_shortcuts:
                warn_clash(replaced_message(subject, name))
            else:
                warn_clash(kept_message(subject, name, hint, chart.__name__))


def _warn_event_names(
    chart: "StateMachineMetaclass",
    declarations: "Sequence[Declaration]",
    added_to_inherited: "Sequence[Transition]",
) -> None:
    ids: dict[str, str] = {}
    if not LIBRARY_NAMES.isdisjoint(chart._events):
        for transition in (*added_to_inherited, *declared_transitions(declarations)):
            ids.update((event.id, event.id) for event in transition.events)
    for declared in declarations:
        for event in declared.events:
            ids[declared.name] = ids[event.id] = event.id
    send_is_an_event = isinstance(getattr_static(chart, "send", None), Event)
    for name, event_id in ids.items():
        if name not in LIBRARY_NAMES:
            continue
        subject = _("Event {!r} of {}").format(name, chart.__name__)
        if isinstance(getattr_static(chart, name, None), Event):
            warn_clash(replaced_message(subject, name))
        else:
            hint = _("Use sm.send({!r}).").format(event_id)
            if send_is_an_event:
                hint = _("Rename the event 'send' to reach it by id.")
            warn_clash(kept_message(subject, name, hint, chart.__name__))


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
                    _(
                        "The method {name!r} of {chart} is discarded because {name!r} is an "
                        "event. To run it when the event fires, name it on_{name}."
                    ).format(name=name, chart=chart.__name__)
                )
        elif name in ("name", "id"):
            warn_clash(
                _(
                    "The attribute {key!r} in the body of {chart} has no effect: the library sets "
                    "it from the class name. Rename it."
                ).format(key=name, chart=chart.__name__)
            )


def _check_reserved_name(
    chart: "StateMachineMetaclass", declarations: "Sequence[Declaration]", reserved: str
) -> None:
    names = {d.name for d in declarations}
    if reserved in names.union(chart._events, (s.id for s in iterate_states(chart.states))):
        raise InvalidDefinition(
            _("The name '{}' is reserved. Rename it in '{}'.").format(reserved, chart.__name__)
        )


def _check_rebound_names(chart: "StateMachineMetaclass", attrs: dict[str, Any]) -> None:
    for state in iterate_states(chart.states):
        if state._unchecked_body:
            check_rebound_names(state._unchecked_body)
            state._unchecked_body = None
    if isinstance(attrs, ClassBody):
        check_rebound_names(attrs)


def _update_event_references(chart: "StateMachineMetaclass"):
    for old_event, new_events in chart._events_to_update.items():
        for state in chart.states:
            for transition in state.transitions:
                if old_event in transition._events:
                    if not new_events:
                        raise InvalidDefinition(
                            _("An event in the '{}' has no id.").format(transition)
                        )
                    transition.events._replace(old_event, new_events)

    chart._events_to_update = {}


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
        for transition in state.transitions:
            transition._is_registered = True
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

    for transition in declared_transitions(declarations):
        for target in transition.targets:
            if isinstance(target, State) and (target._is_registered or target.value in by_value):
                continue
            raise InvalidDefinition(
                _(
                    "The target of the {} is not a state of '{}'. "
                    "Assign it to a name in the class body."
                ).format(transition, chart.__name__)
            )


def _initials_by_document_order(parent: State, order: int = 1):
    """Set initial state by document order if no explicit initial state is set"""
    for s in parent.states:
        s.document_order = order
        order += 1
        if s.states:
            _initials_by_document_order(s, order)

    initials = [s for s in parent.states if s.initial] or [
        s for s in parent.states if not s.is_history
    ][:1]
    for initial in initials:
        initial._initial = True

    # If parent already has a multi-target initial transition (e.g., from SCXML initial
    # attribute targeting multiple parallel regions), don't create default initial transitions.
    if any(t for t in parent.transitions if t.initial and len(t.targets) > 1):
        return

    for initial in initials:
        if not any(t for t in parent.transitions if t.initial and t.target == initial):
            parent.to(initial, initial=True)

    if not parent.parallel:
        return

    for state in parent.states:
        state._initial = True
        if not any(t for t in parent.transitions if t.initial and t.target == state):
            parent.to(state, initial=True)  # pragma: no cover


def _single_initial_state(chart: "StateMachineMetaclass") -> State:
    initials: list[State] = [s for s in chart.states if s.initial]
    if len(initials) != 1 and all(s.parallel for s in chart.states):
        raise InvalidDefinition(
            _(
                "There should be one and only one initial state. You currently have these: {!r}"
            ).format([s.id for s in initials])
        )
    if len(initials) != 1:
        raise InvalidDefinition(
            _(
                "There should be one and only one initial state. Your currently have these: {0}"
            ).format(", ".join(s.id for s in initials))
        )
    return initials[0]


def _check(chart: "StateMachineMetaclass"):
    _check_final_states(chart)
    _check_disconnected_state(chart)
    _check_trap_states(chart)
    _check_reachable_final_states(chart)


def _check_final_states(chart: "StateMachineMetaclass"):
    final_state_with_invalid_transitions = [
        state for state in chart.final_states if state.transitions
    ]

    if final_state_with_invalid_transitions:
        raise InvalidDefinition(
            _("Cannot declare transitions from final state. Invalid state(s): {}").format(
                [s.id for s in final_state_with_invalid_transitions]
            )
        )


def _check_trap_states(chart: "StateMachineMetaclass"):
    if not chart.validate_trap_states:
        return
    trap_states = [s for s in chart.states if not s.final and not s.transitions]
    if trap_states:
        raise InvalidDefinition(
            _(
                "All non-final states should have at least one outgoing transition. "
                "These states have no outgoing transition: {!r}"
            ).format([s.id for s in trap_states])
        )


def _check_reachable_final_states(chart: "StateMachineMetaclass"):
    if not chart.validate_final_reachability:
        return
    if not any(s.final for s in chart.states):
        return  # No need to check final reachability
    disconnected_states = list(states_without_path_to_final_states(chart.states))
    if disconnected_states:
        raise InvalidDefinition(
            _(
                "All non-final states should have at least one path to a final state. "
                "These states have no path to a final state: {!r}"
            ).format([s.id for s in disconnected_states])
        )


def _check_disconnected_state(chart: "StateMachineMetaclass"):
    if not chart.validate_disconnected_states:
        return
    assert chart.initial_state
    states = disconnected_states(chart.initial_state, set(chart.states_map.values()))
    if states:
        raise InvalidDefinition(
            _(
                "There are unreachable states. "
                "The statemachine graph should have a single component. "
                "Disconnected states: {}"
            ).format([s.id for s in states])
        )


def _setup(chart: "StateMachineMetaclass"):
    for visited in iterate_states_and_transitions(chart.states):
        visited._add_convention_callbacks()

    chart._protected_attrs = {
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
    } | ({s.id for s in chart.states} & chart._state_shortcuts)


def _share_callbacks(chart: "StateMachineMetaclass") -> None:
    """Bind on the chart each callback name that a single nested body declares.

    A name that is already taken stays in the bodies that declare it, where only the
    states inside find it.
    """
    declared: dict[str, list[tuple[State, Any]]] = {}
    taken: set[str] = set()
    for state in iterate_states(chart.states):
        taken.update(state._scoped_callbacks, {state.id})
        for name, func in state._callbacks.items():
            declared.setdefault(name, []).append((state, func))
        state._callbacks = {}

    library = [base for base in chart.__mro__ if isinstance(base, StateMachineMetaclass)][-1]
    on_instances = {*dir(library), *LIBRARY_NAMES} - CLASS_ONLY_NAMES if declared else set()
    for name, owners in declared.items():
        func = owners[0][1]
        existing = chart.__dict__.get(name)
        rivals = [other for _state, other in owners] + ([] if existing is None else [existing])
        if name not in taken | on_instances and all(_same_callable(func, r) for r in rivals):
            setattr(chart, name, func)
            continue
        if name == "prepare_event":
            bodies = [state.id for state, _func in owners] + ([chart.__name__] if existing else [])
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
                    kept_message(
                        _("The function {!r} in the body of {!r}").format(name, state.id),
                        name,
                        _("Only the states inside {!r} find it by name.").format(state.id),
                        owner=chart.__name__,
                    )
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
            _(
                "The guard {name!r} of {chart} is also an event: evaluating the guard may send "
                "the event. Rename one of them."
            ).format(name=name, chart=chart.__name__)
        )


_STATECHART_RE = re.compile(r"\{statechart:(\w+)\}")


def _expand_docstring(chart: "StateMachineMetaclass") -> None:
    """Replace ``{statechart:FORMAT}`` placeholders in the class docstring."""
    doc = chart.__doc__
    if not doc or not _STATECHART_RE.search(doc):
        return

    from .contrib.diagram.formatter import formatter

    def _replace(match: "re.Match[str]") -> str:
        fmt = match.group(1)
        rendered = formatter.render(chart, fmt)  # type: ignore[arg-type]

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

    chart.__doc__ = _STATECHART_RE.sub(_replace, doc)


def chart_root(chart: "StateMachineMetaclass") -> State:
    """The compound state whose body is the chart's class body.

    Its id is reserved, so it never equals a user state, and it is not part of the configuration.
    """
    return chart.__statechart__


class StateMachineMetaclass(type):
    "Metaclass for constructing StateMachine classes"

    @classmethod
    def __prepare__(  # type: ignore[override]
        mcs, classname: str, bases: "tuple[type, ...]", /, **kwargs: Any
    ) -> ClassBody:
        return ClassBody(classname)

    validate_disconnected_states: bool = True
    """If `True`, the state machine will validate that there are no unreachable states."""

    validate_trap_states: bool = True
    """If ``True``, non-final states without outgoing transitions raise ``InvalidDefinition``."""

    validate_final_reachability: bool = True
    """If ``True`` and final states exist, non-final states without a path to any final
    state raise ``InvalidDefinition``."""

    def __new__(mcs, name: str, bases: tuple[type], attrs: dict[str, Any], /, **kwargs: Any):
        clashes = read_declarations((k, v) for k, v in attrs.items() if k in LIBRARY_NAMES)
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

    def __init__(cls, name: str, bases: tuple[type], attrs: dict[str, Any]) -> None:
        super().__init__(name, bases, attrs)
        if _is_chart_root(attrs.get("__statechart__")):
            # `dataclass(slots=True)`, for one, builds the class again from its `__dict__`.
            attrs = {
                key: value
                for key, value in attrs.items()
                if key != "__statechart__" and not (key in ("name", "id") and type(value) is str)
            }
        declarations = read_declarations(attrs.items())
        data = attrs.data if isinstance(attrs, ClassBody) else ()
        data_declarations = [d for entries in data for d in read_declarations(entries.items())]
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
        cls._class_listeners: list[Any] = []
        cls._specs = CallbackSpecList()
        cls._specs.grouper(CallbackGroup.PREPARE).add(
            "prepare_event", priority=CallbackPriority.GENERIC, is_convention=True
        )
        _warn_deprecated_attributes(bases, attrs)
        _add_inherited(cls, bases)
        added_to_inherited = _add_transitions_to_inherited(cls)
        _add_declarations(cls, declarations)
        _add_declarations(cls, data_declarations, are_data=True)
        _collect_class_listeners(cls, declarations, bases)
        _update_event_references(cls)
        _check_reserved_name(cls, declarations, root.id)
        cls.__statechart__ = root
        _check_rebound_names(cls, attrs)
        _warn_state_names(cls, declarations)
        _warn_event_names(cls, declarations, added_to_inherited)
        if not data:
            _warn_discarded_attributes(cls, declarations)

        if not cls.states:
            return

        _check_state_keys(cls, [*declarations, *data_declarations])
        cls._abstract = False
        _initials_by_document_order(root)
        cls.initial_state = _single_initial_state(cls)
        cls.final_states: list[State] = [state for state in cls.states if state.final]

        _check(cls)
        _setup(cls)
        _share_callbacks(cls)
        if not data:
            _warn_guards_that_are_events(cls, bases)
        _expand_docstring(cls)

    def add_inherited(cls, bases):
        _add_inherited(cls, bases)

    def add_from_attributes(cls, attrs):
        _add_declarations(cls, read_declarations(attrs.items()))

    def add_state(cls, id, state: State):
        _add_state(cls, id, state)

    def add_event(cls, event: Event, old_event: "Event | None" = None):
        _add_event(cls, event, old_event)

    def __format__(cls, fmt: str) -> str:
        from .contrib.diagram.formatter import formatter

        return formatter.render(cls, fmt)  # type: ignore[arg-type]

    @property
    def events(self):
        return list(self._events.values())
