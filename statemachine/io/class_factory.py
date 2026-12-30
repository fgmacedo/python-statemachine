"""Build a :class:`~statemachine.statemachine.StateChart` class from a blueprint or dict.

This is the lowest layer of the IO stack: :func:`build_class_from_blueprint` compiles a
format-neutral :class:`~statemachine.blueprint.StateChartBlueprint` into a concrete
``StateChart`` subclass via :class:`~statemachine.factory.StateMachineMetaclass`.
:func:`create_machine_class_from_definition` adapts the public dictionary schema into a
:class:`~statemachine.blueprint.StateChartBlueprint` and delegates to the same compiler.
"""

from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any
from typing import Protocol
from typing import TypedDict
from typing import cast

from ..blueprint import _EXPANDED_EVENT_PREFIXES
from ..blueprint import CallbackBinding
from ..blueprint import EventSpec
from ..blueprint import HistoryBlueprint
from ..blueprint import StateBlueprint
from ..blueprint import StateChartBlueprint
from ..blueprint import StatePathRef
from ..blueprint import TransitionBlueprint
from ..blueprint import next_scope_id
from ..callbacks import CallbackGroup
from ..callbacks import CallbackPriority
from ..event import Event
from ..event import _expand_event_id
from ..exceptions import InvalidDefinition
from ..factory import StateMachineMetaclass
from ..i18n import _
from ..state import validate_donedata_final
from ..statemachine import StateChart
from ..utils import ensure_iterable


class ActionProtocol(Protocol):  # pragma: no cover
    def __call__(self, *args, **kwargs) -> Any: ...


class TransitionDict(TypedDict, total=False):
    target: "str | None"
    event: "str | Event | Sequence[str | Event] | None"
    internal: bool
    initial: bool
    validators: "str | ActionProtocol | Sequence[str | ActionProtocol]"
    cond: "str | ActionProtocol | Sequence[str | ActionProtocol]"
    unless: "str | ActionProtocol | Sequence[str | ActionProtocol]"
    on: "str | ActionProtocol | Sequence[str | ActionProtocol]"
    before: "str | ActionProtocol | Sequence[str | ActionProtocol]"
    after: "str | ActionProtocol | Sequence[str | ActionProtocol]"


TransitionsDict = dict["str | None", list[TransitionDict]]
TransitionsList = list[TransitionDict]


class BaseStateKwargs(TypedDict, total=False):
    name: str
    value: Any
    initial: bool
    final: bool
    parallel: bool
    enter: "str | ActionProtocol | Sequence[str | ActionProtocol]"
    exit: "str | ActionProtocol | Sequence[str | ActionProtocol]"
    invoke: Any
    donedata: "ActionProtocol | None"


class HistoryKwargs(TypedDict, total=False):
    name: str
    value: Any
    type: str


class HistoryDefinition(HistoryKwargs, total=False):
    on: TransitionsDict
    transitions: TransitionsList


class StateDefinition(BaseStateKwargs, total=False):
    states: dict[str, "StateDefinition"]
    history: dict[str, "HistoryDefinition"]
    on: TransitionsDict
    transitions: TransitionsList


_STATE_DEF_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "value",
        "initial",
        "final",
        "parallel",
        "enter",
        "exit",
        "invoke",
        "donedata",
        "states",
        "history",
        "on",
        "transitions",
    }
)
_HISTORY_DEF_KEYS: frozenset[str] = frozenset({"name", "value", "type", "on", "transitions"})
_TRANSITION_DEF_KEYS: frozenset[str] = frozenset(
    {
        "target",
        "event",
        "internal",
        "initial",
        "validators",
        "cond",
        "unless",
        "on",
        "before",
        "after",
    }
)


_TRANSITION_CALLBACK_KEYS: frozenset[str] = frozenset(
    {"validators", "cond", "unless", "before", "on", "after"}
)
_STATE_CALLBACK_KEYS: frozenset[str] = frozenset({"enter", "exit", "invoke", "donedata"})


