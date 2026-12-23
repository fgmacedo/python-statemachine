import re
import warnings
from collections.abc import Sequence
from inspect import signature
from types import FunctionType
from typing import Any

from . import registry
from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpecList
from .callbacks import SpecReference
from .callbacks import is_unbounded_reference
from .event import Event
from .exceptions import InvalidDefinition
from .exceptions import NameClashWarning
from .graph import disconnected_states
from .graph import iterate_states
from .graph import iterate_states_and_transitions
from .graph import states_without_path_to_final_states
from .i18n import _
from .library_names import LIBRARY_NAMES
from .library_names import REPLACEABLE_BY_EVENT
from .library_names import REPLACEABLE_BY_STATE
from .library_names import apply_name_policy
from .spec_parser import names_in_boolean_expr
from .state import ClassBody
from .state import State
from .state import check_rebound_names
from .state import declared_events
from .state import declared_states
from .state import decorated_name
from .states import States


def _same_callable(func: Any, other: Any) -> bool:
    return type(func) is type(other) and func == other


def _can_store_apart(existing: Any, owners: list[tuple[State, Any]]) -> bool:
    """Only callbacks held by object can move to a key of their own: a name is still
    reachable through ``self.<name>``, so it must not lose a plain method or attribute."""
    return all(is_unbounded_reference(func) for _, func in owners) and (
        existing is None or isinstance(existing, Event) or is_unbounded_reference(existing)
    )


def _is_chart_root(value: Any) -> bool:
    return isinstance(value, State) and isinstance(value.value, StateMachineMetaclass)


def _without_yielded_names(attrs: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in attrs.items() if not _yields_to_library(k, v)}


def _names_of_events(
    chart: "StateMachineMetaclass", attrs: dict[str, Any], inherited: set[str]
) -> dict[str, Event]:
    """The events a class body declares, by id and by the attribute they are assigned to."""
    names = {id: event for id, event in chart._events.items() if id not in inherited}
    for key, value in attrs.items():
        for event in declared_events(key, value)[0]:
            names[key] = names[event.id] = chart._events[event.id]
    return names


def _yields_to_library(key: str, value: Any) -> bool:
    if key not in LIBRARY_NAMES:
        return False
    if isinstance(value, State):
        return key not in REPLACEABLE_BY_STATE
    return key not in REPLACEABLE_BY_EVENT and bool(declared_events(key, value)[0])


_BUILD_CALLS: "dict[str, tuple[int, tuple[str, ...]]]" = {
    "_all_specs": (0, ()),
    "_check": (0, ()),
    "_check_disconnected_state": (0, ()),
    "_check_final_states": (0, ()),
    "_check_reachable_final_states": (0, ()),
    "_check_trap_states": (0, ()),
    "_collect_class_listeners": (2, ()),
    "_expand_docstring": (0, ()),
    "_initials_by_document_order": (1, ()),
    "_names_resolved_by_name": (0, ()),
    "_nested_callbacks": (0, ()),
    "_setup": (0, ()),
    "_single_initial_state": (0, ()),
    "_unpack_builders_callbacks": (1, ()),
    "_update_event_references": (0, ()),
    "_update_lookup_names": (2, ()),
    "_warn_deprecated_attributes": (2, ()),
    "add_event": (1, ("old_event",)),
    "add_inherited": (1, ()),
}
"""Methods the metaclass calls to build a chart with states, by name, with the number of
positional arguments and the keyword arguments of the call."""

_REGISTERS_STATES = frozenset({"add_from_attributes", "add_state"})
"""Methods the metaclass calls to register states: a chart that replaces one has no states."""


def _declares_events(declarations: "Sequence[dict[str, Any]]") -> bool:
    return any(
        declared_events(key, value)[0]
        or any(s.transitions.unique_events for s in iterate_states(declared_states(key, value)))
        for declared in declarations
        for key, value in declared.items()
    )


