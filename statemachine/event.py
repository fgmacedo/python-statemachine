from itertools import count
from typing import TYPE_CHECKING
from typing import Any
from typing import cast
from uuid import uuid4

from ._body_scope import EventCallbackAttachment
from ._body_scope import current_body_scope
from .callbacks import CallbackGroup
from .event_data import TriggerData
from .exceptions import InvalidDefinition
from .i18n import _
from .transition_mixin import AddCallbacksMixin
from .utils import humanize_id

if TYPE_CHECKING:
    from .statemachine import StateChart
    from .transition import Transition
    from .transition_list import TransitionList


_event_token_gen = count(1)
_next_event_token = _event_token_gen.__next__


def _expand_event_id(key: str) -> list[str]:
    """Return the event ids an attribute name declares.

    ``done_invoke_X``, ``done_state_X`` and ``error_X`` also declare their SCXML dotted form
    (``done.invoke.X``, ``done.state.X``, ``error.X``), each registered as its own event. Any
    other name declares only itself.
    """
    if key.startswith("done_invoke_"):
        suffix = key[len("done_invoke_") :]
        return [key, f"done.invoke.{suffix}"]
    if key.startswith("done_state_"):
        suffix = key[len("done_state_") :]
        return [key, f"done.state.{suffix}"]
    if key.startswith("error_"):
        return [key, key.replace("_", ".")]
    return [key]


_event_data_kwargs = {
    "event_data",
    "machine",
    "event",
    "model",
    "transition",
    "state",
    "source",
    "target",
}


def raise_delayed_internal(event_id: str):
    """Reject an event that asks to be both delayed and internal.

    The internal queue runs within the current macrostep, which takes no time.
    """
    raise InvalidDefinition(
        _(
            "Event {id!r} cannot be both delayed and internal: the internal queue runs "
            "within the current macrostep, which takes no time. Drop 'internal' to "
            "deliver it later on the external queue, or drop 'delay' to run it now."
        ).format(id=event_id)
    )


