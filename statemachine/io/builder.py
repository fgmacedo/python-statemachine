"""Compile the neutral IO IR into a :class:`~statemachine.blueprint.StateChartBlueprint`.

:class:`DefinitionBuilder` translates a :class:`~statemachine.io.model.StateMachineDefinition`
by compiling guards, executable content, datamodel initializers, and invokers through an
:class:`~statemachine.io.evaluators.Evaluator` (secure by default), then delegates structural
blueprint construction to :func:`~statemachine.io.class_factory.blueprint_from_definition`.

It is format-neutral and runtime-agnostic: anything that is a runtime concern
(system-variable injection, the invoke bootstrap, building invokers) is requested from a
:class:`RuntimeHooks` collaborator, so the builder never imports the concrete runtime and
there is no import cycle.
"""

from typing import Any
from typing import Protocol

from ..blueprint import StateChartBlueprint
from .actions import DoneDataCallable
from .actions import ExecuteBlock
from .actions import Guard
from .actions import create_datamodel_action_callable
from .class_factory import HistoryDefinition
from .class_factory import StateDefinition
from .class_factory import TransitionDict
from .class_factory import TransitionsList
from .class_factory import blueprint_from_definition
from .evaluators import Evaluator
from .model import HistoryState
from .model import InvokeDefinition
from .model import State
from .model import StateMachineDefinition
from .model import Transition


class RuntimeHooks(Protocol):
    """Runtime concerns the builder delegates back to the interpreter."""

    def initial_enter_prefix(
        self, is_invoked: bool
    ) -> list:  # pragma: no cover - structural Protocol
        """Callbacks to insert at the front of the initial state's ``enter`` list."""
        ...

    def definition_kwargs(self, definition) -> dict:  # pragma: no cover - structural Protocol
        """Extra class attributes for the compiled statechart (e.g. ``prepare_event``)."""
        ...

    def make_invoker(
        self, invoke_def: InvokeDefinition
    ) -> Any:  # pragma: no cover - structural Protocol
        """Build the invoke handler for an ``<invoke>`` definition."""
        ...


