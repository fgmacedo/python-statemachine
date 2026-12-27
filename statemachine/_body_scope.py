"""PEP 3115 class-body capture for statechart and nested state declarations."""

import sys
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from types import FrameType
from typing import TYPE_CHECKING
from typing import Any

from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpec
from .callbacks import SpecReference
from .callbacks import is_unbounded_reference
from .exceptions import InvalidDefinition
from .i18n import _
from .spec_parser import names_in_boolean_expr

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


def _is_ignored_key(name: str) -> bool:
    if name.startswith("__") and len(name) > 4 and name.endswith("__"):
        return True
    return not name.isidentifier()


def _is_referenced_in_specs(key: str, old: Any, specs: Iterable[CallbackSpec]) -> bool:
    for spec in specs:
        if spec.func is old:
            return True
        if spec.reference is SpecReference.NAME:
            if spec.may_contain_boolean_expression:
                if key in names_in_boolean_expr(spec.attr_name):
                    return True
            elif spec.attr_name == key:
                return True
    return False


def _is_referenced_callback(
    key: str, old: Any, scope: BodyScope, namespace: Mapping[str, Any]
) -> bool:
    if is_unbounded_reference(old):
        return True
    for att in scope.callback_attachments:
        if att.func is old or att.func == key:
            return True
    for eatt in scope.event_callback_attachments:
        if eatt.func is old or eatt.func == key:
            return True
    for t in scope.transitions:
        if _is_referenced_in_specs(key, old, t._specs):
            return True
    from .state import State

    for val in namespace.values():
        if isinstance(val, State) and _is_referenced_in_specs(key, old, val._specs):
            return True
    return False


def _transition_ids(obj: Any) -> set[int]:
    from .transition_list import TransitionList

    if isinstance(obj, TransitionList):
        return {id(t) for t in obj.transitions}
    return {id(obj)}


def _describe_decl(obj: Any) -> str:
    from .event import Event
    from .state import State
    from .states import States
    from .transition import Transition
    from .transition_list import TransitionList

    if isinstance(obj, State):
        return "state"
    if isinstance(obj, States):
        return "States collection"
    if isinstance(obj, Event) or getattr(obj, "is_event", False):
        return "event"
    if isinstance(obj, (Transition, TransitionList)):
        return "transition"
    if isinstance(obj, property):
        return "property"
    if callable(obj):
        return "callback"
    return "attribute"


def _is_statechart_declaration(val: Any) -> bool:
    from .event import Event
    from .state import State
    from .states import States
    from .transition import Transition
    from .transition_list import TransitionList

    return isinstance(val, (State, States, Event, Transition, TransitionList)) or bool(
        getattr(val, "is_event", False)
    )


def _raise_rebinding_error(key: str, old: Any, new: Any) -> None:
    raise InvalidDefinition(
        _(
            "Name '{}' is already bound to a {} in this class body and cannot be "
            "overwritten by a {}."
        ).format(key, _describe_decl(old), _describe_decl(new))
    )


def _is_valid_transition_extension(old: Any, new: Any) -> bool:
    from .event import Event
    from .transition_list import TransitionList

    old_ids = _transition_ids(old)
    if isinstance(new, TransitionList):
        return old_ids <= _transition_ids(new)
    return (
        isinstance(new, Event)
        and new._transitions is not None
        and old_ids <= _transition_ids(new._transitions)
    )


def _check_rebinding(
    key: str, old: Any, new: Any, scope: BodyScope, namespace: Mapping[str, Any]
) -> None:
    from .event import Event
    from .state import State
    from .states import States
    from .transition import Transition
    from .transition_list import TransitionList

    if isinstance(old, (Transition, TransitionList)):
        if not _is_valid_transition_extension(old, new):
            _raise_rebinding_error(key, old, new)
        return

    if isinstance(old, (State, States, Event)) or getattr(old, "is_event", False):
        _raise_rebinding_error(key, old, new)

    if isinstance(old, property) and isinstance(new, property) and new.fget is old.fget:
        return

    is_decl = _is_statechart_declaration(new)
    if isinstance(old, property) or callable(old):
        if is_decl or _is_referenced_callback(key, old, scope, namespace):
            _raise_rebinding_error(key, old, new)
        return

    if is_decl and _is_referenced_callback(key, old, scope, namespace):
        _raise_rebinding_error(key, old, new)


class _BodyNamespace(dict):
    """Class-body mapping paired with a :class:`BodyScope`."""

    __slots__ = ("_body_scope",)

    def __init__(self, scope: BodyScope) -> None:
        super().__init__()
        self._body_scope = scope

    def __setitem__(self, key: str, value: Any) -> None:
        if key in self and not _is_ignored_key(key):
            old = self[key]
            if old is not value:
                _check_rebinding(key, old, value, self._body_scope, self)
        super().__setitem__(key, value)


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
