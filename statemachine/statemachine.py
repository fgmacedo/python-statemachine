import warnings
from collections.abc import Iterable
from collections.abc import MutableSet
from inspect import isawaitable
from typing import TYPE_CHECKING
from typing import Any
from typing import Generic
from typing import TypeVar
from typing import cast
from weakref import ref

from statemachine.orderedset import OrderedSet

from .callback_names import check_callback_names
from .callback_names import is_convention_callable
from .callbacks import SPECS_ALL
from .callbacks import SPECS_SAFE
from .callbacks import CallbackSpecList
from .callbacks import CallbacksRegistry
from .callbacks import SpecReference
from .configuration import Configuration
from .dispatcher import Listener
from .dispatcher import Listeners
from .dispatcher import is_async_property
from .engines.async_ import AsyncEngine
from .engines.sync import SyncEngine
from .event import BoundEvent
from .event import Event
from .event_data import TriggerData
from .exceptions import InvalidDefinition
from .exceptions import InvalidStateValue
from .exceptions import StateMachineError
from .exceptions import TransitionNotAllowed
from .factory import _CONVENTION_PREFIXES
from .factory import _PROTECTED_API_ATTRS
from .factory import StateMachineMetaclass
from .graph import iterate_root_states_and_transitions
from .i18n import _
from .model import Model
from .signature import SignatureAdapter
from .state import InstanceState
from .state import State
from .utils import run_async_from_sync

if TYPE_CHECKING:
    from .compiler import CompiledStateChart
    from .states import States

TModel = TypeVar("TModel")


def _resolve_bound_event(sm: "StateChart", event: str) -> BoundEvent:
    declared = sm.__class__._events.get(event)
    if declared is not None:
        return cast(BoundEvent, declared.__get__(sm, None))
    return BoundEvent.for_machine(sm, event)


