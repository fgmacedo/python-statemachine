"""Build a :class:`~statemachine.statemachine.StateChart` class from a dict definition.

This is the lowest layer of the IO stack: it turns a plain mapping (the ``TransitionDict`` /
``StateDefinition`` schema declared here) into a concrete ``StateChart`` subclass via the
:class:`~statemachine.factory.StateMachineMetaclass`. The higher layers (the format readers,
the :class:`~statemachine.io.builder.DefinitionBuilder`, the
:class:`~statemachine.io.interpreter.Interpreter`) compile their neutral IR down to this
schema and call :func:`create_machine_class_from_definition`.

It depends only on the core (``factory``/``state``/``statemachine``/``transition``), never on
the loader stack, so importing it never triggers an import cycle.
"""

from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any
from typing import Protocol
from typing import TypedDict
from typing import cast

from ..class_body import ClassBody
from ..event import Event
from ..factory import StateMachineMetaclass
from ..library_names import LIBRARY_NAMES
from ..state import HistoryState
from ..state import State
from ..statemachine import StateChart
from ..transition import Transition
from ..transition_list import TransitionList


class ActionProtocol(Protocol):  # pragma: no cover
    def __call__(self, *args, **kwargs) -> Any: ...


class TransitionDict(TypedDict, total=False):
    target: "str | None"
    event: "str | None"
    internal: bool
    initial: bool
    validators: "str | ActionProtocol | Sequence[str] | Sequence[ActionProtocol]"
    cond: "str | ActionProtocol | Sequence[str] | Sequence[ActionProtocol]"
    unless: "str | ActionProtocol | Sequence[str] | Sequence[ActionProtocol]"
    on: "str | ActionProtocol | Sequence[str] | Sequence[ActionProtocol]"
    before: "str | ActionProtocol | Sequence[str] | Sequence[ActionProtocol]"
    after: "str | ActionProtocol | Sequence[str] | Sequence[ActionProtocol]"


TransitionsDict = dict["str | None", list[TransitionDict]]
TransitionsList = list[TransitionDict]


class BaseStateKwargs(TypedDict, total=False):
    name: str
    value: Any
    initial: bool
    final: bool
    parallel: bool
    enter: "str | ActionProtocol | Sequence[str] | Sequence[ActionProtocol]"
    exit: "str | ActionProtocol | Sequence[str] | Sequence[ActionProtocol]"
    donedata: "ActionProtocol | None"


class StateKwargs(BaseStateKwargs, total=False):
    states: list[State]
    history: list[HistoryState]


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


def _document_events(ids: "str | None") -> "list[Event] | None":
    return None if ids is None else [Event(id=id)._as_data() for id in ids.split(" ")]


def _parse_history(
    states: Mapping[str, "HistoryKwargs |HistoryDefinition"],
) -> tuple[dict[str, HistoryState], dict[str, dict]]:
    states_instances: dict[str, HistoryState] = {}
    events_definitions: dict[str, dict] = {}
    for state_id, state_definition in states.items():
        state_definition = cast(HistoryDefinition, state_definition)
        transition_defs = state_definition.pop("on", {})
        transition_list = state_definition.pop("transitions", [])
        if transition_list:
            transition_defs[None] = transition_list

        if transition_defs:
            events_definitions[state_id] = transition_defs

        state_definition = cast(HistoryKwargs, state_definition)
        states_instances[state_id] = history = HistoryState(**state_definition)
        history._id_is_data = True

    return (states_instances, events_definitions)


def _parse_states(
    states: Mapping[str, "BaseStateKwargs | StateDefinition"],
) -> tuple[dict[str, State], dict[str, State], list[tuple[State, dict]]]:
    """Return the states of this level, the states of every level, and each source of
    transitions with its definitions."""
    level: dict[str, State] = {}
    states_instances: dict[str, State] = {}
    events_definitions: list[tuple[State, dict]] = []

    for state_id, state_definition in states.items():
        # Process nested states. Replaces `states` as a definition by a list of `State` instances.
        state_definition = cast(StateDefinition, state_definition)

        # pop the nested states, history and transitions definitions
        inner_states_defs: dict[str, StateDefinition] = state_definition.pop("states", {})
        inner_history_defs: dict[str, HistoryDefinition] = state_definition.pop("history", {})
        transition_defs = state_definition.pop("on", {})
        transition_list = state_definition.pop("transitions", [])
        if transition_list:
            transition_defs[None] = transition_list

        if inner_states_defs:
            inner_level, inner_states, inner_events = _parse_states(inner_states_defs)
            state_definition["states"] = list(inner_level.values())  # type: ignore
            states_instances.update(inner_states)
            events_definitions.extend(inner_events)

        if inner_history_defs:
            inner_history, history_events = _parse_history(inner_history_defs)
            state_definition["history"] = [  # type: ignore
                history._set_id(history_id) for history_id, history in inner_history.items()
            ]
            states_instances.update(inner_history)
            events_definitions.extend(
                (inner_history[history_id], defs) for history_id, defs in history_events.items()
            )

        state = State(**cast(BaseStateKwargs, state_definition))._set_id(state_id)
        state._id_is_data = True
        level[state_id] = states_instances[state_id] = state
        events_definitions.append((state, transition_defs))

    return (level, states_instances, events_definitions)


def create_machine_class_from_definition(
    name: str, states: Mapping[str, "StateKwargs | StateDefinition"], **definition
) -> "type[StateChart]":  # noqa: C901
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
    top_level_states, states_instances, events_definitions = _parse_states(states)

    events: dict[str, TransitionList] = {}
    for source, state_events in events_definitions:
        for event_name, transitions_data in state_events.items():
            for transition_data in transitions_data:
                target_state_id = transition_data["target"]
                transition_event_name = transition_data.get("event")
                if event_name is not None and transition_event_name is not None:
                    transition_event_name = f"{event_name} {transition_event_name}"
                elif event_name is not None:
                    transition_event_name = event_name

                transition_kwargs = {
                    "event": _document_events(transition_event_name),
                    "internal": transition_data.get("internal"),
                    "initial": transition_data.get("initial"),
                    "validators": transition_data.get("validators"),
                    "cond": transition_data.get("cond"),
                    "unless": transition_data.get("unless"),
                    "on": transition_data.get("on"),
                    "before": transition_data.get("before"),
                    "after": transition_data.get("after"),
                }

                # Handle multi-target transitions (space-separated target IDs)
                if target_state_id and isinstance(target_state_id, str) and " " in target_state_id:
                    target_ids = target_state_id.split()
                    targets = [states_instances[tid] for tid in target_ids]
                    t = Transition(source, target=targets, **transition_kwargs)
                    source.transitions.add_transitions(t)
                    transition = TransitionList([t])
                else:
                    target = states_instances[target_state_id] if target_state_id else None
                    transition = source.to(target, **transition_kwargs)

                if event_name in events:
                    events[event_name] |= transition
                elif event_name is not None:
                    events[event_name] = transition

    body = ClassBody(name, data=(top_level_states, events))
    body.update(
        (key, value)
        for key, value in definition.items()
        if key in LIBRARY_NAMES or not (key in top_level_states or key in events)
    )
    return StateMachineMetaclass(name, (StateChart,), body)  # type: ignore[return-value]
