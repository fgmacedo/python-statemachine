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

from ..blueprint import CallbackBinding
from ..blueprint import HistoryBlueprint
from ..blueprint import StateBlueprint
from ..blueprint import StateChartBlueprint
from ..blueprint import StatePathRef
from ..blueprint import TransitionBlueprint
from ..blueprint import next_scope_id
from ..callbacks import CallbackGroup
from ..callbacks import CallbackPriority
from ..event import _expand_event_id
from ..exceptions import InvalidDefinition
from ..factory import StateMachineMetaclass
from ..invoke import normalize_invoke_callbacks
from ..statemachine import StateChart
from ..utils import ensure_iterable


class ActionProtocol(Protocol):  # pragma: no cover
    def __call__(self, *args, **kwargs) -> Any: ...


class TransitionDict(TypedDict, total=False):
    target: "str | None"
    event: "str | None"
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


def _collect_paths(
    states: Mapping[str, Mapping[str, Any]],
    prefix: tuple[str, ...],
    id_to_path: dict[str, tuple[str, ...]],
) -> None:
    for state_id, state_def in states.items():
        path = (*prefix, state_id)
        id_to_path[state_id] = path
        inner_states = state_def.get("states")
        if inner_states:
            _collect_paths(inner_states, path, id_to_path)
        inner_history = state_def.get("history")
        if inner_history:
            for hist_id in inner_history:
                id_to_path[hist_id] = (*path, hist_id)


def _callback_bindings(
    value: Any,
    group: CallbackGroup,
    *,
    expected_value: "bool | None" = None,
) -> list[CallbackBinding]:
    if value is None:
        return []
    return [
        CallbackBinding(
            group=group,
            func=item,
            priority=CallbackPriority.INLINE,
            expected_value=expected_value,
        )
        for item in ensure_iterable(value)
    ]


def _resolve_target_refs(
    target_state_id: "str | None", id_to_path: dict[str, tuple[str, ...]]
) -> tuple[StatePathRef, ...]:
    if not target_state_id:
        return ()
    target_ids = target_state_id.split() if " " in target_state_id else [target_state_id]
    refs: list[StatePathRef] = []
    for tid in target_ids:
        if tid not in id_to_path:
            raise InvalidDefinition(f"Unknown target state '{tid}'.")
        refs.append(StatePathRef(id_to_path[tid]))
    return tuple(refs)


def _build_transitions_from_dict(
    source_path: tuple[str, ...],
    on_dict: Mapping[str | None, list[TransitionDict]],
    trans_list: list[TransitionDict],
    *,
    id_to_path: dict[str, tuple[str, ...]],
    scope_id: int,
) -> tuple[TransitionBlueprint, ...]:
    grouped: list[tuple[str | None, list[TransitionDict]]] = list(on_dict.items())
    if trans_list:
        grouped.append((None, trans_list))

    result: list[TransitionBlueprint] = []
    for event_name, transitions_data in grouped:
        for t_data in transitions_data:
            t_event = t_data.get("event")
            raw_parts: list[str] = []
            if event_name is not None:
                for part in event_name.split():
                    raw_parts.extend(_expand_event_id(part))
            if t_event is not None:
                raw_parts.extend(t_event.split())
            events = tuple(dict.fromkeys(raw_parts))

            callbacks: list[CallbackBinding] = []
            callbacks.extend(_callback_bindings(t_data.get("validators"), CallbackGroup.VALIDATOR))
            callbacks.extend(
                _callback_bindings(t_data.get("cond"), CallbackGroup.COND, expected_value=True)
            )
            callbacks.extend(
                _callback_bindings(t_data.get("unless"), CallbackGroup.COND, expected_value=False)
            )
            callbacks.extend(_callback_bindings(t_data.get("before"), CallbackGroup.BEFORE))
            callbacks.extend(_callback_bindings(t_data.get("on"), CallbackGroup.ON))
            callbacks.extend(_callback_bindings(t_data.get("after"), CallbackGroup.AFTER))

            result.append(
                TransitionBlueprint(
                    source=StatePathRef(source_path),
                    targets=_resolve_target_refs(t_data.get("target"), id_to_path),
                    events=events,
                    internal=bool(t_data.get("internal", False)),
                    initial=bool(t_data.get("initial", False)),
                    callbacks=tuple(callbacks),
                    scope_id=scope_id,
                )
            )
    return tuple(result)


