from dataclasses import dataclass
from dataclasses import field
from itertools import count
from time import monotonic
from typing import TYPE_CHECKING
from typing import Any

if TYPE_CHECKING:
    from .event import Event
    from .state import State
    from .statemachine import StateChart
    from .transition import Transition

_sequence = count()
"""Numbers each trigger as it is created, so triggers due at the same time keep their order."""


@dataclass(order=True)
class TriggerData:
    machine: "StateChart" = field(compare=False)

    event: "Event | None" = field(compare=False)
    """The Event that was triggered."""

    send_id: "str | None" = field(compare=False, default=None)
    """A string literal to be used as the id of this instance of :ref:`TriggerData`.

    Allow revoking a delayed :ref:`TriggerData` instance.
    """

    execution_time: float = field(default=0.0)
    """The time at which the :ref:`Event` should run, on the :func:`time.monotonic` clock, so
    that a step of the wall clock neither holds nor hastens it."""

    sequence: int = field(default=0, init=False)
    """The order this trigger was created in, which breaks a tie between triggers due at the
    same time: the queues are priority queues, and without it two triggers stamped alike come
    out in no particular order."""

    model: Any = field(init=False, compare=False)
    """A reference to the underlying model that holds the current :ref:`State`."""

    args: tuple = field(default_factory=tuple, compare=False)
    """All positional arguments provided on the :ref:`Event`."""

    kwargs: dict = field(default_factory=dict, compare=False)
    """All keyword arguments provided on the :ref:`Event`."""

    future: Any = field(default=None, compare=False, repr=False, init=False)
    """An optional :class:`asyncio.Future` for async result routing.

    When set, the processing loop will resolve this future with the microstep
    result (or exception), allowing the caller to ``await`` it.
    """

    cancelled: bool = field(default=False, compare=False, init=False)
    """Whether :meth:`~statemachine.StateChart.cancel_event` cancelled this trigger. A cancelled
    trigger stays in its queue, so the triggers around it keep their due order, and is dropped
    when it reaches the head."""

    def __post_init__(self):
        self.model = self.machine.model
        delay = self.event.delay if self.event and self.event.delay else 0
        self.execution_time = monotonic() + (delay / 1000)
        self.sequence = next(_sequence)


@dataclass
class EventData:
    trigger_data: TriggerData
    """The :ref:`TriggerData` of the :ref:`event`."""

    transition: "Transition"
    """The :ref:`Transition` instance that was activated by the :ref:`Event`."""

    state: "State" = field(init=False)
    """The current :ref:`State` of the :ref:`statemachine`."""

    source: "State" = field(init=False)
    """The :ref:`State` which :ref:`statemachine` was in when the Event started."""

    target: "State | None" = field(init=False)
    """The destination :ref:`State` of the :ref:`transition`, or ``None`` for targetless."""

    def __post_init__(self):
        self.state = self.transition.source
        self.source = self.transition.source
        self.target = self.transition.target
        self.machine = self.trigger_data.machine

    @property
    def event(self):
        return self.trigger_data.event

    @property
    def args(self):
        return self.trigger_data.args

    @property
    def extended_kwargs(self):
        kwargs = self.trigger_data.kwargs.copy()
        kwargs["event_data"] = self
        kwargs["machine"] = self.trigger_data.machine
        kwargs["event"] = self.trigger_data.event
        kwargs["model"] = self.trigger_data.model
        kwargs["transition"] = self.transition
        kwargs["state"] = self.state
        kwargs["source"] = self.source
        kwargs["target"] = self.target
        return kwargs


EMPTY_KWARGS: dict[str, Any] = {}

BASE_DI_ATTRS: frozenset[str] = frozenset(
    {
        "machine",
        "model",
        "event",
        "transition",
        "state",
        "source",
        "target",
    }
)

CONFIG_DI_ATTRS: frozenset[str] = frozenset(
    {
        "previous_configuration",
        "new_configuration",
    }
)