def _reject_overridden_build_methods(
    chart: "StateMachineMetaclass", bases: tuple[type], declarations: "Sequence[dict[str, Any]]"
) -> None:
    """A method looked up on the class hides the metaclass method, and is called unbound.

    One whose signature takes the call the metaclass makes is a deliberate override.
    """
    inherits_states = any(getattr(base, "states", None) for base in bases)
    if not inherits_states and not any(
        any(True for _state in declared_states(key, value))
        for declared in declarations
        for key, value in declared.items()
    ):
        return
    called = {*_BUILD_CALLS, *_REGISTERS_STATES}
    if inherits_states:
        called.remove("add_from_attributes")
    if not any(getattr(base, "_events", None) for base in bases) and not _declares_events(
        declarations
    ):
        called.remove("add_event")
    for name in sorted(called):
        func = next((vars(cls)[name] for cls in chart.__mro__ if name in vars(cls)), None)
        if not isinstance(func, FunctionType):
            continue
        if name in _BUILD_CALLS:
            positional, keywords = _BUILD_CALLS[name]
            try:
                signature(func).bind(*[None] * positional, **dict.fromkeys(keywords))
                continue
            except TypeError:
                pass
        raise InvalidDefinition(
            _(
                "The method {name!r} of {chart} has the name of a method the library calls on "
                "the class to build the chart. Rename it."
            ).format(name=name, chart=chart.__name__)
        )


def _warn_overwritten_attributes(chart: "StateMachineMetaclass", attrs: dict[str, Any]) -> None:
    for key in ("name", "id"):
        if key not in attrs or list(declared_states(key, attrs[key])):
            continue
        if declared_events(key, attrs[key])[0]:
            continue
        warnings.warn(
            _(
                "The attribute {key!r} in the body of {chart} has no effect: the library sets it "
                "from the class name. Rename it."
            ).format(key=key, chart=chart.__name__),
            NameClashWarning,
            stacklevel=3,
        )


def _warn_discarded_methods(chart: "StateMachineMetaclass", attrs: dict[str, Any]) -> None:
    for key, value in attrs.items():
        is_method = callable(value) and not isinstance(value, State)
        if not is_method or key not in chart._events or declared_events(key, value)[0]:
            continue
        if vars(chart)[key] is not value:
            warnings.warn(
                _(
                    "The method {name!r} of {chart} is discarded because {name!r} is an event. "
                    "To run it when the event fires, name it on_{name}."
                ).format(name=key, chart=chart.__name__),
                NameClashWarning,
                stacklevel=3,
            )


def _check_rebound_names(chart: "StateMachineMetaclass", attrs: dict[str, Any]) -> None:
    for state in iterate_states(chart.states):
        if state._unchecked_body:
            check_rebound_names(state._unchecked_body)
            state._unchecked_body = None
    if isinstance(attrs, ClassBody):
        check_rebound_names(attrs)


def _guards_that_are_events(chart: "StateMachineMetaclass") -> set[str]:
    names: set[str] = set()
    for specs in chart._all_specs():
        for spec in specs:
            if spec.may_contain_boolean_expression:
                names.update(names_in_boolean_expr(spec.attr_name))
    return {name for name in names if isinstance(getattr(chart, name, None), Event)}