def _check_unknown_keys(
    mapping: Mapping[str, Any], allowed: frozenset[str], kind: str, owner: str
) -> None:
    if not (mapping.keys() <= allowed):
        names = ", ".join(sorted(mapping.keys() - allowed))
        raise InvalidDefinition(f"Unknown key(s) in {kind} '{owner}': {names}.")


def _collect_paths(
    states: Mapping[str, Mapping[str, Any]],
    prefix: tuple[str, ...],
    id_to_path: "dict[str, tuple[str, ...] | None]",
) -> None:
    for state_id, state_def in states.items():
        path = (*prefix, state_id)
        id_to_path[state_id] = None if state_id in id_to_path else path
        inner_states = state_def.get("states")
        if inner_states:
            _collect_paths(inner_states, path, id_to_path)
        inner_history = state_def.get("history")
        if inner_history:
            for hist_id in inner_history:
                h_path = (*path, hist_id)
                id_to_path[hist_id] = None if hist_id in id_to_path else h_path


def _callback_bindings(
    value: Any,
    group: CallbackGroup,
    *,
    expected_value: "bool | None" = None,
) -> list[CallbackBinding]:
    return [
        CallbackBinding(
            group=group,
            func=item,
            priority=CallbackPriority.INLINE,
            expected_value=expected_value,
        )
        for item in ensure_iterable(value)
    ]


def _lookup_target_ref(tid: str, id_to_path: "dict[str, tuple[str, ...] | None]") -> StatePathRef:
    if tid not in id_to_path:
        raise InvalidDefinition(f"Unknown target state '{tid}'.")
    path = id_to_path[tid]
    if path is None:
        raise InvalidDefinition(f"Ambiguous target state '{tid}'.")
    return StatePathRef(path)


def _resolve_target_refs(
    target_state_id: "str | None", id_to_path: "dict[str, tuple[str, ...] | None]"
) -> tuple[StatePathRef, ...]:
    if not target_state_id:
        return ()
    if " " not in target_state_id:
        return (_lookup_target_ref(target_state_id, id_to_path),)
    return tuple(_lookup_target_ref(tid, id_to_path) for tid in target_state_id.split())


def _append_transition_event_item(
    item: Any, raw_parts: list[str], inline_specs: list[EventSpec]
) -> None:
    if isinstance(item, Event):
        if not item._has_real_id:
            raise InvalidDefinition(
                _(
                    "An event in a transition has no id. Give it one with "
                    "`Event(id=...)`, or bind it to a name in the class body."
                )
            )
        for part in item.id.split():
            raw_parts.append(part)
            inline_specs.append(
                EventSpec(
                    id=part,
                    name=item._explicit_name,
                    delay=item._explicit_delay,
                    internal=item._explicit_internal,
                )
            )
    else:
        raw_parts.extend(str(item).split())


def _resolve_dict_transition_events(
    event_name: "str | None", t_event: Any
) -> tuple[tuple[str, ...], tuple[EventSpec, ...]]:
    if t_event is None:
        if event_name is None:
            return (), ()
        if " " not in event_name:
            if not event_name.startswith(_EXPANDED_EVENT_PREFIXES):
                return (event_name,), ()
            return tuple(_expand_event_id(event_name)), ()
    raw_parts: list[str] = []
    inline_specs: list[EventSpec] = []
    if event_name is not None:
        for part in event_name.split():
            raw_parts.extend(_expand_event_id(part))
    if t_event is not None:
        for item in ensure_iterable(t_event):
            _append_transition_event_item(item, raw_parts, inline_specs)
    return tuple(dict.fromkeys(raw_parts)), tuple(inline_specs)