class StateChart(Generic[TModel], metaclass=StateMachineMetaclass):
    """

    Args:
        model: An optional external object to store state. See :ref:`domain models`.

        state_field (str): The model's field which stores the current state.
            Default: ``state``.

        start_value: An optional start state value if there's no current state assigned
            on the :ref:`domain models`. Default: ``None``.

        listeners: An optional list of objects that provides attributes to be used as callbacks.
            See :ref:`listeners` for more details.

        **kwargs: Additional keyword arguments available for dependency injection into
            callbacks. These are passed to class listener ``setup()`` methods and to the
            initial activation callbacks (e.g. ``on_enter_<state>``).

    """

    TransitionNotAllowed = TransitionNotAllowed
    """Shortcut alias for easy exception handling.

    Example::

        try:
            sm.send("an-inexistent-event")
        except sm.TransitionNotAllowed:
            pass
    """

    _loop_sleep_in_ms = 0.001

    allow_event_without_transition: bool = True
    """If ``False`` when an event does not result in a transition, an exception
    ``TransitionNotAllowed`` will be raised. If ``True`` the state machine allows triggering
    events that may not lead to a state :ref:`transition`, including tolerance to unknown
    :ref:`event` triggers. Default: ``True``."""

    enable_self_transition_entries: bool = True
    """Deprecated since 3.3.0, has no effect: setting it on a subclass emits a
    ``DeprecationWarning``. An external self-transition always runs exit and entry actions;
    use ``internal=True`` on an atomic state to skip them.
    """

    atomic_configuration_update: bool = False
    """If `False` (default), the state machine will follow the SCXML
    specification, that means in a microstep, it will first exit and execute exit callbacks
    for all the states in the exit set in reversed document order, then execute the
    transition content (on callbaks), then enter all the states in the enter set in
    document order.

    If `True`, the state machine will execute the exit callbacks, the on transition
    callbacks, then atomically update the configuration of exited and entered states, then
    execute the enter callbacks.
    """

    catch_errors_as_events: bool = True
    """If ``True`` (default), runtime exceptions in callbacks (guards, actions, entry/exit)
    produce an ``error.execution`` internal event instead of propagating, as mandated by the
    SCXML specification. If ``False``, exceptions propagate normally."""

    allow_empty_regions: bool = False
    """If ``False`` (default, SCXML), a compound state without an explicit initial child or
    initial transition defaults to its first child in document order.

    If ``True`` (UML/PSSM), entering a compound state without an explicit initial leaves its
    region active and empty, immediately emitting ``done.state.<id>``."""

    complete_on_enclosing_target: bool = False
    """If ``False`` (default, SCXML), an external transition from a descendant to its
    enclosing compound or parallel state exits and re-enters the target.

    If ``True`` (UML/PSSM), such a transition exits only the descendants in the source's
    region, keeps the enclosing state active without re-entering it, and completes that
    region (emitting ``done.state.<region>``)."""

    start_configuration_values: list[Any] = []
    """Default state values to be entered when the state machine starts.

    If empty (default), the root ``initial`` state will be used.
    """

    # -- Attributes set by StateMachineMetaclass during class construction --

    name: str
    """The class name of the state machine (e.g. ``"TrafficLightMachine"``)."""

    id: str
    """Lowercase version of :attr:`name` (e.g. ``"trafficlightmachine"``)."""

    states: "States"
    """Collection of top-level :ref:`State` objects declared on this class."""

    states_map: dict[Any, "State"]
    """Mapping from each state's ``value`` to the corresponding :ref:`State` instance.
    Includes states at all nesting levels (compound children, parallel regions, etc.)."""

    initial_state: "State | None"
    """The single top-level initial :ref:`State`, or ``None`` for abstract classes."""

    final_states: "list[State]"
    """List of top-level :ref:`State` objects marked as ``final``."""

    _abstract: bool
    _compiled: "CompiledStateChart"
    _events: "dict[str, Event]"
    _protected_attrs: frozenset[str]
    _specs: CallbackSpecList
    _class_listeners: list[Any]
    _ambiguous_callback_names: frozenset[str]
    _root_state: "State"
    _scoped_specs: "dict[int, tuple[str, dict[str, Any]]]"
    _non_convention_specs: tuple[tuple[Any, Any, str], ...]
    _specs_by_convention: dict[str, tuple[tuple[int, Any, str], ...]]
    _all_conventional_names: frozenset[str]
    _has_class_callbacks: bool

    state_field: str
    _callbacks: CallbacksRegistry
    _config: Configuration
    _engine: "SyncEngine | AsyncEngine"
    _bound_events: "dict[str, BoundEvent] | None" = None

    model: TModel
    """The external model object that holds domain state, or an internal
    :class:`Model` instance when none is provided.  See :ref:`domain models`."""

    history_values: "dict[str, list[State]]"
    """Mapping from compound state IDs to the list of states that were active
    the last time that compound state was exited. Used by history pseudo-states
    to restore previous configurations."""

    _listeners: dict[int, Any]
    """Listeners that provides attributes to be used as callbacks."""

    def __init__(
        self,
        model: "TModel | None" = None,
        state_field: str = "state",
        start_value: Any = None,
        listeners: "list[object] | None" = None,
        **kwargs: Any,
    ):
        if self._abstract:
            raise InvalidDefinition(_("There are no states or transitions."))

        resolved_model: TModel = model if model is not None else cast(TModel, Model())
        start_values = (
            [start_value] if start_value is not None else list(self.start_configuration_values)
        )
        inst_dict: dict[str, Any] = object.__getattribute__(self, "__dict__")
        has_pre_init_attrs = bool(inst_dict)
        set_attr = (
            object.__setattr__ if type(self).__setattr__ is StateChart.__setattr__ else setattr
        )
        set_attr(self, "model", resolved_model)
        set_attr(self, "history_values", {})
        set_attr(self, "state_field", state_field)
        set_attr(self, "start_configuration_values", start_values)
        set_attr(self, "_callbacks", CallbacksRegistry())
        set_attr(self, "_listeners", {})
        set_attr(self, "_bound_events", {})
        set_attr(self, "_config", self._build_configuration())

        all_listeners: list[object] = (
            self._resolve_class_listeners(**kwargs) if self._class_listeners else []
        )
        if listeners:
            all_listeners.extend(listeners)
        self._register_callbacks(all_listeners, has_pre_init_attrs=has_pre_init_attrs)

        # Activate the initial state, this only works if the outer scope is sync code.
        # for async code, the user should manually call `await sm.activate_initial_state()`
        # after state machine creation.
        engine = self._get_engine()
        set_attr(self, "_engine", engine)
        engine.start(**kwargs)

    def _get_engine(self):
        if self._callbacks._registry:
            self._callbacks.async_or_sync(self.model)
            if self._callbacks.has_async_callbacks:
                return AsyncEngine(self)

        return SyncEngine(self)

    def _resolve_class_listeners(self, **kwargs: Any) -> list[object]:
        resolved: list[object] = []
        for entry in self._class_listeners:
            if callable(entry):
                instance = entry()
                setup = getattr(instance, "setup", None)
                if setup is not None:
                    sig = SignatureAdapter.from_callable(setup)
                    ba = sig.bind_expected(self, **kwargs)
                    try:
                        setup(*ba.args, **ba.kwargs)
                    except TypeError as err:
                        raise TypeError(
                            f"Error calling setup() on listener {type(instance).__name__}: {err}"
                        ) from err
            else:
                instance = entry
            resolved.append(instance)
        return resolved

    def _build_configuration(self) -> Configuration:
        """Create InstanceState entries and return a new Configuration."""
        cls = type(self)
        smap = cls.states_map
        events = cls._events
        instance_states: dict[Any, Any] = {}
        inst_dict: dict[str, Any] = object.__getattribute__(self, "__dict__")
        machine_ref = ref(self)
        from_ref = InstanceState._from_ref
        for val, state in smap.items():
            ist = from_ref(state, machine_ref, instance_states)
            instance_states[val] = ist
            sid = state._id
            if sid not in events and sid not in _PROTECTED_API_ATTRS:
                inst_dict[sid] = ist
        state_aliases = cls._state_aliases
        if state_aliases:
            for alias, state in state_aliases.items():
                if alias not in events and alias not in _PROTECTED_API_ATTRS:
                    inst_dict[alias] = instance_states[state.value]
        return Configuration(
            instance_states=instance_states,
            model=self.model,
            state_field=self.state_field,
            states_map=smap,
        )

    def activate_initial_state(self) -> Any:
        result = self._engine.activate_initial_state()
        if not isawaitable(result):
            return result
        return run_async_from_sync(result)

    def _processing_loop(self, caller_future: "Any | None" = None) -> Any:
        if isinstance(self._engine, AsyncEngine):
            return run_async_from_sync(self._engine.processing_loop(caller_future))
        return self._engine.processing_loop()

    def __setattr__(self, name, value):
        # Fast path: internal/private attributes are never state IDs.
        if (
            not name.startswith("_")
            and name not in _PROTECTED_API_ATTRS
            and name in self.__class__.states_map
        ):
            raise StateMachineError(
                _("State overriding is not allowed. Trying to add '{}' to {}").format(value, name)
            )
        super().__setattr__(name, value)

    def __repr__(self):
        configuration_ids = [s.id for s in self.configuration]
        return (
            f"{type(self).__name__}(model={self.model!r}, state_field={self.state_field!r}, "
            f"configuration={configuration_ids!r})"
        )

    def __format__(self, fmt: str) -> str:
        from .contrib.diagram.formatter import formatter

        return formatter.render(self, fmt)

    def __getstate__(self):
        inst_dict: dict[str, Any] = object.__getattribute__(self, "__dict__")
        state = {k: v for k, v in inst_dict.items() if not isinstance(v, InstanceState)}
        state["history_values"] = {k: [s.value for s in v] for k, v in self.history_values.items()}
        state["_engine_running"] = self._engine.running
        del state["_callbacks"]
        del state["_config"]
        del state["_engine"]
        del state["_bound_events"]
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        listeners = state.pop("_listeners")
        raw_history = state.pop("history_values", {})
        engine_running = state.pop("_engine_running", True)
        inst_dict: dict[str, Any] = object.__getattribute__(self, "__dict__")
        inst_dict.update(state)
        self.history_values = {
            k: [self.states_map[v.value if isinstance(v, State) else v] for v in vals]
            for k, vals in raw_history.items()
        }
        self._bound_events = {}
        self._callbacks = CallbacksRegistry()
        self._config = self._build_configuration()
        self._listeners = {}

        # _listeners already contained both class-level and runtime listeners
        # when serialized, so just re-register them all.
        self._register_callbacks([], check_names=False)
        if listeners:
            self._attach_listeners(listeners.values(), check_names=False)
        self._engine = self._get_engine()
        if engine_running:
            self._engine.start()
        else:
            self._engine.running = False

    def _get_initial_configuration(self):
        initial_state_values = self.start_configuration_values
        if not initial_state_values:
            # Only a machine with no states has no initial state, and none can be created.
            assert self.initial_state is not None
            initial_state_values = [self.initial_state.value]
        try:
            return [self.states_map[value] for value in initial_state_values]
        except KeyError as err:
            raise InvalidStateValue(initial_state_values) from err

    def bind_events_to(self, *targets):
        """Bind the state machine events to the target objects."""

        for event in self.events:
            for target in targets:
                if hasattr(target, event):
                    warnings.warn(
                        f"Attribute '{event}' already exists on {target!r}. Skipping binding.",
                        UserWarning,
                        stacklevel=2,
                    )
                    continue
                setattr(target, event, event)

    def _add_listener(self, listeners: "Listeners", allowed_references: SpecReference = SPECS_ALL):
        cls = type(self)
        if "_all_conventional_names" not in cls.__dict__:
            cls._build_callback_index()
        registry = self._callbacks
        for _owner, spec, executor_key in cls._non_convention_specs:
            if spec.reference in allowed_references:
                listeners.resolve_single(spec, executor_key, registry)

        matched_names = listeners.all_attrs & cls._all_conventional_names
        if matched_names:
            specs_by_conv = cls._specs_by_convention
            if len(matched_names) == 1:
                (only_name,) = matched_names
                for _idx, spec, executor_key in specs_by_conv[only_name]:
                    listeners.resolve_single(spec, executor_key, registry)
            else:
                entries = [item for name in matched_names for item in specs_by_conv[name]]
                entries.sort(key=lambda item: item[0])
                for _idx, spec, executor_key in entries:
                    listeners.resolve_single(spec, executor_key, registry)

        inst_dict: dict[str, Any] = object.__getattribute__(self, "__dict__")
        engine = inst_dict.get("_engine")
        if engine is not None:
            engine._on_callbacks_changed()
        return self

    def _register_callbacks(
        self,
        listeners: list[object],
        check_names: bool = True,
        *,
        has_pre_init_attrs: bool = True,
    ):
        cls = type(self)
        if (
            not cls._class_has_callbacks()
            and not listeners
            and type(self.model) is Model
            and len(self.model.__dict__) == 1
            and self.state_field == "state"
            and (
                not has_pre_init_attrs
                or not any(
                    k.startswith(_CONVENTION_PREFIXES)
                    for k in object.__getattribute__(self, "__dict__")
                )
            )
        ):
            return

        if "_all_conventional_names" not in cls.__dict__:
            cls._build_callback_index()

        tail_listeners = (
            Listener.from_obj(self.model, skip_attrs={self.state_field}),
            *(Listener.from_obj(listener) for listener in listeners),
        )
        if check_names:
            self._check_instance_callback_names(stacklevel=3)
            self._check_listener_names(tail_listeners, stacklevel=3)
        if listeners:
            self._listeners.update({id(listener): listener for listener in listeners})
        machine_listener = Listener.from_obj(
            self,
            skip_attrs=self._protected_attrs,
            mro_attrs=cls._get_mro_attrs(),
        )
        base_listeners = Listeners.from_listeners((machine_listener, *tail_listeners))

        if not self._scoped_specs:
            self._add_listener(base_listeners)
        else:
            self._resolve_with_scoped_methods(machine_listener, tail_listeners, base_listeners)

        if self._non_convention_specs:
            check_spec = self._callbacks.check_spec
            for visited, meta, executor_key in self._non_convention_specs:
                try:
                    check_spec(meta, executor_key)
                except Exception as err:
                    raise InvalidDefinition(
                        f"Error on {visited!s} when resolving callbacks: {err}"
                    ) from err

    def _resolve_with_scoped_methods(
        self,
        machine_listener: Listener,
        tail_listeners: tuple[Listener, ...],
        base_listeners: Listeners,
    ) -> None:
        registry = self._callbacks
        base_listeners.resolve(self._specs, registry=registry)
        scope_cache: dict[str, Listeners] = {}
        scoped_specs = self._scoped_specs

        for visited in iterate_root_states_and_transitions(self._root_state):
            entry = scoped_specs.get(visited._specs._uid)
            if entry is None:
                base_listeners.resolve(visited._specs, registry=registry)
                continue
            scope_id, methods = entry
            scoped_listeners = scope_cache.get(scope_id)
            if scoped_listeners is None:
                scoped = machine_listener.with_overrides(methods, scope_id)
                scoped_listeners = Listeners.from_listeners((scoped, *tail_listeners))
                scope_cache[scope_id] = scoped_listeners
            scoped_listeners.resolve(visited._specs, registry=registry)

    @property
    def active_listeners(self) -> list[object]:
        """List of all active listeners attached to this instance.

        Includes class-level listeners (resolved from the ``listeners`` class attribute),
        constructor ``listeners=`` parameter, and any added via :meth:`add_listener`.
        """
        return list(self._listeners.values())

    def add_listener(self, *listeners):
        """Add a listener.

        Listener are a way to generically add behavior to a :ref:`StateMachine` without changing
        its internal implementation.

        .. seealso::

            :ref:`listeners`.
        """
        return self._attach_listeners(listeners, check_names=True)

    def _attach_listeners(self, listeners: "Iterable[object]", check_names: bool):
        listeners = list(listeners)
        added = [Listener.from_obj(listener) for listener in listeners]
        if check_names:
            self._check_listener_names(added, stacklevel=3)
        self._listeners.update({id(listener): listener for listener in listeners})
        return self._add_listener(
            Listeners.from_listeners(added),
            allowed_references=SPECS_SAFE,
        )

    def _check_instance_callback_names(self, stacklevel: int):
        ambiguous = self._ambiguous_callback_names
        if not ambiguous:
            return
        cls = type(self)
        own_attrs = vars(self)
        dynamic = [
            name
            for name in ambiguous
            if (name in own_attrs or isinstance(getattr(cls, name, None), property))
            and not is_async_property(self, name)
            and is_convention_callable(getattr(self, name, None))
        ]
        check_callback_names(cls.__name__, dynamic, stacklevel=stacklevel + 1)

    def _check_listener_names(self, listeners: "Iterable[Listener]", stacklevel: int):
        ambiguous = self._ambiguous_callback_names
        if not ambiguous:
            return
        for listener in listeners:
            check_callback_names(
                type(listener.obj).__name__,
                (
                    name
                    for name in ambiguous & listener.all_attrs
                    if not is_async_property(listener.obj, name)
                    and is_convention_callable(getattr(listener.obj, name, None))
                ),
                stacklevel=stacklevel + 1,
            )

    def _repr_html_(self):
        return f'<div class="statemachine">{self._repr_svg_()}</div>'

    def _repr_svg_(self):
        return format(self, "svg")

    def _graph(self):
        from .contrib.diagram import DotGraphMachine

        return DotGraphMachine(self).get_graph()

    @property
    def configuration_values(self) -> OrderedSet[Any]:
        """The state configuration values is the set of currently active states's values
        (or ids if no custom value is defined)."""
        return self._config.values

    @property
    def configuration(self) -> OrderedSet["State"]:
        """The set of currently active states."""
        return self._config.states

    @configuration.setter
    def configuration(self, new_configuration: OrderedSet["State"]):
        self._config.states = new_configuration

    @property
    def current_state_value(self):
        """Get/Set the current :ref:`state` value.

        This is a low level API, that can be used to assign any valid state value
        completely bypassing all the hooks and validations.
        """
        return self._config.value

    @current_state_value.setter
    def current_state_value(self, value):
        self._config.value = value

    @property
    def current_state(self) -> "State | MutableSet[State]":
        """Get/Set the current :ref:`state`.

        .. deprecated:: 3.0.0
            Use :attr:`configuration` / :attr:`configuration_values` instead.
        """
        warnings.warn(
            """Property `current_state` is deprecated in favor of `configuration`.""",
            DeprecationWarning,
            stacklevel=2,
        )
        return self._config.current_state

    @current_state.setter
    def current_state(self, value):
        warnings.warn(
            """Property `current_state` is deprecated in favor of `configuration`.""",
            DeprecationWarning,
            stacklevel=2,
        )
        self.current_state_value = value.value

    @property
    def events(self) -> "list[Event]":
        """List of all :ref:`Event` instances declared on this state machine."""
        return [self._bind_event(event) for event in self.__class__._events.values()]

    def _bind_event(self, event: Event) -> Event:
        """Bind the canonical Event for this id to ``self``."""
        bound_events = self._bound_events
        if bound_events is not None:
            cached = bound_events.get(event)
            if cached is not None:
                return cached
        declared = self.__class__._events.get(event)
        if declared is not None:
            return declared.__get__(self, None)
        return event.__get__(self, None)

    @property
    def allowed_events(self) -> "list[Event]":
        """List of the current allowed events."""
        return [
            self._bind_event(event)
            for state in self.configuration
            for event in state.transitions.unique_events
        ]

    def enabled_events(self, *args, **kwargs) -> Any:
        """List of the current enabled events, considering guard conditions.

        An event is **enabled** if at least one of its transitions from the current
        state has all ``cond``/``unless`` guards satisfied.

        Args:
            *args: Positional arguments forwarded to condition callbacks.
            **kwargs: Keyword arguments forwarded to condition callbacks.

        Returns:
            A list of enabled :ref:`Event` instances.
        """
        result = self._engine.enabled_events(*args, **kwargs)
        if not isawaitable(result):
            return result
        return run_async_from_sync(result)

    def _put_nonblocking(self, trigger_data: TriggerData, internal: bool = False):
        """Put the trigger on the queue without blocking the caller."""
        self._engine.put(trigger_data, internal=internal)

    def send(
        self,
        event: str,
        *args,
        delay: "float | None" = None,
        send_id: "str | None" = None,
        internal: "bool | None" = None,
        **kwargs,
    ) -> Any:
        """Send an :ref:`Event` to the state machine.

        :param event: The trigger for the state machine, specified as an event id string.
        :param args: Additional positional arguments to pass to the event.
        :param delay: A time delay in milliseconds to process the event. Defaults to the
            event's declaration, or 0. An explicit ``0`` overrides a declared delay.
        :param send_id: An identifier for the event, used with ``cancel_event()`` to cancel
            delayed events.
        :param internal: Put the event on the internal queue, so it runs within the current
            macrostep. Defaults to the event's declaration. Honored from a callback; sent from
            outside a step, the event goes to the external queue and its result is returned.
            Cannot be combined with ``delay``.
        :param kwargs: Additional keyword arguments to pass to the event.

        .. seealso::

            See: :ref:`triggering events`.
        """
        if delay is None and internal is None and (type(event) is str or isinstance(event, Event)):
            bound_events = self._bound_events
            event_instance = bound_events.get(event) if bound_events is not None else None
            if event_instance is None:
                event_instance = _resolve_bound_event(self, event)
            if (
                send_id is None
                and not event_instance.delay
                and not event_instance.internal
                and self._engine._is_sync
                and (not kwargs or "machine" not in kwargs)
            ):
                return self._engine.dispatch_external(event_instance, args, kwargs)  # type: ignore[union-attr]
        else:
            event_instance = BoundEvent.for_machine(self, event, delay=delay, internal=internal)
        result = event_instance(*args, send_id=send_id, **kwargs)
        if not isawaitable(result):
            return result
        return run_async_from_sync(result)

    def raise_(
        self,
        event: str,
        *args,
        delay: "float | None" = None,
        send_id: "str | None" = None,
        **kwargs,
    ) -> Any:
        """Send an :ref:`Event` to the state machine in the internal event queue.

        Events on the internal queue are processed immediately within the current
        macrostep, before any pending external events. This is equivalent to calling
        ``send(..., internal=True)``: called from outside a callback, there is no macrostep
        to join, so the event goes to the external queue and its result is returned. A
        ``delay`` other than 0, given or declared on the event, is an
        :class:`~statemachine.exceptions.InvalidDefinition`; pass ``delay=0`` to override a
        declared one.

        .. seealso::

            See: :ref:`triggering-events`.
        """
        return self.send(event, *args, delay=delay, send_id=send_id, internal=True, **kwargs)

    def cancel_event(self, send_id: str):
        """Cancel all the delayed events with the given ``send_id``.

        A caller awaiting one of them gets ``None``.
        """
        self._engine.cancel_event(send_id)

    @property
    def is_terminated(self):
        """Whether the state machine has reached a final state.

        Returns ``True`` when a top-level final state has been entered and the
        engine is no longer running.  This is the recommended way to check for
        completion -- it works for flat, compound, and parallel topologies.
        """
        return not self._engine.running


class StateMachine(StateChart):
    allow_event_without_transition: bool = False
    atomic_configuration_update: bool = True
    catch_errors_as_events: bool = False


class UMLStateMachine(StateChart):
    """A :class:`StateChart` preset configured with UML 2.5 / OMG PSSM 1.0 execution semantics.

    Enables empty composite regions when no initial state is declared
    (``allow_empty_regions = True``), region completion when a descendant targets its
    enclosing composite state (``complete_on_enclosing_target = True``), and propagates
    runtime callback exceptions instead of raising SCXML ``error.execution`` events
    (``catch_errors_as_events = False``).
    """

    catch_errors_as_events: bool = False
    allow_empty_regions: bool = True
    complete_on_enclosing_target: bool = True