def _warn_guards_that_are_events(chart: "StateMachineMetaclass", bases: tuple[type]) -> None:
    inherited: set[str] = set()
    for base in bases:
        if isinstance(base, StateMachineMetaclass):
            inherited |= _guards_that_are_events(base)
    for name in sorted(_guards_that_are_events(chart) - inherited):
        warnings.warn(
            _(
                "The guard {name!r} of {chart} is also an event: evaluating the guard may send "
                "the event. Rename one of them."
            ).format(name=name, chart=chart.__name__),
            NameClashWarning,
            stacklevel=3,
        )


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

    def __new__(
        mcs,
        name: str,
        bases: tuple[type],
        attrs: dict[str, Any],
        data: "Sequence[dict[str, Any]]" = (),
    ):
        # On the class, these would answer for the methods that build it.
        return super().__new__(mcs, name, bases, _without_yielded_names(attrs))

    def __init__(
        cls,
        name: str,
        bases: tuple[type],
        attrs: dict[str, Any],
        data: "Sequence[dict[str, Any]]" = (),
    ) -> None:
        """
        Args:
            data: States and events whose ids come from a document, by id. They never warn
                about an id, and never replace a library attribute.
        """
        super().__init__(name, bases, attrs)
        registry.register(cls)
        cls.name = cls.__name__
        cls.id = cls.name.lower()
        cls.states: States = States()
        root = State(value=cls)._set_id("__statechart__")
        root.states = cls.states  # type: ignore[assignment]
        if _is_chart_root(attrs.get(root.id)):
            # `dataclass(slots=True)`, for one, builds the class again from its `__dict__`.
            attrs = {key: value for key, value in attrs.items() if key != root.id}
        cls.states_map: dict[Any, State] = {}
        """Map of ``state.value`` to the corresponding :ref:`state`."""

        cls._abstract = True
        cls._events: dict[str, Event] = {}
        cls._protected_attrs: set = set()
        cls._events_to_update: dict[Event, list[Event]] = {}
        cls._specs = CallbackSpecList()
        cls._specs.grouper(CallbackGroup.PREPARE).add(
            "prepare_event", priority=CallbackPriority.GENERIC, is_convention=True
        )
        _reject_overridden_build_methods(cls, bases, (attrs, *data))
        cls._warn_deprecated_attributes(bases, attrs)
        cls.add_inherited(bases)
        inherited_states, inherited_events = dict(cls.states_map), set(cls._events)
        cls.add_from_attributes(attrs)
        apply_name_policy(
            cls,
            states=[s for v, s in cls.states_map.items() if inherited_states.get(v) is not s],
            events=_names_of_events(cls, attrs, inherited_events),
        )
        if not data:
            _warn_overwritten_attributes(cls, attrs)
            _warn_discarded_methods(cls, attrs)
        for declarations in data:
            cls.add_from_attributes(declarations)
        cls._collect_class_listeners(_without_yielded_names(attrs), bases)
        cls._update_event_references()
        declared = {*attrs, *cls._events, *(s.id for s in iterate_states(cls.states))}
        if root.id in declared:
            raise InvalidDefinition(
                _("The name '{}' is reserved. Rename it in '{}'.").format(root.id, name)
            )
        cls.__statechart__ = root
        _check_rebound_names(cls, attrs)

        if not cls.states:
            return

        cls._abstract = False
        cls._initials_by_document_order(root)
        cls.initial_state = cls._single_initial_state()
        cls.final_states: list[State] = [state for state in cls.states if state.final]

        cls._check()
        cls._setup()
        cls._unpack_builders_callbacks(attrs)
        if not data:
            _warn_guards_that_are_events(cls, bases)
        cls._expand_docstring()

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

    def _initials_by_document_order(cls, parent: State, order: int = 1):
        """Set initial state by document order if no explicit initial state is set"""
        for s in parent.states:
            s.document_order = order
            order += 1
            if s.states:
                cls._initials_by_document_order(s, order)

        first = [s for s in parent.states if not s.is_history][:1]
        initials = [s for s in parent.states if s.initial] or first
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
        cls._check_final_states()
        cls._check_disconnected_state()
        cls._check_trap_states()
        cls._check_reachable_final_states()

    def _single_initial_state(cls) -> State:
        initials: list[State] = [s for s in cls.states if s.initial]
        if len(initials) != 1 and all(s.parallel for s in cls.states):
            raise InvalidDefinition(
                _(
                    "There should be one and only one initial state. "
                    "You currently have these: {!r}"
                ).format([s.id for s in initials])
            )
        if len(initials) != 1:
            raise InvalidDefinition(
                _(
                    "There should be one and only one initial state. "
                    "Your currently have these: {0}"
                ).format(", ".join(s.id for s in initials))
            )
        return initials[0]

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
        } | {s.id for s in cls.states if s._has_shortcut}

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

    def add_inherited(cls, bases):
        for base in bases:
            for state in getattr(base, "states", []):
                cls.add_state(state.id, state)

            events = getattr(base, "_events", {})
            for event in events.values():
                cls.add_event(event=Event(id=event.id, name=event.name))
                if event.id in LIBRARY_NAMES and isinstance(getattr(base, event.id, None), Event):
                    setattr(cls, event.id, cls._events[event.id])

    def add_from_attributes(cls, attrs):
        for key, value in attrs.items():
            for state in declared_states(key, value):
                cls.add_state(state.id, state)

            attr_name = decorated_name(value)
            if attr_name:
                # The event takes the name of the function it decorates, which stays
                # reachable under the unique name the callback machinery looks up.
                setattr(cls, attr_name, value)

            events, transitions = declared_events(key, value)
            old_event = value if isinstance(value, Event) else None
            for event in events:
                if transitions:
                    event._transitions = transitions  # pyright: ignore[reportAttributeAccessIssue]
                cls.add_event(event, old_event=old_event)
            # Ensure the event is accessible by the Python attribute name
            if old_event is not None and key not in events and key not in LIBRARY_NAMES:
                setattr(cls, key, events[-1])

    def add_state(cls, id, state: State):
        state._set_id(id)
        cls.states_map[state.value] = state
        if not state.parent:
            cls.states.append(state)
            if id not in LIBRARY_NAMES and not hasattr(cls, id):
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
            cls._events[event.id] = event
            if event.id not in LIBRARY_NAMES:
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
        return list(self._events.values())