def _extract_transition_callbacks(t_data: TransitionDict) -> tuple[CallbackBinding, ...]:
    if t_data.keys().isdisjoint(_TRANSITION_CALLBACK_KEYS):
        return ()
    callbacks: list[CallbackBinding] = []
    if (val := t_data.get("validators")) is not None:
        callbacks.extend(_callback_bindings(val, CallbackGroup.VALIDATOR))
    if (val := t_data.get("cond")) is not None:
        callbacks.extend(_callback_bindings(val, CallbackGroup.COND, expected_value=True))
    if (val := t_data.get("unless")) is not None:
        callbacks.extend(_callback_bindings(val, CallbackGroup.COND, expected_value=False))
    if (val := t_data.get("before")) is not None:
        callbacks.extend(_callback_bindings(val, CallbackGroup.BEFORE))
    if (val := t_data.get("on")) is not None:
        callbacks.extend(_callback_bindings(val, CallbackGroup.ON))
    if (val := t_data.get("after")) is not None:
        callbacks.extend(_callback_bindings(val, CallbackGroup.AFTER))
    return tuple(callbacks)


def _extract_state_callbacks(
    raw_def: Mapping[str, Any], is_final: bool
) -> tuple[CallbackBinding, ...]:
    if raw_def.keys().isdisjoint(_STATE_CALLBACK_KEYS):
        return ()
    callbacks: list[CallbackBinding] = []
    if (val := raw_def.get("enter")) is not None:
        callbacks.extend(_callback_bindings(val, CallbackGroup.ENTER))
    if (val := raw_def.get("exit")) is not None:
        callbacks.extend(_callback_bindings(val, CallbackGroup.EXIT))
    if (val := raw_def.get("invoke")) is not None:
        callbacks.extend(_callback_bindings(val, CallbackGroup.INVOKE))
    donedata = raw_def.get("donedata")
    if donedata is not None:
        validate_donedata_final(is_final)
        callbacks.extend(_callback_bindings(donedata, CallbackGroup.ENTER))
    return tuple(callbacks)


def _build_transitions_from_dict(
    source_path: tuple[str, ...],
    on_dict: Mapping[str | None, list[TransitionDict]],
    trans_list: list[TransitionDict],
    *,
    id_to_path: "dict[str, tuple[str, ...] | None]",
    scope_id: int,
) -> tuple[TransitionBlueprint, ...]:
    grouped: Any = on_dict.items()
    if trans_list:
        grouped = [*grouped, (None, trans_list)]

    source_ref = StatePathRef(source_path)
    owner = ".".join(source_path)
    result: list[TransitionBlueprint] = []
    for event_name, transitions_data in grouped:
        for t_data in transitions_data:
            _check_unknown_keys(t_data, _TRANSITION_DEF_KEYS, "transition on state", owner)
            events, inline_specs = _resolve_dict_transition_events(event_name, t_data.get("event"))
            result.append(
                TransitionBlueprint(
                    source=source_ref,
                    targets=_resolve_target_refs(t_data.get("target"), id_to_path),
                    events=events,
                    inline_event_specs=inline_specs,
                    internal=bool(t_data.get("internal", False)),
                    initial=bool(t_data.get("initial", False)),
                    callbacks=_extract_transition_callbacks(t_data),
                    scope_id=scope_id,
                )
            )
    return tuple(result)


def _build_history_blueprints(
    inner_history_def: Mapping[str, Mapping[str, Any]],
    *,
    path: tuple[str, ...],
    id_to_path: "dict[str, tuple[str, ...] | None]",
    child_scope: int,
) -> tuple[HistoryBlueprint, ...]:
    histories: list[HistoryBlueprint] = []
    for hist_id, h_def in inner_history_def.items():
        _check_unknown_keys(h_def, _HISTORY_DEF_KEYS, "history state", hist_id)
        h_on = h_def.get("on")
        h_trans_list = h_def.get("transitions")
        h_trans = (
            _build_transitions_from_dict(
                (*path, hist_id),
                h_on or {},
                h_trans_list or [],
                id_to_path=id_to_path,
                scope_id=child_scope,
            )
            if (h_on or h_trans_list)
            else ()
        )
        histories.append(
            HistoryBlueprint(
                id=hist_id,
                name=h_def.get("name", ""),
                value=h_def.get("value"),
                type=h_def.get("type", "shallow"),
                transitions=h_trans,
            )
        )
    return tuple(histories)


