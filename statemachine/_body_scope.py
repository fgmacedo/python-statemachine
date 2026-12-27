"""PEP 3115 class-body capture for statechart and nested state declarations."""

import sys
from collections.abc import Mapping
from dataclasses import dataclass
from types import FrameType
from typing import TYPE_CHECKING
from typing import Any

from .callbacks import CallbackGroup
from .callbacks import CallbackPriority

if TYPE_CHECKING:
    from .state import State
    from .transition import Transition


@dataclass(frozen=True, slots=True)
class CallbackAttachment:
    """A decorator callback recorded against a sealed state inside a class body."""

    target: "State"
    group: CallbackGroup
    func: Any
    priority: CallbackPriority = CallbackPriority.DECORATOR
    expected_value: "bool | None" = None


@dataclass(frozen=True, slots=True)
class EventCallbackAttachment:
    """A decorator callback recorded against a compiled event inside a subclass body."""

    event_id: str
    group: CallbackGroup
    func: Any
    priority: CallbackPriority = CallbackPriority.DECORATOR
    expected_value: "bool | None" = None


class BodyScope:
    """Captures transitions and decorator callbacks evaluated inside a class body."""

    __slots__ = ("transitions", "callback_attachments", "event_callback_attachments")

    def __init__(self) -> None:
        self.transitions: list[Transition] = []
        self.callback_attachments: list[CallbackAttachment] = []
        self.event_callback_attachments: list[EventCallbackAttachment] = []

    def record_callback(self, attachment: CallbackAttachment) -> None:
        self.callback_attachments.append(attachment)

    def record_event_callback(self, attachment: EventCallbackAttachment) -> None:
        self.event_callback_attachments.append(attachment)


class _BodyNamespace(dict):
    """Class-body mapping paired with a :class:`BodyScope`."""

    __slots__ = ("_body_scope",)

    def __init__(self, scope: BodyScope) -> None:
        super().__init__()
        self._body_scope = scope


def push_body_scope() -> _BodyNamespace:
    """Create and return a class-body namespace owning a fresh :class:`BodyScope`."""
    return _BodyNamespace(BodyScope())


def pop_body_scope(namespace: Mapping[str, Any]) -> "BodyScope | None":
    """Return the :class:`BodyScope` attached to ``namespace``, if any."""
    return getattr(namespace, "_body_scope", None)


def current_body_scope() -> "BodyScope | None":
    """Return the innermost active :class:`BodyScope` on the live call stack, or ``None``."""
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        if not (frame.f_code.co_flags & 0x01):
            local_ns = frame.f_locals
            if isinstance(local_ns, _BodyNamespace):
                return local_ns._body_scope
        frame = frame.f_back
    return None