class DefinitionBuilder:
    """Translates the neutral IO IR into a :class:`StateChartBlueprint`."""

    def __init__(self, *, evaluator: Evaluator, hooks: RuntimeHooks):
        self._evaluator = evaluator
        self._hooks = hooks

    def build_blueprint(
        self, definition: StateMachineDefinition, *, name: str, is_invoked: bool
    ) -> tuple[StateChartBlueprint, dict[str, Any]]:
        """Compile ``definition`` into ``(StateChartBlueprint, extra_class_attrs)``."""
        datamodel_names = (
            frozenset(item.id for item in definition.datamodel.data)
            if definition.datamodel
            else frozenset()
        )
        states_dict = self._process_states(definition.states, datamodel_names)

        init_prefix: list[Any] = list(self._hooks.initial_enter_prefix(is_invoked))
        if definition.datamodel:
            datamodel = create_datamodel_action_callable(definition.datamodel, self._evaluator)
            if datamodel:  # pragma: no branch – parse guarantees non-empty
                init_prefix.append(datamodel)

        if init_prefix and states_dict:
            initial_state = next(
                (s for s in states_dict.values() if s.get("initial")),
                next(iter(states_dict.values())),
            )
            existing_enter = initial_state.get("enter")
            initial_state["enter"] = (
                [*init_prefix, *existing_enter]
                if isinstance(existing_enter, list)
                else init_prefix
            )

        extra_kwargs = dict(self._hooks.definition_kwargs(definition))
        blueprint = blueprint_from_definition(
            name,
            states_dict,
            start_configuration_values=extra_kwargs.get("start_configuration_values", ()),
            validate_disconnected_states=extra_kwargs.get("validate_disconnected_states", False),
            validate_trap_states=extra_kwargs.get("validate_trap_states", False),
            validate_final_reachability=extra_kwargs.get("validate_final_reachability", False),
            allow_empty_regions=extra_kwargs.get("allow_empty_regions", False),
        )
        return blueprint, extra_kwargs

    def _process_history(
        self, history: dict[str, HistoryState], datamodel_names: frozenset[str]
    ) -> dict[str, HistoryDefinition]:
        states_dict: dict[str, HistoryDefinition] = {}
        for state_id, state in history.items():
            state_dict = HistoryDefinition(type=state.type)
            if state.transitions:
                state_dict["transitions"] = self._process_transitions(
                    state.transitions, datamodel_names
                )
            states_dict[state_id] = state_dict
        return states_dict

    def _process_states(
        self, states: dict[str, State], datamodel_names: frozenset[str]
    ) -> dict[str, StateDefinition]:
        return {
            state_id: self._process_state(state, datamodel_names)
            for state_id, state in states.items()
        }

    def _process_state(self, state: State, datamodel_names: frozenset[str]) -> StateDefinition:  # noqa: C901
        state_dict = StateDefinition()
        if state.initial:
            state_dict["initial"] = True
        if state.final:
            state_dict["final"] = True
        if state.parallel:
            state_dict["parallel"] = True

        enter_callables: list[Any] = [
            ExecuteBlock(content, self._evaluator)
            for content in state.onentry
            if not content.is_empty
        ]
        enter_callables.extend(self._validate_refs(state.enter_refs))
        if enter_callables:
            state_dict["enter"] = enter_callables
        if state.final and state.donedata:
            state_dict["donedata"] = DoneDataCallable(state.donedata, self._evaluator)

        exit_callables: list[Any] = [
            ExecuteBlock(content, self._evaluator)
            for content in state.onexit
            if not content.is_empty
        ]
        exit_callables.extend(self._validate_refs(state.exit_refs))
        if exit_callables:
            state_dict["exit"] = exit_callables

        if state.transitions:
            state_dict["transitions"] = self._process_transitions(
                state.transitions, datamodel_names
            )

        if state.invocations:
            state_dict["invoke"] = [self._hooks.make_invoker(inv) for inv in state.invocations]

        if state.states:
            state_dict["states"] = self._process_states(state.states, datamodel_names)

        if state.history:
            state_dict["history"] = self._process_history(state.history, datamodel_names)

        return state_dict

    def _process_transitions(
        self, transitions: list[Transition], datamodel_names: frozenset[str]
    ) -> TransitionsList:
        result: TransitionsList = []
        for transition in transitions:
            transition_dict: TransitionDict = {
                "event": transition.event or None,
                "target": transition.target,
                "internal": transition.internal,
                "initial": transition.initial,
            }
            if transition.cond:
                transition_dict["cond"] = self._compile_guard(transition.cond, datamodel_names)
            if transition.unless:
                transition_dict["unless"] = self._compile_guard(transition.unless, datamodel_names)

            for slot, content, refs in (
                ("on", transition.on, transition.on_refs),
                ("before", transition.before, transition.before_refs),
                ("after", transition.after, transition.after_refs),
            ):
                callables = self._lifecycle_callables(content, refs)
                if callables:
                    transition_dict[slot] = callables if len(callables) > 1 else callables[0]  # type: ignore[literal-required]

            result.append(transition_dict)
        return result

    def _validate_refs(self, refs: list[str]) -> list[str]:
        for ref in refs:
            self._evaluator.ensure_callback_ref_allowed(ref)
        return refs

    def _lifecycle_callables(self, content, refs: list) -> list[Any]:
        """Compose a transition callback slot: executable content (if any) then named refs."""
        callables: list[Any] = []
        if content and not content.is_empty:
            callables.append(ExecuteBlock(content, self._evaluator))
        callables.extend(self._validate_refs(refs))
        return callables

    def _compile_guard(self, expr, datamodel_names: frozenset[str]) -> Any:
        """Compile a guard expression (or list of them) into Guard callables."""
        if isinstance(expr, (list, tuple)):
            return [Guard(e, self._evaluator, datamodel_names) for e in expr]
        return Guard(expr, self._evaluator, datamodel_names)