def _build_state_blueprints(
    states: Mapping[str, Mapping[str, Any]],
    *,
    prefix: tuple[str, ...],
    id_to_path: "dict[str, tuple[str, ...] | None]",
    parent_scope: int,
) -> tuple[tuple[StateBlueprint, ...], list[TransitionBlueprint]]:
    result_states: list[StateBlueprint] = []
    collected_transitions: list[TransitionBlueprint] = []
    parent_origin = frozenset({parent_scope})

    for state_id, raw_def in states.items():
        _check_unknown_keys(raw_def, _STATE_DEF_KEYS, "state", state_id)
        path = (*prefix, state_id)
        inner_states_def = raw_def.get("states")
        inner_history_def = raw_def.get("history")
        child_scope: "int | None" = (
            next_scope_id() if (inner_states_def or inner_history_def) else None
        )

        if inner_states_def:
            assert child_scope is not None
            child_states, child_transitions = _build_state_blueprints(
                inner_states_def,
                prefix=path,
                id_to_path=id_to_path,
                parent_scope=child_scope,
            )
        else:
            child_states = ()
            child_transitions = []

        if inner_history_def:
            assert child_scope is not None
            histories = _build_history_blueprints(
                inner_history_def,
                path=path,
                id_to_path=id_to_path,
                child_scope=child_scope,
            )
        else:
            histories = ()

        on_dict = raw_def.get("on")
        trans_list = raw_def.get("transitions")
        if on_dict or trans_list:
            own_transitions = _build_transitions_from_dict(
                path,
                on_dict or {},
                trans_list or [],
                id_to_path=id_to_path,
                scope_id=parent_scope,
            )
            collected_transitions.extend(own_transitions)

        is_final = bool(raw_def.get("final", False))
        callbacks = _extract_state_callbacks(raw_def, is_final)
        if child_scope is None:
            result_states.append(
                StateBlueprint._make_leaf(
                    state_id,
                    name=raw_def.get("name", ""),
                    value=raw_def.get("value"),
                    initial=bool(raw_def.get("initial", False)),
                    final=is_final,
                    parallel=bool(raw_def.get("parallel", False)),
                    callbacks=callbacks,
                    token=None,
                    origin_scopes=parent_origin,
                )
            )
        else:
            result_states.append(
                StateBlueprint(
                    id=state_id,
                    name=raw_def.get("name", ""),
                    value=raw_def.get("value"),
                    initial=bool(raw_def.get("initial", False)),
                    final=is_final,
                    parallel=bool(raw_def.get("parallel", False)),
                    states=child_states,
                    history=tuple(histories),
                    transitions=tuple(child_transitions),
                    callbacks=callbacks,
                    scope_id=child_scope,
                    origin_scopes=parent_origin,
                )
            )

    return tuple(result_states), collected_transitions


