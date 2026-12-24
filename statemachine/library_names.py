"""Names the library uses on a chart, and what a state or event may do to them."""

import sys
import warnings
from inspect import getattr_static
from types import FrameType
from typing import TYPE_CHECKING
from typing import Any

from .event import Event
from .exceptions import NameClashWarning
from .i18n import _

if TYPE_CHECKING:
    from .factory import StateMachineMetaclass
    from .state import State

_KEPT = frozenset(
    {
        "__format__",
        "__getstate__",
        "__init__",
        "__new__",
        "__prepare__",
        "__repr__",
        "__setattr__",
        "__setstate__",
        "__statechart__",
        "_abstract",
        "_add_listener",
        "_build_configuration",
        "_callbacks",
        "_class_listeners",
        "_config",
        "_engine",
        "_get_engine",
        "_get_initial_configuration",
        "_listeners",
        "_loop_sleep_in_ms",
        "_processing_loop",
        "_protected_attrs",
        "_put_nonblocking",
        "_register_callbacks",
        "_resolve_class_listeners",
        "_specs",
        "_state_shortcuts",
        "activate_initial_state",
        "add_listener",
        "bind_events_to",
        "configuration",
        "configuration_values",
        "current_state_value",
        "history_values",
        "initial_state",
        "model",
        "start_configuration_values",
        "state_field",
        "states",
        "states_map",
    }
)

_REPLACEABLE = frozenset(
    {
        "TransitionNotAllowed",
        "_graph",
        "_repr_html_",
        "_repr_svg_",
        "active_listeners",
        "allow_event_without_transition",
        "allowed_events",
        "atomic_configuration_update",
        "cancel_event",
        "catch_errors_as_events",
        "current_state",
        "enable_self_transition_entries",
        "enabled_events",
        "id",
        "is_terminated",
        "name",
        "raise_",
        "validate_disconnected_states",
        "validate_final_reachability",
        "validate_trap_states",
    }
)
"""Names that states and events already replaced before the library reserved any."""

_REPLACEABLE_ONLY_BY_STATE = frozenset({"_events", "_events_to_update", "events", "final_states"})
_REPLACEABLE_ONLY_BY_EVENT = frozenset({"listeners", "send"})

REPLACEABLE_BY_STATE = _REPLACEABLE | _REPLACEABLE_ONLY_BY_STATE
REPLACEABLE_BY_EVENT = _REPLACEABLE | _REPLACEABLE_ONLY_BY_EVENT
LIBRARY_NAMES = _KEPT | REPLACEABLE_BY_STATE | REPLACEABLE_BY_EVENT

CLASS_ONLY_NAMES = frozenset(
    {
        "__prepare__",
        "listeners",
        "validate_disconnected_states",
        "validate_final_reachability",
        "validate_trap_states",
    }
)
"""Library names that a machine instance does not have."""


def may_replace(name: str, item: "State | Event") -> bool:
    return name in (REPLACEABLE_BY_EVENT if isinstance(item, Event) else REPLACEABLE_BY_STATE)


def has_shortcut(chart: "StateMachineMetaclass", name: str, item: "State | Event") -> bool:
    """Whether a state or event of ``chart`` is also reachable as the attribute ``name``."""
    if name not in LIBRARY_NAMES:
        return True
    if item._id_is_data or not may_replace(name, item):
        return False
    # The attribute of a state is set on the instance, where a property of the class hides it.
    return isinstance(item, Event) or not isinstance(getattr_static(chart, name, None), property)


def warn_clash(chart: "StateMachineMetaclass", message: str) -> None:
    """Emit a ``NameClashWarning`` at the class statement of ``chart``.

    That is the caller of the outermost metaclass method that is building the class, which a
    metaclass of the user may have overridden.
    """
    stacklevel = depth = 1
    frame: "FrameType | None" = sys._getframe()
    while frame:
        code = frame.f_code
        depth += 1
        if code.co_argcount and frame.f_locals.get(code.co_varnames[0]) is chart:
            stacklevel = depth
        frame = frame.f_back
    warnings.warn(message, NameClashWarning, stacklevel=stacklevel)


def kept_message(
    subject: str, name: str, hint: str, owner: str, attribute: str = _("a library attribute")
) -> str:
    message: str = _("{} has the name of {}, so {} gets no {!r} shortcut. {}")
    return message.format(subject, attribute, owner, name, hint)


def replaced_message(subject: str, name: str) -> str:
    message: str = _(
        "{} replaces the library attribute {!r}. Rename it if you need the attribute."
    )
    return message.format(subject, name)


def library_send(sm: Any) -> Any:
    """Return ``sm.send``, or the method behind it when an event took its name.

    A ``send()`` the user overrides still sees the events the library sends.
    """
    send = sm.send
    if not isinstance(send, Event):
        return send
    owner = next(
        cls
        for cls in type(sm).__mro__
        if "send" in vars(cls) and not isinstance(vars(cls)["send"], Event)
    )
    return vars(owner)["send"].__get__(sm, type(sm))