class DispatchContext:
    """Reusable per-engine step context for compiled dependency-injection callbacks.

    Materializes :class:`TriggerData` and :class:`EventData` lazily only when a
    callback requests ``event_data`` or ``**kwargs``.
    """

    __slots__ = (
        "machine",
        "model",
        "event",
        "event_str",
        "transition",
        "state",
        "source",
        "target",
        "_phase_target",
        "_phase_source",
        "args",
        "kwargs",
        "previous_configuration",
        "new_configuration",
        "has_configs",
        "trigger_data",
        "_event_data",
        "_event_data_cache",
    )

    def __init__(self, machine: "StateChart") -> None:
        self.machine: "StateChart" = machine
        self.model: Any = machine.model
        self.event: "Event | None" = None
        self.event_str: "str | None" = None
        self.transition: Any = None
        self.state: Any = None
        self.source: Any = None
        self.target: Any = None
        self._phase_target: "State | None" = None
        self._phase_source: "State | None" = None
        self.args: tuple[Any, ...] = ()
        self.kwargs: dict[str, Any] = EMPTY_KWARGS
        self.previous_configuration: Any = None
        self.new_configuration: Any = None
        self.has_configs: bool = False
        self.trigger_data: "TriggerData | None" = None
        self._event_data: "EventData | None" = None
        self._event_data_cache: "dict[tuple[int, int, int], EventData] | None" = None

    def set_payload(
        self,
        event: "Event",
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        """Bind a direct unqueued event call without allocating ``TriggerData`` upfront."""
        self.model = self.machine.model
        self.event = event
        self.event_str = event.id
        self.args = args
        self.kwargs = kwargs
        self.trigger_data = None
        self._event_data = None
        self._event_data_cache = None
        self.has_configs = False

    def reset_payload(self) -> None:
        """Clear transient event and payload references at the end of an engine step."""
        self.model = None
        self.event = None
        self.event_str = None
        self.transition = None
        self.state = None
        self.source = None
        self.target = None
        self._phase_target = None
        self._phase_source = None
        self.args = ()
        self.kwargs = EMPTY_KWARGS
        self.trigger_data = None
        self._event_data = None
        self._event_data_cache = None
        self.previous_configuration = None
        self.new_configuration = None
        self.has_configs = False

    def set_from_trigger(self, td: TriggerData) -> None:
        """Populate event and payload slots from an already-queued :class:`TriggerData`."""
        if td is not self.trigger_data:
            ev = td.event
            self.event = ev
            self.event_str = str(ev) if ev is not None else None
            self.trigger_data = td
            self._event_data = None
            self._event_data_cache = None
        self.model = td.model
        self.args = td.args
        self.kwargs = td.kwargs
        self.has_configs = False

    def set_transition(
        self,
        transition: "Transition",
        *,
        target: "State | None" = None,
        source: "State | None" = None,
    ) -> None:
        """Update ``transition``, ``state``, ``source``, and ``target`` for the active phase."""
        self.transition = transition
        self._phase_target = target
        self._phase_source = source
        st = transition.source
        src = st
        tgt = transition.target
        if target is not None:
            st = target
            tgt = target
        if source is not None:
            st = source
            src = source
        self.state = st
        self.source = src
        self.target = tgt
        if self._event_data is not None:
            self._event_data = None

    def get_trigger_data(self) -> TriggerData:
        """Return or lazily construct the :class:`TriggerData` for the current event."""
        td = self.trigger_data
        if td is None:
            ev = self.event
            kw = {} if self.kwargs is EMPTY_KWARGS else self.kwargs
            if ev is not None:
                td = ev.build_trigger(*self.args, machine=self.machine, **kw)
            else:
                td = TriggerData(self.machine, event=None, args=self.args, kwargs=kw)
            self.trigger_data = td
            self.args = td.args
            self.kwargs = td.kwargs
        return td

    def get_event_data(self) -> EventData:
        """Return or lazily construct the :class:`EventData` for the active transition phase."""
        ed = self._event_data
        if ed is not None:
            return ed
        cache = self._event_data_cache
        key = (id(self.transition), id(self._phase_target), id(self._phase_source))
        if cache is not None:
            ed = cache.get(key)
            if ed is not None:
                self._event_data = ed
                return ed
        else:
            cache = {}
            self._event_data_cache = cache
        ed = EventData(trigger_data=self.get_trigger_data(), transition=self.transition)
        ed.state = self.state
        ed.source = self.source
        ed.target = self.target
        cache[key] = ed
        self._event_data = ed
        return ed

    def build_extended_kwargs(self) -> dict[str, Any]:
        """Build the full ``extended_kwargs`` dictionary for ``**kwargs`` or dynamic conditions."""
        kw: dict[str, Any] = self.get_event_data().extended_kwargs
        if self.has_configs:
            kw["previous_configuration"] = self.previous_configuration
            kw["new_configuration"] = self.new_configuration
        return kw
