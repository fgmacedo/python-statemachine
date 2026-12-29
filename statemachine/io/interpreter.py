"""Format-neutral runtime that turns statechart definitions into running machines.

The :class:`Interpreter` is the execution-model runtime, independent of input syntax. It
owns a :class:`~statemachine.io.builder.DefinitionBuilder` (compilation), keeps the
registry of compiled classes (``scs``, needed for ``<invoke>``), manages per-machine
sessions, injects the system variables (``_event``/``_sessionid``/``_name``/
``_ioprocessors``) on every event, coordinates invoke, and instantiates the root machine.

It is parameterized by two ports: a :class:`~statemachine.io.ports.FormatReader` (so invoke
can compile children in the same format) and an
:class:`~statemachine.io.evaluators.Evaluator` (secure by default). SCXML is just one
reader; YAML/JSON get the very same runtime behavior.
"""

import os
import threading
from collections.abc import Mapping
from typing import Any
from weakref import WeakKeyDictionary

from ..exceptions import InvalidDefinition
from ..factory import BEHAVIOR_OPTION_KEYS
from ..statemachine import StateChart
from .builder import DefinitionBuilder
from .class_factory import build_class_from_blueprint
from .class_factory import validate_base_class
from .evaluators import Evaluator
from .invoke import Invoker
from .model import InvokeDefinition
from .model import StateMachineDefinition
from .system_variables import IOProcessor
from .system_variables import SessionData
from .system_variables import build_system_variables
from .system_variables import create_invoke_init_callable


def _validate_options(options: "Mapping[str, bool] | None") -> dict[str, bool]:
    if options is None:
        return {}
    if not isinstance(options, Mapping):
        raise InvalidDefinition(f"Options must be a mapping, got {type(options).__name__}.")
    unknown = sorted((key for key in options if key not in BEHAVIOR_OPTION_KEYS), key=str)
    if unknown:
        raise InvalidDefinition(
            f"Unknown options key(s) {unknown}; allowed keys are {sorted(BEHAVIOR_OPTION_KEYS)}."
        )
    result: dict[str, bool] = {}
    for key, val in options.items():
        if not isinstance(val, bool):
            raise InvalidDefinition(f"Option {key!r} must be a boolean, got {type(val).__name__}.")
        result[key] = val
    return result


class Interpreter:
    """Runtime that compiles and hosts statecharts from any format.

    Args:
        reader: the format reader, used to compile invoked children in the same format.
        evaluator: the evaluation strategy for guards and executable content.
    """

    def __init__(
        self,
        *,
        reader,
        evaluator: Evaluator,
        base_class: "type[StateChart]" = StateChart,
        options: "Mapping[str, bool] | None" = None,
    ):
        self.reader = reader
        self._evaluator = evaluator
        self._base_class = validate_base_class(base_class)
        self._options = _validate_options(options)
        self._builder = DefinitionBuilder(evaluator=evaluator, hooks=self)
        self.scs: "dict[str, type[StateChart]]" = {}
        self.sessions: WeakKeyDictionary[Any, SessionData] = WeakKeyDictionary()
        self._sessions_lock = threading.Lock()

    def process_definition(
        self, definition: StateMachineDefinition, location: str, is_invoked: bool = False
    ) -> "type[StateChart]":
        blueprint, extra_kwargs = self._builder.build_blueprint(
            definition, name=location, is_invoked=is_invoked
        )
        return self._add(location, blueprint, extra_kwargs, register=not is_invoked)

    def start(self, **kwargs):
        self.root_cls = next(iter(self.scs.values()))
        self.root = self.root_cls(**kwargs)
        return self.root

    # -- RuntimeHooks (called back by the DefinitionBuilder) -----------------------

    def initial_enter_prefix(self, is_invoked: bool) -> list:
        # Invoked children store _invoke_session/_invoke_params before any other callback.
        if is_invoked:
            return [create_invoke_init_callable()]
        return []

    def definition_kwargs(self, definition) -> "dict[str, Any]":
        """Extra keyword arguments passed to ``create_machine_class_from_definition``.

        The three structural ``validate_*`` checks are turned **off** for loaded
        statecharts: declarative documents legitimately express configurations these
        checks would reject (states reached only through parallel regions or eventless
        paths, intentional trap/error states). The trade-off is that genuine structural
        inconsistencies are not caught at load time; see the validations reference and
        ``docs/io``. ``prepare_event`` injects the system variables for every format.
        """
        return {
            "validate_disconnected_states": False,
            "validate_trap_states": False,
            "validate_final_reachability": False,
            "allow_empty_regions": self._base_class.allow_empty_regions,
            **definition.options,
            **self._options,
            "start_configuration_values": list(definition.initial_states),
            "prepare_event": self._prepare_event,
        }

    def make_invoker(self, invoke_def: InvokeDefinition) -> Invoker:
        return Invoker(
            definition=invoke_def,
            base_dir=os.getcwd(),
            register_child=self._register_child,
            evaluator=self._evaluator,
        )

    # -- Runtime services ----------------------------------------------------------

    def _prepare_event(self, *args, event, **kwargs):
        machine = kwargs["machine"]
        session_data = self._get_session(machine)
        return build_system_variables(machine, session_data, event, kwargs["event_data"])

    def _get_session(self, machine) -> SessionData:
        session = self.sessions.get(machine)
        if session is not None:
            return session
        with self._sessions_lock:
            session = self.sessions.get(machine)
            if session is None:  # pragma: no branch
                session = SessionData(
                    processor=IOProcessor(machine.name),
                    session_id=f"{machine.name}:{id(machine)}",
                )
                self.sessions[machine] = session
            return session

    def _register_child(self, content, child_name: str) -> "type[StateChart]":
        """Compile and register a child statechart.

        ``content`` is either source text (parsed via this interpreter's reader, so the
        child is in the same format) or an already-parsed
        :class:`~statemachine.io.model.StateMachineDefinition` (native inline child).
        """
        if isinstance(content, StateMachineDefinition):
            definition = content
        else:
            definition = self.reader.read(content)
        return self.process_definition(definition, location=child_name, is_invoked=True)

    def _add(
        self,
        location: str,
        blueprint,
        extra_kwargs: dict[str, Any],
        *,
        register: bool = True,
    ) -> "type[StateChart]":
        try:
            sc_class = build_class_from_blueprint(
                blueprint, extra_kwargs, register=register, base_class=self._base_class
            )
            if register:
                self.scs[location] = sc_class
            return sc_class
        except Exception as e:  # pragma: no cover
            raise InvalidDefinition(
                f"Failed to create state machine class: {e} from blueprint: {blueprint.name}"
            ) from e