def blueprint_from_definition(
    name: str,
    states: Mapping[str, "BaseStateKwargs | StateDefinition"],
    **definition: Any,
) -> StateChartBlueprint:
    """Lower a dictionary statechart definition into an immutable :class:`StateChartBlueprint`."""
    id_to_path: "dict[str, tuple[str, ...] | None]" = {}
    _collect_paths(cast("Mapping[str, Mapping[str, Any]]", states), (), id_to_path)

    root_scope = next_scope_id()
    top_states, top_transitions = _build_state_blueprints(
        cast("Mapping[str, Mapping[str, Any]]", states),
        prefix=(),
        id_to_path=id_to_path,
        parent_scope=root_scope,
    )

    root_bp = StateBlueprint(
        id="__root__",
        name=name,
        states=top_states,
        transitions=tuple(top_transitions),
        scope_id=root_scope,
        origin_scopes=frozenset({root_scope}),
    )

    return StateChartBlueprint(
        name=name,
        root=root_bp,
        start_configuration_values=tuple(definition.get("start_configuration_values", ())),
        validate_disconnected_states=definition.get("validate_disconnected_states", True),
        validate_trap_states=definition.get("validate_trap_states", True),
        validate_final_reachability=definition.get("validate_final_reachability", True),
        validate_callback_name_conflicts=definition.get("validate_callback_name_conflicts", True),
        allow_empty_regions=definition.get("allow_empty_regions", False),
    )


def validate_base_class(base_class: Any) -> "type[StateChart]":
    if not (isinstance(base_class, type) and issubclass(base_class, StateChart)):
        raise TypeError(f"base_class must be a StateChart subclass, got {base_class!r}.")
    return base_class


def build_class_from_blueprint(
    blueprint: StateChartBlueprint,
    extra_attrs: "Mapping[str, Any] | None" = None,
    *,
    register: bool = True,
    base_class: "type[StateChart]" = StateChart,
) -> "type[StateChart]":
    """Compile a :class:`StateChartBlueprint` into a concrete :class:`StateChart` subclass."""
    validated_base = validate_base_class(base_class)
    attrs: dict[str, Any] = {
        **(extra_attrs or {}),
        "validate_disconnected_states": blueprint.validate_disconnected_states,
        "validate_trap_states": blueprint.validate_trap_states,
        "validate_final_reachability": blueprint.validate_final_reachability,
        "validate_callback_name_conflicts": blueprint.validate_callback_name_conflicts,
        "allow_empty_regions": blueprint.allow_empty_regions,
        "_pre_blueprint": blueprint,
    }
    if blueprint.start_configuration_values:
        attrs["start_configuration_values"] = list(blueprint.start_configuration_values)
    return cast(
        "type[StateChart]",
        StateMachineMetaclass(blueprint.name, (validated_base,), attrs, register=register),
    )


def create_machine_class_from_definition(
    name: str,
    states: Mapping[str, "BaseStateKwargs | StateDefinition"],
    *,
    base_class: "type[StateChart]" = StateChart,
    **definition,
) -> "type[StateChart]":
    """Create a StateChart class dynamically from a dictionary definition.

    Args:
        name: The class name for the generated state machine.
        states: A mapping of state IDs to state definitions. Each state definition
            can include ``initial``, ``final``, ``parallel``, ``name``, ``value``,
            ``enter``/``exit`` callbacks, ``donedata``, nested ``states``,
            ``history``, and transitions via ``on`` (event-triggered) or
            ``transitions`` (eventless).
        base_class: Base class for the generated machine (default :class:`StateChart`;
            e.g. :class:`~statemachine.UMLStateMachine` or :class:`~statemachine.StateMachine`).
        **definition: Additional keyword arguments passed to the metaclass
            (e.g., ``validate_final_reachability=False``).

    Returns:
        A new StateChart subclass configured with the given states and transitions.

    Example:

    >>> machine = create_machine_class_from_definition(
    ...     "TrafficLightMachine",
    ...     **{
    ...         "states": {
    ...             "green": {"initial": True, "on": {"change": [{"target": "yellow"}]}},
    ...             "yellow": {"on": {"change": [{"target": "red"}]}},
    ...             "red": {"on": {"change": [{"target": "green"}]}},
    ...         },
    ...     }
    ... )

    """
    validated_base = validate_base_class(base_class)
    blueprint = blueprint_from_definition(
        name,
        states,
        **{"allow_empty_regions": validated_base.allow_empty_regions, **definition},
    )
    return build_class_from_blueprint(blueprint, definition, base_class=validated_base)