def _build_state_blueprints(
    states: Mapping[str, Mapping[str, Any]],
    *,
    prefix: tuple[str, ...],
    id_to_path: dict[str, tuple[str, ...]],
    parent_scope: int,
) -> tuple[tuple[StateBlueprint, ...], list[TransitionBlueprint]]:
    result_states: list[StateBlueprint] = []
    collected_transitions: list[TransitionBlueprint] = []

    for state_id, raw_def in states.items():
        path = (*prefix, state_id)
        child_scope = next_scope_id()

        inner_states_def = raw_def.get("states") or {}
        inner_history_def = raw_def.get("history") or {}
        on_dict = raw_def.get("on") or {}
        trans_list = raw_def.get("transitions") or []

        child_states, child_transitions = _build_state_blueprints(
            inner_states_def,
            prefix=path,
            id_to_path=id_to_path,
            parent_scope=child_scope,
        )

        histories: list[HistoryBlueprint] = []
        for hist_id, h_def in inner_history_def.items():
            h_path = (*path, hist_id)
            h_trans = _build_transitions_from_dict(
                h_path,
                h_def.get("on") or {},
                h_def.get("transitions") or [],
                id_to_path=id_to_path,
                scope_id=child_scope,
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

        own_transitions = _build_transitions_from_dict(
            path,
            on_dict,
            trans_list,
            id_to_path=id_to_path,
            scope_id=parent_scope,
        )
        collected_transitions.extend(own_transitions)

        callbacks: list[CallbackBinding] = []
        callbacks.extend(_callback_bindings(raw_def.get("enter"), CallbackGroup.ENTER))
        callbacks.extend(_callback_bindings(raw_def.get("exit"), CallbackGroup.EXIT))
        callbacks.extend(
            _callback_bindings(
                normalize_invoke_callbacks(raw_def.get("invoke")), CallbackGroup.INVOKE
            )
        )
        donedata = raw_def.get("donedata")
        is_final = bool(raw_def.get("final", False))
        if donedata is not None:
            if not is_final:
                raise InvalidDefinition("'donedata' can only be specified on final states.")
            callbacks.extend(_callback_bindings(donedata, CallbackGroup.ENTER))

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
                callbacks=tuple(callbacks),
                scope_id=child_scope,
                origin_scopes=frozenset({parent_scope}),
            )
        )

    return tuple(result_states), collected_transitions


def blueprint_from_definition(
    name: str,
    states: Mapping[str, "BaseStateKwargs | StateDefinition"],
    **definition: Any,
) -> StateChartBlueprint:
    """Lower a dictionary statechart definition into an immutable :class:`StateChartBlueprint`."""
    id_to_path: dict[str, tuple[str, ...]] = {}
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
    )


def build_class_from_blueprint(
    blueprint: StateChartBlueprint, **extra_attrs: Any
) -> "type[StateChart]":
    """Compile a :class:`StateChartBlueprint` into a concrete :class:`StateChart` subclass."""
    attrs: dict[str, Any] = {
        **extra_attrs,
        "validate_disconnected_states": blueprint.validate_disconnected_states,
        "validate_trap_states": blueprint.validate_trap_states,
        "validate_final_reachability": blueprint.validate_final_reachability,
        "_pre_blueprint": blueprint,
    }
    if blueprint.start_configuration_values:
        attrs["start_configuration_values"] = list(blueprint.start_configuration_values)
    return cast("type[StateChart]", StateMachineMetaclass(blueprint.name, (StateChart,), attrs))


def create_machine_class_from_definition(
    name: str, states: Mapping[str, "BaseStateKwargs | StateDefinition"], **definition
) -> "type[StateChart]":
    """Create a StateChart class dynamically from a dictionary definition.

    Args:
        name: The class name for the generated state machine.
        states: A mapping of state IDs to state definitions. Each state definition
            can include ``initial``, ``final``, ``parallel``, ``name``, ``value``,
            ``enter``/``exit`` callbacks, ``donedata``, nested ``states``,
            ``history``, and transitions via ``on`` (event-triggered) or
            ``transitions`` (eventless).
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
    blueprint = blueprint_from_definition(name, states, **definition)
    return build_class_from_blueprint(blueprint, **definition)
