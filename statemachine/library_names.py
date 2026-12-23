"""Names the library uses on a chart class or instance, and what a state or event may do to them.

Every state and event works by id. One named like a library attribute gets no attribute
shortcut, unless its name is listed as replaceable: those replaced the library attribute
before the policy existed, and still do.
"""

import warnings
from collections.abc import Iterable
from collections.abc import Mapping
from inspect import getattr_static
from typing import TYPE_CHECKING

from .event import Event
from .exceptions import NameClashWarning
from .i18n import _

if TYPE_CHECKING:
    from .factory import StateMachineMetaclass
    from .state import State

LIBRARY_NAMES = frozenset(
    {
        "TransitionNotAllowed",
        "_STATECHART_RE",
        "__format__",
        "__getstate__",
        "__init__",
        "__prepare__",
        "__repr__",
        "__setattr__",
        "__setstate__",
        "__statechart__",
        "_abstract",
        "_add_listener",
        "_build_configuration",
        "_callbacks",
        "_check",
        "_check_disconnected_state",
        "_check_final_states",
        "_check_reachable_final_states",
        "_check_trap_states",
        "_class_listeners",
        "_collect_class_listeners",
        "_config",
        "_engine",
        "_events",
        "_events_to_update",
        "_expand_docstring",
        "_get_engine",
        "_get_initial_configuration",
        "_graph",
        "_initials_by_document_order",
        "_listeners",
        "_loop_sleep_in_ms",
        "_processing_loop",
        "_protected_attrs",
        "_put_nonblocking",
        "_register_callbacks",
        "_repr_html_",
        "_repr_svg_",
        "_resolve_class_listeners",
        "_setup",
        "_single_initial_state",
        "_specs",
        "_update_event_references",
        "_warn_deprecated_attributes",
        "activate_initial_state",
        "active_listeners",
        "add_event",
        "add_from_attributes",
        "add_inherited",
        "add_listener",
        "add_state",
        "allow_event_without_transition",
        "allowed_events",
        "atomic_configuration_update",
        "bind_events_to",
        "cancel_event",
        "catch_errors_as_events",
        "configuration",
        "configuration_values",
        "current_state",
        "current_state_value",
        "enable_self_transition_entries",
        "enabled_events",
        "events",
        "final_states",
        "history_values",
        "id",
        "initial_state",
        "is_terminated",
        "listeners",
        "model",
        "name",
        "raise_",
        "send",
        "start_configuration_values",
        "state_field",
        "states",
        "states_map",
        "validate_disconnected_states",
        "validate_final_reachability",
        "validate_trap_states",
    }
)

_REPLACEABLE = frozenset(
    {
        "TransitionNotAllowed",
        "_STATECHART_RE",
        "_graph",
        "_loop_sleep_in_ms",
        "_repr_html_",
        "_repr_svg_",
        "active_listeners",
        "add_listener",
        "allow_event_without_transition",
        "allowed_events",
        "atomic_configuration_update",
        "bind_events_to",
        "cancel_event",
        "catch_errors_as_events",
        "configuration_values",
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

REPLACEABLE_BY_STATE = _REPLACEABLE | {"_events", "_events_to_update", "events", "final_states"}
REPLACEABLE_BY_EVENT = _REPLACEABLE | {"activate_initial_state", "send"}

_CLASS_SETTINGS = frozenset(
    {"validate_disconnected_states", "validate_final_reachability", "validate_trap_states"}
)
_INSTANCE_SETTINGS = frozenset(
    {"allow_event_without_transition", "atomic_configuration_update", "catch_errors_as_events"}
)


def apply_name_policy(
    chart: "StateMachineMetaclass", states: "Iterable[State]", events: "Mapping[str, Event]"
) -> None:
    """Warn about the names in a class body that clash with the library, and bind the
    replaceable ones.

    Args:
        chart: The class being created. Its class statement must be the caller's caller.
        states: The states the class body declares, at any depth.
        events: The events the class body declares, by the attribute name they ask for.
    """
    states = list(states)
    for state in states:
        _warn_children_without_shortcut(chart, state)
    for state in states:
        name = state.id
        if name not in LIBRARY_NAMES or not state._may_replace_library:
            continue
        state._may_replace_library = name in REPLACEABLE_BY_STATE and not isinstance(
            getattr_static(chart, name, None), property
        )
        _warn(
            chart,
            _("State {!r}").format(name),
            name,
            f"sm.states[{name!r}]",
            replaces=state._may_replace_library,
        )

    send_is_an_event = "send" in events or isinstance(getattr_static(chart, "send"), Event)
    for name, event in events.items():
        if name not in LIBRARY_NAMES:
            continue
        replaces = name in REPLACEABLE_BY_EVENT
        if replaces:
            setattr(chart, name, event)
        spelling = None if send_is_an_event else f"sm.send({event.id!r})"
        _warn(chart, _("Event {!r}").format(name), name, spelling, replaces=replaces)


def _warn_children_without_shortcut(chart: "StateMachineMetaclass", compound: "State") -> None:
    for child in (*compound.states, *compound.history):
        has_shortcut = not child.id or vars(compound).get(child.id) is child
        if child._may_replace_library and not has_shortcut:
            warnings.warn(
                _(
                    "State {name!r} of {chart} has the name of an attribute of every state, so "
                    "{compound!r} gets no {name!r} shortcut. Use sm.states[{name!r}]."
                ).format(name=child.id, chart=chart.__name__, compound=compound.id),
                NameClashWarning,
                stacklevel=4,
            )


def _warn(
    chart: "StateMachineMetaclass",
    subject: str,
    name: str,
    spelling: "str | None",
    replaces: bool,
) -> None:
    if not replaces and spelling is None:
        message = _(
            "{subject} of {chart} has the name of a library attribute, so {chart} gets no "
            "{name!r} shortcut. Rename the event 'send' to reach it by id."
        )
    elif not replaces:
        message = _(
            "{subject} of {chart} has the name of a library attribute, so {chart} gets no "
            "{name!r} shortcut. Use {spelling}."
        )
    elif spelling is None:
        message = _(
            "{subject} of {chart} replaces the library attribute {name!r}: sm.{name}(...) "
            "triggers the event. Rename the event if you need the attribute."
        )
    elif name in _INSTANCE_SETTINGS or (
        name in _CLASS_SETTINGS and not isinstance(getattr_static(chart, name), bool)
    ):
        message = _(
            "{subject} of {chart} replaces the library setting {name!r}, which is now read as "
            "enabled. Use {spelling} and rename it if you need the setting."
        )
    else:
        message = _(
            "{subject} of {chart} replaces the library attribute {name!r}. Use {spelling} and "
            "rename it if you need the attribute."
        )
    warnings.warn(
        message.format(subject=subject, chart=chart.__name__, name=name, spelling=spelling),
        NameClashWarning,
        stacklevel=4,
    )
