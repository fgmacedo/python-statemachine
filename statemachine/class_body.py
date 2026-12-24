"""Reading of class bodies, the same for a statechart and for a compound state."""

from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from inspect import isfunction
from typing import TYPE_CHECKING
from typing import Any
from typing import NamedTuple
from weakref import ref

from .event import Event
from .event import _expand_event_id
from .exceptions import InvalidDefinition
from .graph import iterate_states
from .i18n import _
from .library_names import LIBRARY_NAMES
from .library_names import discarded_message
from .library_names import warn_clash
from .transition import Transition
from .transition_list import TransitionList

if TYPE_CHECKING:
    from .state import State


WRITTEN_BY_PYTHON = "__annotate_func__"
"""The only callable that the interpreter puts in a class body, since Python 3.14."""


def _declares_event(function: Any) -> bool:
    return bool(getattr(function, "is_event", False))


class ClassBody(dict):
    """Class namespace that remembers each value replaced by a second binding of its name."""

    def __init__(
        self,
        owner: str,
        nested: bool = False,
        data: "Sequence[dict[str, Any]]" = (),
    ) -> None:
        super().__init__()
        self.owner = owner
        self.nested = nested
        self.replaced: list[tuple[str, Any, Any]] = []
        """``(name, old value, new value)`` in binding order."""
        self.replaced_functions: "list[tuple[str, ref[Any], Any]]" = []
        """The functions replaced by anything but a plain function. The weak reference tells
        whether something else kept the function."""
        self.data = data
        """States and events whose ids come from a document, by id. They never warn about an id,
        and never replace a library attribute."""
        self._declarations: "list[Declaration] | None" = None
        self._read: list[tuple[str, Any]] = []
        """The entries that ``_declarations`` was read from."""

    def __setitem__(self, key: str, value: Any) -> None:
        old = self.get(key)
        if key in self and old is not value:
            if not isfunction(old):
                self.replaced.append((key, old, value))
            else:
                if _declares_event(old):
                    self.replaced.append((key, old, value))
                if not isfunction(value) or _declares_event(value):
                    self.replaced_functions.append((key, ref(old), value))
        super().__setitem__(key, value)

    @property
    def declarations(self) -> "list[Declaration]":
        """What the body declares, then what its document does. Read again only if it changed."""
        is_same = len(self) == len(self._read) and all(
            key == read_key and value is read_value
            for (key, value), (read_key, read_value) in zip(self.items(), self._read, strict=True)
        )
        if self._declarations is None or not is_same:
            self._read = list(self.items())
            self._declarations = _read_entries(self._read)
            for entries in self.data:
                self._declarations += _read_entries(entries.items())
        return self._declarations

    def unbound_events(self, bases: "Iterable[type]") -> set[str]:
        """The library names that only a document gives to events, here or in ``bases``."""
        names = {name for d in self.declarations[len(self) :] for name in d.event_names}
        names.update(*(getattr(base, "_unbound_events", ()) for base in bases))
        names &= LIBRARY_NAMES
        if names:
            names -= {n for n in names for b in bases if isinstance(getattr(b, n, None), Event)}
            inherited = {id(s) for b in bases for s in iterate_states(getattr(b, "states", ()))}
            for declared in self.declarations[: len(self)]:
                if inherited.isdisjoint(map(id, declared.states.values())):
                    names -= declared.event_names
        return names


class Declaration(NamedTuple):
    """What one entry of a class body declares."""

    name: str
    value: Any
    states: "dict[str, State]"
    """By the id each one takes, which is set when the state is added to its owner."""
    events: list[Event]
    transitions: TransitionList
    """The transitions that the events trigger."""
    callback_name: "str | None"
    """Unique name of a function that was added as a callback by decoration."""

    @property
    def all_transitions(self) -> "list[Transition]":
        """The transitions of the declared states, at any depth, and those assigned to the name."""
        states = iterate_states(self.states.values())
        return [*(t for state in states for t in state.transitions), *self.transitions]

    @property
    def event_names(self) -> set[str]:
        """The name, if it is one of an event, and the ids of the events on the transitions."""
        names = {event.id for t in self.all_transitions for event in t.events}
        if self.events:
            names.update((self.name, *(event.id for event in self.events)))
        return names

    @property
    def kind(self) -> str:
        if self.states:
            return "state"
        if self.events:
            return "event"
        if callable(self.value):
            return "function"
        return "other"


def name_events(declarations: "Sequence[Declaration]") -> None:
    """Give each `Event` declared without an id the ids of its names, in the transitions that
    received it as a parameter."""
    names: dict[Event, list[Event]] = {}
    for declared in declarations:
        if isinstance(declared.value, Event) and not declared.value._has_real_id:
            names.setdefault(declared.value, []).extend(declared.events)
    if not names:
        return
    for transition in (t for declared in declarations for t in declared.all_transitions):
        for event in [e for e in transition.events if e in names]:
            transition.events._replace(event, names[event])


def read_declarations(attrs: "Mapping[str, Any]") -> list[Declaration]:
    return attrs.declarations if isinstance(attrs, ClassBody) else _read_entries(attrs.items())


