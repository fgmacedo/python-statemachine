"""PEP 3115 class-body capture for statechart and nested state declarations."""

import sys
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from types import FrameType
from typing import TYPE_CHECKING
from typing import Any
from typing import overload
from weakref import WeakSet

from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpec
from .callbacks import SpecReference
from .callbacks import is_unbounded_reference
from .exceptions import InvalidDefinition
from .i18n import _
from .spec_parser import names_in_boolean_expr

if TYPE_CHECKING:
    from .blueprint import StateBlueprint
    from .event import Event
    from .state import State
    from .states import States
    from .transition import Transition
    from .transition_list import TransitionList

    _DeclTypes = tuple[
        type[State], type[States], type[Event], type[Transition], type[TransitionList]
    ]

_OVERLOAD_DUMMY = overload(lambda: None)
_DECL_TYPES: "_DeclTypes | None" = None


def _get_decl_types() -> "_DeclTypes":
    global _DECL_TYPES
    if _DECL_TYPES is None:
        from .event import Event
        from .state import State
        from .states import States
        from .transition import Transition
        from .transition_list import TransitionList

        _DECL_TYPES = (State, States, Event, Transition, TransitionList)
    return _DECL_TYPES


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

    __slots__ = (
        "__weakref__",
        "transitions",
        "callback_attachments",
        "event_callback_attachments",
    )

    def __init__(self) -> None:
        self.transitions: list[Transition] = []
        self.callback_attachments: list[CallbackAttachment] = []
        self.event_callback_attachments: list[EventCallbackAttachment] = []

    def record_callback(self, attachment: CallbackAttachment) -> None:
        self.callback_attachments.append(attachment)

    def record_event_callback(self, attachment: EventCallbackAttachment) -> None:
        self.event_callback_attachments.append(attachment)


def is_ignored_body_key(name: str) -> bool:
    """Ignore Python dunders and synthetic non-identifier keys (e.g. pytest ``@py_assert*``)."""
    if name.startswith("__") and len(name) > 4 and name.endswith("__"):
        return True
    return not name.isidentifier()


def is_statechart_declaration(val: Any) -> bool:
    """Whether ``val`` is a statechart DSL declaration (state, collection, event, transition)."""
    return isinstance(val, _get_decl_types()) or bool(getattr(val, "is_event", False))


def _matches_callback_ref(key: str, old: Any, func: Any, group: CallbackGroup) -> bool:
    if func is old:
        return True
    if isinstance(func, str):
        if group == CallbackGroup.COND:
            return key in names_in_boolean_expr(func)
        return func == key
    return False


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


def _is_referenced_in_blueprint(key: str, old: Any, bp: "StateBlueprint") -> bool:
    for cb in bp.callbacks:
        if _matches_callback_ref(key, old, cb.func, cb.group):
            return True
    for t_bp in bp.transitions:
        for cb in t_bp.callbacks:
            if _matches_callback_ref(key, old, cb.func, cb.group):
                return True
    return any(_is_referenced_in_blueprint(key, old, child) for child in bp.states)


def _is_referenced_in_namespace(key: str, old: Any, namespace: Mapping[str, Any]) -> bool:
    state_cls, states_cls, _, _, _ = _get_decl_types()
    for val in namespace.values():
        if isinstance(val, state_cls):
            if _is_referenced_in_specs(key, old, val._specs):
                return True
            if val._blueprint is not None and _is_referenced_in_blueprint(
                key, old, val._blueprint
            ):
                return True
        elif isinstance(val, states_cls):
            for st in val._states.values():
                if _is_referenced_in_specs(key, old, st._specs):
                    return True
    return False


def _is_referenced_callback(
    key: str, old: Any, scope: BodyScope, namespace: Mapping[str, Any]
) -> bool:
    if is_unbounded_reference(old):
        return True
    for att in scope.callback_attachments:
        if _matches_callback_ref(key, old, att.func, att.group):
            return True
    for eatt in scope.event_callback_attachments:
        if _matches_callback_ref(key, old, eatt.func, eatt.group):
            return True
    for t in scope.transitions:
        if _is_referenced_in_specs(key, old, t._specs):
            return True
    return _is_referenced_in_namespace(key, old, namespace)