class Event(AddCallbacksMixin, str):
    """An event triggers a signal that something has happened.

    They are sent to a state machine and allow the state machine to react.

    An event starts a :ref:`Transition`, which can be thought of as a “cause” that initiates a
    change in the state of the system.

    See also :ref:`events`.
    """

    id: str
    """The event identifier."""

    name: str
    """The event name."""

    delay: float = 0
    """The delay in milliseconds before the event is triggered. Default is 0."""

    internal: bool = False
    """Indicates if the events should be placed on the internal event queue."""

    _sm: "StateChart | None" = None
    """The state machine instance."""

    _transitions: "TransitionList | None" = None
    _has_real_id = False
    _explicit_name: "str | None" = None
    _explicit_delay: "float | None" = None
    _explicit_internal: "bool | None" = None
    _token: int = 0

    def __new__(
        cls,
        transitions: "str | Transition | TransitionList | None" = None,
        id: "str | None" = None,
        name: "str | None" = None,
        delay: "float | None" = None,
        internal: "bool | None" = None,
        _sm: "StateChart | None" = None,
    ):
        if isinstance(transitions, str):
            id = transitions
            transitions = None

        if id is not None and not isinstance(id, str):
            raise InvalidDefinition(
                _(
                    "Event() received a non-string 'id' ({cls_name}). "
                    "To combine multiple transitions under one event, "
                    "use the | operator: t1 | t2."
                ).format(cls_name=type(id).__name__)
            )

        _has_real_id = id is not None
        id = str(id) if _has_real_id else f"__event__{uuid4().hex}"

        resolved_delay = 0 if delay is None else delay
        resolved_internal = False if internal is None else internal

        if resolved_delay and resolved_internal and _has_real_id:
            raise_delayed_internal(id)

        instance = super().__new__(cls, id)
        instance.id = id
        instance.delay = resolved_delay
        instance.internal = resolved_internal
        instance._explicit_name = name
        instance._explicit_delay = delay
        instance._explicit_internal = internal
        if name:
            instance.name = name
        elif _has_real_id:
            instance.name = humanize_id(id)
        else:
            instance.name = ""
        if transitions:
            instance._transitions = transitions  # type: ignore[assignment]
        instance._has_real_id = _has_real_id
        instance._sm = _sm
        instance._token = 0 if _has_real_id else _next_event_token()
        return instance

    def __repr__(self):
        return (
            f"{type(self).__name__}({self.id!r}, delay={self.delay!r}, internal={self.internal!r})"
        )

    def is_same_event(self, *_args, event: "str | None" = None, **_kwargs) -> bool:
        return self == event

    def _add_callback(self, callback, grouper: CallbackGroup, is_event=False, **kwargs):
        if self._transitions is None:
            scope = current_body_scope()
            if scope is not None and self._has_real_id:
                scope.record_event_callback(
                    EventCallbackAttachment(
                        event_id=self.id,
                        group=grouper,
                        func=callback,
                        expected_value=kwargs.get("expected_value"),
                    )
                )
                return callback
            if self._has_real_id:
                raise InvalidDefinition(
                    _(
                        "Cannot attach decorator callback '{}' to event '{}' outside a class body."
                    ).format(callback, self.id)
                )
            raise InvalidDefinition(
                _("Cannot add callback '{}' to an event with no transitions.").format(callback)
            )
        return self._transitions._add_callback(
            callback=callback,
            grouper=grouper,
            is_event=is_event,
            **kwargs,
        )

    def __get__(self, instance, owner) -> "Event":
        """By implementing this method `Event` can be used as a property descriptor

        When attached to a SM class, if the user tries to get the `Event` instance,
        we intercept here and return a `BoundEvent` instance, so the user can call
        it as a method with the correct SM instance.

        """
        if instance is None:
            return self
        return BoundEvent(
            id=self.id, name=self.name, delay=self.delay, internal=self.internal, _sm=instance
        )

    def put(self, *args, send_id: "str | None" = None, **kwargs):
        # The `__call__` is declared here to help IDEs knowing that an `Event`
        # can be called as a method. But it is not meant to be called without
        # an SM instance. Such SM instance is provided by `__get__` method when
        # used as a property descriptor.
        assert self._sm is not None
        trigger_data = self.build_trigger(*args, machine=self._sm, send_id=send_id, **kwargs)
        self._sm._put_nonblocking(trigger_data, internal=self.internal)
        return trigger_data

    def build_trigger(self, *args, machine: "StateChart", send_id: "str | None" = None, **kwargs):
        if machine is None:
            raise RuntimeError(_("Event {} cannot be called without a SM instance").format(self))

        kwargs = {k: v for k, v in kwargs.items() if k not in _event_data_kwargs}
        trigger_data = TriggerData(
            machine=machine,
            event=self,
            send_id=send_id,
            args=args,
            kwargs=kwargs,
        )

        return trigger_data

    def __call__(self, *args, **kwargs) -> Any:
        """Send this event to the current state machine.

        Triggering an event on a state machine means invoking or sending a signal, initiating the
        process that may result in executing a transition.
        """
        # The `__call__` is declared here to help IDEs knowing that an `Event`
        # can be called as a method. But it is not meant to be called without
        # an SM instance. Such SM instance is provided by `__get__` method when
        # used as a property descriptor.
        trigger_data = self.put(*args, **kwargs)
        return self._sm._processing_loop(trigger_data.future)  # type: ignore[union-attr]

    def split(  # type: ignore[override]
        self, sep: "str | None" = None, maxsplit: int = -1
    ) -> list["Event"]:
        result = super().split(sep, maxsplit)
        if len(result) == 1:
            return [self]
        return [
            Event(event, delay=self._explicit_delay, internal=self._explicit_internal)
            for event in result
        ]

    def match(self, event: str) -> bool:
        if self == "*":
            return True

        # Normalize descriptor by removing trailing '.*' or '.'
        # to handle cases like 'error', 'error.', 'error.*'
        descriptor = cast(str, self)
        if descriptor.endswith(".*"):
            descriptor = descriptor[:-2]
        elif descriptor.endswith("."):
            descriptor = descriptor[:-1]

        # Check prefix match:
        # The descriptor must be a prefix of the event.
        # Split both descriptor and event into tokens
        descriptor_tokens = descriptor.split(".") if descriptor else []
        event_tokens = event.split(".") if event else []

        if len(descriptor_tokens) > len(event_tokens):
            return False

        for d_token, e_token in zip(descriptor_tokens, event_tokens):  # noqa: B905
            if d_token != e_token:
                return False

        return True


class BoundEvent(Event):
    @classmethod
    def for_machine(
        cls,
        sm: "StateChart",
        event: str,
        delay: "float | None" = None,
        internal: "bool | None" = None,
    ) -> "BoundEvent":
        known_event = sm.__class__._events.get(event)
        event_name = known_event.name if known_event else event
        if delay is None:
            delay = cast(float, known_event.delay if known_event else 0)
        if internal is None:
            internal = bool(known_event and known_event.internal)
        return cls(id=event, name=event_name, delay=delay, internal=internal, _sm=sm)