def _read_entries(entries: "Iterable[tuple[str, Any]]") -> list[Declaration]:
    # Lazy imports to avoid circular dependency (state.py and states.py import this module)
    from .state import State
    from .states import States

    declarations = []
    for name, value in entries:
        states: dict[str, State] = {}
        if isinstance(value, States):
            states = dict(value.items())
        elif isinstance(value, State):
            states = {name: value}

        callback_name = getattr(value, "attr_name", None)
        if not isinstance(callback_name, str):
            callback_name = None
        events, transitions = _read_events(name, value, bool(callback_name))
        declarations.append(
            Declaration(name, value, states, events, transitions, callback_name or None)
        )
    return declarations


def _read_events(name: str, value: Any, is_callback: bool) -> "tuple[list[Event], TransitionList]":
    events: list[Event] = []
    transitions: Any = None
    if isinstance(value, Event):
        transitions = value._transitions
        events = [
            Event(id=event_id, name=value.name, delay=value.delay, internal=value.internal)
            for event_id in ([value.id] if value._has_real_id else _expand_event_id(name))
        ]
    else:
        if is_callback and value.is_event:
            value = value._transitions
        if isinstance(value, (Transition, TransitionList)):
            transitions = value
            events = [Event(id=event_id) for event_id in _expand_event_id(name)]
    if not isinstance(transitions, TransitionList):
        transitions = TransitionList([transitions] if transitions else None)
    return events, transitions


_KIND_LABELS = {
    "state": _("a state"),
    "event": _("an event"),
    "function": _("a function"),
    "other": _("another value"),
}


def _needs_event(transition: Transition) -> bool:
    return transition.is_eventless and not transition.initial and not transition.source.is_history


def check_rebound_names(body: ClassBody) -> None:
    """Reject a value replaced in its class body while the statechart still needs it.

    Must run when the whole statechart is read: a replaced value may have another name in this body
    or in an outer one.
    """
    if body.replaced:
        _check_replaced_items(body)
    _check_replaced_functions(body)


def _check_replaced_items(body: ClassBody) -> None:
    """Reject a state or event replaced while its transitions still need it."""
    used_as_target = {
        id(target)
        for declared in body.declarations
        for transition in declared.all_transitions
        for target in transition.targets
    }
    for key, *values in body.replaced:
        old, new = _read_entries((key, value) for value in values)
        # A nested body never gives an event to a single transition taken out of its list.
        if body.nested and isinstance(old.value, Transition):
            continue
        # A state that some class body kept has an id.
        lost_state = any(
            state.transitions or id(state) in used_as_target
            for state in iterate_states(s for s in old.states.values() if not s.id)
        )
        if not lost_state and not any(map(_needs_event, old.transitions)):
            continue

        hint = _("Give each one its own name.")
        if old.kind == "event":
            if new.callback_name and not new.events:
                hint = _("The decorator already adds the function to the transition: rename it.")
            elif new.kind == "function":
                hint = _(
                    "To run the function when the event fires, decorate it with the transition "
                    "(@source.to(target)) or name it on_{}."
                ).format(key)
            elif new.kind == "event":
                hint = _(
                    "To trigger all the transitions with one event, combine them with '|'. "
                    "To leave them without an event, do not assign them to a name."
                )
            elif new.kind == "other" and not hasattr(type(new.value), "__get__"):
                hint = _(
                    "To leave the transition without an event, do not assign it to a name: "
                    "write only source.to(target)."
                )
        raise InvalidDefinition(
            _("'{}' is bound twice in the body of {}: first to {}, then to {}. {}").format(
                key, body.owner, _KIND_LABELS[old.kind], _KIND_LABELS[new.kind], hint
            )
        )


def _kind_that_takes_the_name(body: ClassBody, declared: Declaration) -> "str | None":
    if declared.name in declared.states:
        return "state"
    # A nested body never gives an event to a single transition taken out of its list.
    if declared.events and not (body.nested and isinstance(declared.value, Transition)):
        return "event"
    return None


def _check_replaced_functions(body: ClassBody) -> None:
    """Reject a callback whose name became an event or a state, and warn about a method that did.

    Without its name, the function would be called without the machine as its first parameter.
    """
    if not body.replaced_functions:
        return
    last = {declared.name: declared for declared in body.declarations}
    states = iterate_states(s for d in body.declarations for s in d.states.values())
    transitions = (t for declared in body.declarations for t in declared.all_transitions)
    callbacks = {id(spec.func) for owner in (*states, *transitions) for spec in owner._specs}
    for key, reference, value in body.replaced_functions:
        (new,) = _read_entries([(key, value)])
        kind = key in last and _kind_that_takes_the_name(body, last[key])
        if not kind or not _kind_that_takes_the_name(body, new):
            continue
        if kind == "event":
            event = last[key].events[0]
            hint = _("To run it when the event fires, name it on_{}.").format(event.id)
        else:
            hint = _("To run it when the state is entered, name it on_enter_{}.").format(key)

        function = reference()
        if function is None:
            if not new.callback_name:
                warn_clash(discarded_message(key, body.owner, _KIND_LABELS[kind], hint))
        elif (
            id(function) in callbacks
            and function.__qualname__ == f"{body.get('__qualname__')}.{key}"
        ):
            raise InvalidDefinition(
                _(
                    "'{}' is bound twice in the body of {}: first to a function that is used "
                    "as a callback, then to {}. {} For any other use, give it another name."
                ).format(key, body.owner, _KIND_LABELS[kind], hint)
            )
