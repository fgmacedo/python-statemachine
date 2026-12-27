from .event import Event
from .exceptions import InvalidDefinition
from .i18n import _
from .utils import ensure_iterable


class Events:
    """A collection of event names."""

    __slots__ = ("_items",)

    def __init__(self):
        self._items: list[Event] = []

    def __str__(self):
        sep = " " if len(self._items) > 1 else ""
        return sep.join(item for item in self._items)

    def __repr__(self):
        return f"{self._items!r}"

    def __iter__(self):
        return iter(self._items)

    def add(self, events):
        if events is None:
            return self

        unprepared = ensure_iterable(events)
        for events in unprepared:
            if isinstance(events, Event) and events._transitions is not None:
                raise InvalidDefinition(
                    _(
                        "Cannot pass an Event with transitions as the 'event' parameter "
                        "of another transition."
                    )
                )
            for event in events.split(" "):
                if not event or event in self._items:
                    continue
                if isinstance(event, Event):
                    self._items.append(event)
                else:
                    self._items.append(Event(id=event))

        return self

    def match(self, event: "str | None"):
        if event is None:
            return self.is_empty
        return any(e.match(event) for e in self)

    @property
    def is_empty(self):
        return len(self._items) == 0