def _transition_ids(obj: Any) -> set[int]:
    _, _, _, _, transition_list_cls = _get_decl_types()
    if isinstance(obj, transition_list_cls):
        return {id(t) for t in obj.transitions}
    return {id(obj)}


def _describe_decl(obj: Any) -> str:
    state_cls, states_cls, event_cls, transition_cls, transition_list_cls = _get_decl_types()
    if isinstance(obj, state_cls):
        return "state"
    if isinstance(obj, states_cls):
        return "States collection"
    if isinstance(obj, event_cls) or getattr(obj, "is_event", False):
        return "event"
    if isinstance(obj, (transition_cls, transition_list_cls)):
        return "transition"
    if isinstance(obj, property):
        return "property"
    if callable(obj):
        return "callback"
    return "attribute"


def _raise_rebinding_error(key: str, old: Any, new: Any) -> None:
    raise InvalidDefinition(
        _(
            "Name '{}' is already bound to a {} in this class body and cannot be "
            "overwritten by a {}."
        ).format(key, _describe_decl(old), _describe_decl(new))
    )


def _is_valid_transition_extension(old: Any, new: Any) -> bool:
    _, _, event_cls, _, transition_list_cls = _get_decl_types()
    old_ids = _transition_ids(old)
    if isinstance(new, transition_list_cls):
        return old_ids <= _transition_ids(new)
    return (
        isinstance(new, event_cls)
        and new._transitions is not None
        and old_ids <= _transition_ids(new._transitions)
    )


def _is_aliased_elsewhere(key: str, old: Any, namespace: Mapping[str, Any]) -> bool:
    return any(other_key != key and other_val is old for other_key, other_val in namespace.items())


def _check_rebinding(
    key: str, old: Any, new: Any, scope: BodyScope, namespace: Mapping[str, Any]
) -> None:
    if old is _OVERLOAD_DUMMY:
        return

    state_cls, states_cls, event_cls, transition_cls, transition_list_cls = _get_decl_types()

    if isinstance(old, (transition_cls, transition_list_cls)):
        if not _is_valid_transition_extension(old, new) and not _is_aliased_elsewhere(
            key, old, namespace
        ):
            _raise_rebinding_error(key, old, new)
        return

    if isinstance(old, (state_cls, states_cls, event_cls)) or getattr(old, "is_event", False):
        if not _is_aliased_elsewhere(key, old, namespace):
            _raise_rebinding_error(key, old, new)
        return

    if isinstance(old, property) and isinstance(new, property) and new.fget is old.fget:
        return

    is_decl = is_statechart_declaration(new)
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
        if key in self and not is_ignored_body_key(key):
            old = self[key]
            if old is not value:
                _check_rebinding(key, old, value, self._body_scope, self)
        dict.__setitem__(self, key, value)


_active_scopes: WeakSet[BodyScope] = WeakSet()


def push_body_scope() -> _BodyNamespace:
    """Create and return a class-body namespace owning a fresh :class:`BodyScope`."""
    scope = BodyScope()
    _active_scopes.add(scope)
    return _BodyNamespace(scope)


def pop_body_scope(namespace: Mapping[str, Any]) -> "BodyScope | None":
    """Return the :class:`BodyScope` attached to ``namespace``, if any."""
    scope: BodyScope | None = getattr(namespace, "_body_scope", None)
    if scope is not None:
        _active_scopes.discard(scope)
    return scope


def current_body_scope() -> "BodyScope | None":
    """Return the innermost active :class:`BodyScope` on the live call stack, or ``None``."""
    if not _active_scopes:
        return None
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        if not (frame.f_code.co_flags & 0x01):
            local_ns = frame.f_locals
            if isinstance(local_ns, _BodyNamespace):
                return local_ns._body_scope
        frame = frame.f_back
    return None
