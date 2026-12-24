"""Reading of class bodies, the same for a statechart and for a compound state."""

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import Any
from typing import NamedTuple

from .event import Event
from .event import _expand_event_id
from .exceptions import InvalidDefinition
from .graph import iterate_states
from .i18n import _
from .library_names import LIBRARY_NAMES
from .transition import Transition
from .transition_list import TransitionList

if TYPE_CHECKING:
    from .state import State


WRITTEN_BY_PYTHON = "__annotate_func__"
"""The only callable that the interpreter puts in a class body, since Python 3.14."""


def _states_of(bases: "Iterable[type]") -> "Iterator[State]":
    return (state for base in bases for state in getattr(base, "states", ()))


def _library_events(
    transitions: "Iterable[Transition]",
) -> "Iterator[tuple[Transition, Event]]":
    """Pair each event that has a library name with each of the ``transitions`` it triggers.

    The transitions of a history state are left out: they declare no event of the statechart.
    """
    return (
        (transition, event)
        for transition in transitions
        if not transition.source.is_history
        for event in transition.events
        if event.id in LIBRARY_NAMES
    )


def _transitions_of(states: "Iterable[State]") -> "Iterator[Transition]":
    return (transition for state in iterate_states(states) for transition in state.transitions)


class ClassBody(dict):
    """Class namespace that remembers each value replaced by a second binding of its name."""

    def __init__(
        self,
        owner: str,
        bases: "Sequence[type]" = (),
        nested: bool = False,
        data: "Sequence[dict[str, Any]]" = (),
    ) -> None:
        super().__init__()
        self.owner = owner
        self.nested = nested
        self.replaced: list[tuple[str, Any, Any]] = []
        """``(name, old value, new value)`` in binding order."""
        self.data = data
        """States and events whose ids come from a document, by id. They never warn about an id,
        and never replace a library attribute."""
        self._bases = bases
        self._inherited = set(_library_events(_transitions_of(_states_of(bases))))
        self._declarations: "list[Declaration] | None" = None
        self._read: list[tuple[str, Any]] = []
        """The entries that ``_declarations`` was read from."""

    def __setitem__(self, key: str, value: Any) -> None:
        if key in self and self[key] is not value:
            self.replaced.append((key, self[key], value))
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

    def event_names(self) -> dict[str, str]:
        """The library names that the body itself gives to events, each with the id of its event.

        That includes the events it adds to the transitions of inherited states.
        """
        declarations = self.declarations[: len(self)]
        inherited = _library_events(_transitions_of(_states_of(self._bases)))
        own = _library_events(t for declared in declarations for t in declared.all_transitions)
        names = {pair[1].id: pair[1].id for pair in inherited if pair not in self._inherited}
        names.update((event.id, event.id) for _transition, event in own)
        for declared in declarations:
            for event in declared.events:
                names[declared.name] = names[event.id] = event.id
        return {name: id for name, id in names.items() if name in LIBRARY_NAMES}

    def inherited_without_shortcut(self, bases: "Sequence[type]") -> set[str]:
        """The library names of events that ``bases`` have and do not expose as attributes, except
        those that the body also gives."""
        inherited = _library_events(_transitions_of(_states_of(bases)))
        names = {event.id for _transition, event in inherited}
        for base in bases:
            names.update(LIBRARY_NAMES.intersection(getattr(base, "_events", ())))
        if not names:
            return names
        bound = {n for n in names for base in bases if isinstance(getattr(base, n, None), Event)}
        return names - bound - self.event_names().keys()

    def document_event_names(self) -> set[str]:
        """The library names that only the document gives to events."""
        declarations = self.declarations[len(self) :]
        transitions = (t for declared in declarations for t in declared.all_transitions)
        names = {event.id for _transition, event in _library_events(transitions)}
        names.update(event.id for declared in declarations for event in declared.events)
        return names & LIBRARY_NAMES - self.event_names().keys() if names else names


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
        return [*_transitions_of(self.states.values()), *self.transitions]

    @property
    def kind(self) -> str:
        if self.states:
            return "state"
        if self.events:
            return "event"
        if callable(self.value):
            return "function"
        return "other"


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
    """Reject a state or event replaced in its class body while its transitions still need it.

    Must run when the whole statechart is read: a replaced value may have another name in this body
    or in an outer one.
    """
    if not body.replaced:
        return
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
