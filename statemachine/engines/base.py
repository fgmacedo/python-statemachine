import logging
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from heapq import heappop
from heapq import heappush
from queue import Empty
from queue import PriorityQueue
from threading import Lock
from typing import TYPE_CHECKING
from typing import Any
from typing import cast

from ..callbacks import CallbackGroup
from ..callbacks import CallbacksExecutor
from ..event import BoundEvent
from ..event_data import DispatchContext
from ..event_data import EventData
from ..event_data import TriggerData
from ..exceptions import InvalidDefinition
from ..exceptions import TransitionNotAllowed
from ..execution_plan import StateTransition
from ..execution_plan import StaticTransitionPlan
from ..execution_plan import enclosing_target_domain
from ..execution_plan import find_lcca as _find_lcca
from ..invoke import InvokeManager
from ..orderedset import OrderedSet
from ..state import HistoryState
from ..state import State
from ..transition import Transition
from ..utils import reject_future
from ..utils import resolve_future

if TYPE_CHECKING:
    from ..statemachine import StateChart

_PLAN_MISSING: Any = object()
_SENTINEL: Any = object()
_QUEUE_INIT_LOCK = Lock()


def _noop_debug(*_args: Any, **_kwargs: Any) -> None:
    pass


logger = logging.getLogger(__name__)

_running_engine: "ContextVar[BaseEngine | None]" = ContextVar("_running_engine", default=None)
"""The engine whose step the current thread or task is running, if any.

A context variable is per thread and per asyncio task: asyncio copies it into the tasks a
step creates, so callbacks see it, while another thread or an independent coroutine sending
to the same machine does not.
"""


@contextmanager
def _processing_step(engine: "BaseEngine") -> Iterator[None]:
    """Mark the current context as running a step of ``engine``, until the block ends."""
    token = _running_engine.set(engine)
    try:
        yield
    finally:
        _running_engine.reset(token)


#: What entering states needs, worked out before any callback runs: the states in entry order,
#: those entered by default, the default history content, and the new configuration.
_EntryPlan = tuple[
    Sequence[StateTransition], dict[State, Transition], dict[State, Any], OrderedSet[State]
]


class EventQueue:
    def __init__(self):
        self._queue: "PriorityQueue[TriggerData] | None" = None

    @property
    def queue(self) -> "PriorityQueue[TriggerData]":
        q = self._queue
        if q is not None:
            return q
        with _QUEUE_INIT_LOCK:
            if self._queue is None:  # pragma: no branch
                self._queue = PriorityQueue()
            return self._queue

    def __repr__(self):
        q = self._queue
        if q is None:
            return "EventQueue([], size=0)"
        return f"EventQueue({q.queue!r}, size={q.qsize()})"

    def is_empty(self) -> bool:
        """Whether the queue holds no trigger that has not been cancelled."""
        q = self._queue
        if q is None:
            return True
        with q.mutex:
            self._drop_cancelled_head(q)
            return not q.queue

    @staticmethod
    def _drop_cancelled_head(q: "PriorityQueue[TriggerData]") -> None:
        """Drop the cancelled triggers at the head. The caller holds the queue's mutex."""
        heap = q.queue
        while heap and heap[0].cancelled:
            heappop(heap)

    def put(self, trigger_data: TriggerData):
        """Put the trigger on the queue without blocking the caller."""
        q = self._queue
        if q is None:
            q = self.queue
        with q.mutex:
            heappush(q.queue, trigger_data)

    def pop(self) -> TriggerData:
        """Pop a trigger from the queue without blocking the caller."""
        q = self._queue
        if q is None:
            raise Empty
        with q.mutex:
            if not q.queue:
                raise Empty
            return heappop(q.queue)

    def pop_due(self, now: float) -> "TriggerData | None":
        """Pop the trigger at the head if it is due by ``now``.

        Returns ``None`` when the queue is empty or its head is not yet due. The head stays in
        the queue until it is popped, so a :meth:`cancel` from another thread always finds it.
        """
        q = self._queue
        if q is None:
            return None
        with q.mutex:
            self._drop_cancelled_head(q)
            heap: list[TriggerData] = q.queue
            if not heap or heap[0].execution_time > now:
                return None
            return heappop(heap)

    def clear(self):
        q = self._queue
        if q is None:
            return
        with q.mutex:
            q.queue.clear()

    def drain(self) -> list[TriggerData]:
        """Remove every trigger from the queue and return those not cancelled."""
        q = self._queue
        if q is None:
            return []
        with q.mutex:
            triggers = [trigger for trigger in q.queue if not trigger.cancelled]
            q.queue.clear()
        return triggers

    def reject_futures(self, exc: Exception):
        """Reject all unresolved futures in the queue.

        Called when the processing loop exits abnormally so that coroutines
        awaiting their futures don't hang forever.
        """
        q = self._queue
        if q is None:
            return
        with q.mutex:
            for trigger_data in q.queue:
                reject_future(trigger_data.future, exc)

    def cancel(self, send_id: str):
        """Cancel every trigger with this ``send_id``."""
        self.cancel_where(lambda trigger_data: trigger_data.send_id == send_id)

    def cancel_where(self, matches: "Callable[[TriggerData], bool]"):
        """Cancel every trigger that ``matches``, and answer a caller awaiting one with
        ``None``. Each stays where it is, so the heap keeps its order, until :meth:`is_empty`
        drops it from the head."""
        q = self._queue
        if q is None:
            return
        with q.mutex:
            for trigger_data in q.queue:
                if not trigger_data.cancelled and matches(trigger_data):
                    trigger_data.cancelled = True
                    resolve_future(trigger_data.future, None)


_ERROR_EXECUTION = "error.execution"


_EnterExecEntry = tuple[
    State,
    Transition,
    "CallbacksExecutor | None",
    "Transition | None",
    "CallbacksExecutor | None",
]


class _BoundStaticPlan:
    __slots__ = (
        "before_exec",
        "exit_execs",
        "on_exec",
        "enter_execs",
        "after_exec",
        "has_invoke",
        "has_mid_callbacks",
    )

    def __init__(
        self,
        before_exec: "CallbacksExecutor | None",
        exit_execs: "tuple[tuple[State, CallbacksExecutor], ...]",
        on_exec: "CallbacksExecutor | None",
        enter_execs: "tuple[_EnterExecEntry, ...]",
        after_exec: "CallbacksExecutor | None",
        has_invoke: bool,
    ) -> None:
        self.before_exec = before_exec
        self.exit_execs = exit_execs
        self.on_exec = on_exec
        self.enter_execs = enter_execs
        self.after_exec = after_exec
        self.has_invoke = has_invoke
        self.has_mid_callbacks = bool(exit_execs or on_exec is not None or enter_execs)


class BaseEngine:
    _is_sync: bool = False

    def __init__(self, sm: "StateChart"):
        cls = type(sm)
        self.sm: "StateChart" = sm
        self.external_queue = EventQueue()
        self.internal_queue = EventQueue()
        self._sentinel = _SENTINEL
        self._root = cls._root_state
        self.running = True
        self._processing = Lock()
        self._cache: dict = {}  # Cache for _get_args_kwargs results
        self._invoke_manager = InvokeManager(self)
        self._macrostep_count: int = 0
        self._microstep_count: int = 0
        self._debug_enabled: bool = logger.isEnabledFor(logging.DEBUG)
        self._log_id = f"[{cls.__name__}]" if self._debug_enabled else ""
        prep_key: "str | None" = cls.__dict__.get("_prepare_key")
        if prep_key is None:
            prep_key = CallbackGroup.PREPARE.build_key(cls._specs)
            type.__setattr__(cls, "_prepare_key", prep_key)
        self._prepare_key = prep_key
        self._has_prepare: bool = (
            bool(sm._callbacks._registry) and self._prepare_key in sm._callbacks
        )
        self._debug = logger.debug if self._debug_enabled else _noop_debug
        self._root_parallel_final_pending: "State | None" = None
        self._allow_empty_regions: bool = sm.allow_empty_regions
        self._complete_on_enclosing_target: bool = sm.complete_on_enclosing_target
        self._may_have_empty_regions: bool = (
            self._allow_empty_regions or self._complete_on_enclosing_target
        )
        self._compiled = cls._compiled
        self._ctx: "DispatchContext | None" = None
        self._bound_plans: "dict[int, _BoundStaticPlan] | None" = None
        self._bound_plans_version: int = -1

    def _ensure_ctx(self) -> DispatchContext:
        ctx = self._ctx
        if ctx is None:
            ctx = DispatchContext(self.sm)
            self._ctx = ctx
        return ctx

    def _get_bound_plan(
        self,
        transition: Transition,
        t_plan: StaticTransitionPlan,
        registry: "dict[str, CallbacksExecutor]",
    ) -> "_BoundStaticPlan | None":
        ver = self.sm._callbacks._version
        plans = self._bound_plans
        if plans is None:
            plans = {}
            self._bound_plans = plans
            self._bound_plans_version = ver
        elif self._bound_plans_version != ver:
            plans.clear()
            self._bound_plans_version = ver
        tid = id(transition)
        bplan = plans.get(tid)
        if bplan is not None:
            return bplan
        if t_plan.ordered_exit is None:
            return None

        before_exec = registry.get(transition.before.key)
        on_exec = registry.get(transition.on.key)
        after_exec = registry.get(transition.after.key)

        exit_execs = tuple(
            (info.state, ex)
            for info in t_plan.ordered_exit
            if (ex := registry.get(info.state.exit.key)) is not None
        )

        init_transitions = t_plan.initial_transitions
        enter_list = []
        has_invoke = False
        for info in t_plan.ordered_entry:
            target = info.state
            if target.invoke.key in registry:
                has_invoke = True
            enter_ex = registry.get(target.enter.key)
            init_t = init_transitions.get(target) if init_transitions else None
            init_ex = registry.get(init_t.on.key) if init_t is not None else None
            if enter_ex is not None or init_ex is not None:
                enter_list.append((target, info.transition, enter_ex, init_t, init_ex))

        bplan = _BoundStaticPlan(
            before_exec=before_exec,
            exit_execs=exit_execs,
            on_exec=on_exec,
            enter_execs=tuple(enter_list),
            after_exec=after_exec,
            has_invoke=has_invoke,
        )
        plans[tid] = bplan
        return bplan

    def _record_static_history(self, t_plan: StaticTransitionPlan, raw_val: Any) -> None:
        if t_plan.ordered_exit is not None:
            for state in t_plan.exited_with_history:
                self._record_history(state)
            if t_plan.records_root_history:
                self._record_history(self._root)
        else:
            states_map = self.sm.states_map
            exited = sorted(
                (states_map[v] for v in raw_val),
                key=lambda s: s.document_order,
                reverse=True,
            )
            for state in exited:
                if state.history:
                    self._record_history(state)
            if self._root.history and any(s._parent is self._root for s in exited):
                self._record_history(self._root)

    def _handle_static_finals(
        self,
        t_plan: StaticTransitionPlan,
        entry_results_by_state: "dict[State, list[Any]] | None",
    ) -> None:
        pending_parallels: dict[State, tuple[tuple, dict]] = {}
        for info in t_plan.ordered_entry:
            target = info.state
            if target.final:
                on_entry_res = (
                    entry_results_by_state.get(target, []) if entry_results_by_state else []
                )
                self._handle_final_state(target, on_entry_res, pending_parallels)
        if pending_parallels:
            self._complete_parallels(pending_parallels)

    def _transition_plan(self, transition: Transition) -> "StaticTransitionPlan | None":
        if not self._may_have_empty_regions:
            cached = self._compiled._default_plan_cache.get(id(transition), _PLAN_MISSING)
            if cached is not _PLAN_MISSING:
                return cached
        return self._compiled.transition_plan(
            transition, self._allow_empty_regions, self._complete_on_enclosing_target
        )

    def clear_cache(self):
        """Clears the cache. Should be called at the start of each processing loop."""
        self._cache.clear()

    def put(self, trigger_data: TriggerData, internal: bool = False):
        """Put the trigger on the queue without blocking the caller.

        An ``internal`` trigger joins the internal queue only when this machine raises it while
        running a step. Put from outside, including from a step of another machine, there is
        no macrostep to join, so it goes to the external queue, where its caller gets its
        result.
        """
        if not self.running and not self.sm.allow_event_without_transition:
            raise TransitionNotAllowed(trigger_data.event, self.sm.configuration)

        internal = internal and _running_engine.get() is self
        if internal:
            self.internal_queue.put(trigger_data)
        else:
            self.external_queue.put(trigger_data)

        self._debug(
            "%s New event '%s' put on the '%s' queue",
            self._log_id,
            trigger_data.event,
            "internal" if internal else "external",
        )

    def clear(self):
        self.internal_queue.clear()
        self.external_queue.clear()

    def _drop_external_events(self):
        """Drop the external events left once the machine has stopped, answering a caller
        awaiting one as the stopped machine answers a new event."""
        for trigger_data in self.external_queue.drain():
            if self.sm.allow_event_without_transition:
                resolve_future(trigger_data.future, None)
            else:
                reject_future(
                    trigger_data.future,
                    TransitionNotAllowed(trigger_data.event, self.sm.configuration),
                )

    def cancel_event(self, send_id: str):
        """Cancel the event with the given send_id."""
        self.external_queue.cancel(send_id)

    def _on_block_error(self, error: Exception) -> None:
        if isinstance(error, InvalidDefinition):
            raise error
        # Per-block errors always queue error.execution, even when the current event is
        # error.execution (SCXML W3C test 152); the infinite-loop guard lives in
        # _send_error_execution.
        BoundEvent(_ERROR_EXECUTION, internal=True, _sm=self.sm).put(error=error)

    def _on_error_handler(self) -> "Callable[[Exception], None] | None":
        """Return a per-block error handler, or ``None``.

        When ``catch_errors_as_events`` is enabled, returns a callable that queues
        ``error.execution`` on the internal queue.  Otherwise returns ``None``
        so that exceptions propagate normally.
        """
        if not self.sm.catch_errors_as_events:
            return None
        return self._on_block_error

    def _on_error_initial_handler(
        self,
        on_error: "Callable[[Exception], None] | None",
        is_error_execution: bool,
    ) -> "Callable[[Exception], None] | None":
        if on_error is None or not is_error_execution:
            return on_error

        def ignore_error(error: Exception) -> None:
            if isinstance(error, InvalidDefinition):
                raise error
            logger.warning("Error while processing error.execution, ignoring: %s", error)

        return ignore_error

    def _handle_error(self, error: Exception, trigger_data: TriggerData):
        """Handle an execution error: send ``error.execution`` or re-raise.

        Centralises the ``if catch_errors_as_events`` check so callers don't need
        to know about the variation.
        """
        if self.sm.catch_errors_as_events:
            self._send_error_execution(error, trigger_data)
        else:
            raise error

    def _send_error_execution(self, error: Exception, trigger_data: TriggerData):
        """Send error.execution to internal queue (SCXML spec).

        If already processing an error.execution event, ignore to avoid infinite loops.
        """
        self._debug(
            "%s Error %s captured while executing event=%s",
            self._log_id,
            error,
            trigger_data.event,
        )
        if trigger_data.event and str(trigger_data.event) == _ERROR_EXECUTION:
            logger.warning("Error while processing error.execution, ignoring: %s", error)
            return
        BoundEvent(_ERROR_EXECUTION, internal=True, _sm=self.sm).put(error=error)

    def start(self, **kwargs):
        if self.sm.current_state_value is not None:
            return

        BoundEvent("__initial__", _sm=self.sm).put(**kwargs)

    def _initial_transitions(self, trigger_data):
        if not self.sm.start_configuration_values:
            return self._compiled.default_initial_transitions()
        empty_state = State()
        empty_state._parent = self._root
        configuration = self.sm._get_initial_configuration()
        transitions = [
            Transition(empty_state, state, event="__initial__") for state in configuration
        ]
        for transition in transitions:
            transition._specs.clear()
        return transitions

    def _transition_conflict_set(self, transition: Transition) -> OrderedSet[StateTransition]:
        exit_set = self._compute_exit_set([transition])
        if not exit_set:
            domain = self.get_transition_domain(transition)
            if domain is not None and domain.is_compound:
                exit_set.add(StateTransition(transition=transition, state=domain))
        return exit_set

    def _filter_conflicting_transitions(
        self, transitions: OrderedSet[Transition]
    ) -> OrderedSet[Transition]:
        """
        Remove transições conflitantes, priorizando aquelas com estados de origem descendentes
        ou que aparecem antes na ordem do documento.

        Args:
            transitions (OrderedSet[Transition]): Conjunto de transições habilitadas.

        Returns:
            OrderedSet[Transition]: Conjunto de transições sem conflitos.
        """
        filtered_transitions = OrderedSet[Transition]()

        # Ordena as transições na ordem dos estados que as selecionaram
        for t1 in transitions:
            if not filtered_transitions:
                filtered_transitions.add(t1)
                continue

            t1_preempted = False
            transitions_to_remove = OrderedSet[Transition]()
            t1_exit_set = self._transition_conflict_set(t1)

            # Verifica conflitos com as transições já filtradas
            for t2 in filtered_transitions:
                t2_exit_set = self._transition_conflict_set(t2)

                # Verifica interseção dos conjuntos de saída
                if t1_exit_set & t2_exit_set:  # Há interseção
                    if t1.source.is_descendant(t2.source):
                        # t1 é preferido pois é descendente de t2
                        transitions_to_remove.add(t2)
                    else:
                        # t2 é preferido pois foi selecionado antes na ordem do documento
                        t1_preempted = True
                        break

            # Se t1 não foi preemptado, adiciona a lista filtrada e remove os conflitantes
            if not t1_preempted:
                for t3 in transitions_to_remove:
                    filtered_transitions.discard(t3)
                filtered_transitions.add(t1)

        return filtered_transitions

    def _compute_exit_set(self, transitions: list[Transition]) -> OrderedSet[StateTransition]:
        """Compute the exit set for a transition."""

        states_to_exit = OrderedSet[StateTransition]()

        for transition in transitions:
            domain = self.get_transition_domain(transition)
            if domain is None:
                continue
            for state in self.sm.configuration:
                if domain is self._root or state.is_descendant(domain):
                    info = StateTransition(transition=transition, state=state)
                    states_to_exit.add(info)

        return states_to_exit

    def _enclosing_target_domain(self, transition: Transition) -> "State | None":
        """UML/PSSM domain when a descendant targets its enclosing composite state."""
        return enclosing_target_domain(transition)

    def get_transition_domain(self, transition: Transition) -> "State | None":
        """
        Return the compound state such that
        1) all states that are exited or entered as a result of taking 'transition' are
           descendants of it
        2) no descendant of it has this property.
        """
        if not transition.targets:
            return None
        if self._complete_on_enclosing_target:
            enclosing = self._enclosing_target_domain(transition)
            if enclosing is not None:
                return enclosing
        states = self.get_effective_target_states(transition)
        source = transition.source
        if not states:  # pragma: no cover - defensive when history recorded empty set
            return self._root
        elif (
            transition.internal
            and source.is_compound
            and all(target.is_descendant(source) for target in transition.targets)
            # An empty history state of the source stands for the source's default entry.
            and all(state == source or state.is_descendant(source) for state in states)
        ):
            return source
        elif transition.is_atomic_internal_self:
            return source
        else:
            return self.find_lcca([transition.source] + list(states)) or self._root

    find_lcca = staticmethod(_find_lcca)

    def get_effective_target_states(self, transition: Transition) -> OrderedSet[State]:
        targets = OrderedSet[State]()
        for state in transition.targets:
            if state.is_history:
                if state.value in self.sm.history_values:
                    targets.update(self.sm.history_values[state.value])
                elif state.transitions:
                    targets.update(
                        state
                        for t in state.transitions
                        for state in self.get_effective_target_states(t)
                    )
                else:
                    targets.add(cast(State, state._parent))
            else:
                targets.add(state)

        return targets

    def _get_args_kwargs(
        self,
        transition: Transition,
        trigger_data: TriggerData,
        target: "State | None" = None,
        source: "State | None" = None,
    ):
        # Generate a unique key for the cache, the cache is invalidated once per loop
        cache_key = (id(transition), id(trigger_data), id(target), id(source))

        # Check the cache for existing results
        if cache_key in self._cache:
            return self._cache[cache_key]

        event_data = EventData(trigger_data=trigger_data, transition=transition)
        # Bind `state`/`target` to the individual state being entered, and
        # `state`/`source` to the individual state being exited, so the generic
        # `on_enter_state`/`on_exit_state` callbacks stay symmetric when crossing
        # compound state boundaries (the transition only knows its own endpoints).
        if target:
            event_data.state = target
            event_data.target = target
        if source:
            event_data.state = source
            event_data.source = source

        args, kwargs = event_data.args, event_data.extended_kwargs

        result = self.sm._callbacks.call(self._prepare_key, *args, **kwargs)
        for new_kwargs in result:
            kwargs.update(new_kwargs)

        # Store the result in the cache
        self._cache[cache_key] = (args, kwargs)
        return args, kwargs

    def _conditions_match(self, transition: Transition, trigger_data: TriggerData):
        registry = self.sm._callbacks._registry
        val_exec = registry.get(transition.validators.key)
        cond_exec = registry.get(transition.cond.key)
        if not self._has_prepare:
            if val_exec is None and cond_exec is None:
                return True
            ctx = self._ensure_ctx()
            ctx.set_from_trigger(trigger_data)
            ctx.set_transition(transition)
            if val_exec is not None:
                val_exec.call_ctx(ctx, None)
            if cond_exec is not None:
                return cond_exec.all_ctx(ctx, self._on_error_handler())
            return True

        args, kwargs = self._get_args_kwargs(transition, trigger_data)
        on_error = self._on_error_handler()

        if val_exec is not None:
            val_exec.call(*args, on_error=None, **kwargs)
        if cond_exec is not None:
            return cond_exec.all(*args, on_error=on_error, **kwargs)
        return True

    def _prepare_exit_states(
        self,
        enabled_transitions: list[Transition],
    ) -> "tuple[Sequence[StateTransition], OrderedSet[State]]":
        """Compute exit set, sort, and update history. Pure computation, no callbacks."""
        if len(enabled_transitions) == 1:
            t_plan = self._transition_plan(enabled_transitions[0])
            if (
                t_plan is not None
                and t_plan.ordered_exit is not None
                and (
                    not t_plan.is_root_domain
                    or len(self.sm.configuration) == len(t_plan.ordered_exit)
                )
            ):
                self._debug("%s States to exit: %s", self._log_id, t_plan.exit_states_ordered)
                for state in t_plan.exited_with_history:
                    self._record_history(state)
                if t_plan.records_root_history:
                    self._record_history(self._root)
                return t_plan.ordered_exit, t_plan.exit_states_ordered

        states_to_exit = self._compute_exit_set(enabled_transitions)

        ordered_states = sorted(
            states_to_exit, key=lambda x: x.state and x.state.document_order or 0, reverse=True
        )
        result = OrderedSet([info.state for info in ordered_states if info.state])
        self._debug("%s States to exit: %s", self._log_id, result)

        # Update history
        for info in ordered_states:
            state = info.state
            if state.history:
                self._record_history(state)
        if self._root.history and any(info.state._parent is self._root for info in ordered_states):
            targeted_histories = {
                target for t in enabled_transitions for target in t._targets if target.is_history
            }
            self._record_history(self._root, skip=targeted_histories)

        return ordered_states, result

    def _record_history(self, state: State, *, skip: "set[State] | None" = None) -> None:
        for history in state.history:
            if skip and history in skip:
                continue
            if history.type.is_deep:
                history_value = [s for s in self.sm.configuration if s.is_descendant(state)]
            else:  # shallow history
                history_value = [s for s in self.sm.configuration if s._parent == state]

            self._debug(
                "%s Saving '%s.%s' history state: '%s'",
                self._log_id,
                state,
                history,
                [s.id for s in history_value],
            )
            if history_value:
                self.sm.history_values[history.value] = history_value
            else:
                self.sm.history_values.pop(history.value, None)

    def _remove_state_from_configuration(self, state: State):
        """Remove a state from the configuration if not using atomic updates."""
        if not self.sm.atomic_configuration_update:
            self.sm._config.discard(state)

    def _execute_transition_content(
        self,
        enabled_transitions: list[Transition],
        trigger_data: TriggerData,
        get_key: Callable[[Transition], str],
        set_target_as_state: bool = False,
        on_error: "Callable[[Exception], None] | None" = None,
        **kwargs_extra,
    ):
        result = []
        registry = self.sm._callbacks._registry
        has_prepare = self._has_prepare
        event = trigger_data.event
        ev_str = str(event) if event is not None else None
        for transition in enabled_transitions:
            key = get_key(transition)
            executor = registry.get(key)
            if not has_prepare:
                if executor is None:
                    continue
                if executor.can_call_noargs:
                    result += executor.call_noargs(ev_str, on_error)
                    continue
                ctx = self._ensure_ctx()
                ctx.set_from_trigger(trigger_data)
                target = transition.target if set_target_as_state else None
                ctx.set_transition(transition, target=target)
                if kwargs_extra:
                    ctx.previous_configuration = kwargs_extra.get("previous_configuration")
                    ctx.new_configuration = kwargs_extra.get("new_configuration")
                    ctx.has_configs = True
                try:
                    result += executor.call_ctx(ctx, on_error)
                finally:
                    ctx.has_configs = False
                continue
            target = transition.target if set_target_as_state else None
            args, kwargs = self._get_args_kwargs(
                transition,
                trigger_data,
                target=target,
            )
            if kwargs_extra:
                kwargs.update(kwargs_extra)

            if executor is not None:
                result += executor.call(*args, on_error=on_error, **kwargs)

        return result

    def _execute_default_history_content(
        self, parent: State, default_history_content: dict[State, Any], trigger_data, **kwargs
    ):
        """Run the default transition of a history state of ``parent`` entered in its place."""
        infos = default_history_content.get(parent)
        if infos:
            self._execute_transition_content(
                [info.transition for info in infos], trigger_data, lambda t: t.on.key, **kwargs
            )

    def _prepare_entry_states(
        self,
        enabled_transitions: list[Transition],
        states_to_exit: OrderedSet[State],
        previous_configuration: OrderedSet[State],
    ) -> _EntryPlan:
        """Compute entry set, ordering, and new configuration. Pure computation, no callbacks.

        Returns:
            (ordered_states, initial_transitions, default_history_content, new_configuration)
        """
        if len(enabled_transitions) == 1:
            t_plan = self._transition_plan(enabled_transitions[0])
            if t_plan is not None:
                if t_plan.unchanged_config:
                    new_configuration = previous_configuration
                elif (
                    t_plan.is_root_domain
                    and t_plan.ordered_exit is not None
                    and len(previous_configuration) == len(t_plan.ordered_exit)
                ):
                    new_configuration = OrderedSet(t_plan.entry_states)
                else:
                    exit_vals = (
                        t_plan.exit_values
                        if t_plan.ordered_exit is not None
                        else {s.value for s in states_to_exit}
                    )
                    new_configuration = OrderedSet(
                        s for s in previous_configuration if s.value not in exit_vals
                    )
                    new_configuration.update(t_plan.entry_states)
                self._debug("%s States to enter: %s", self._log_id, t_plan.entry_states)
                return t_plan.ordered_entry, t_plan.initial_transitions, {}, new_configuration

        states_to_enter = OrderedSet[StateTransition]()
        states_for_default_entry = OrderedSet[StateTransition]()
        default_history_content: dict[State, Any] = {}

        self.compute_entry_set(
            enabled_transitions, states_to_enter, states_for_default_entry, default_history_content
        )

        ordered_states = sorted(
            states_to_enter, key=lambda x: x.state and x.state.document_order or 0
        )

        states_targets_to_enter = OrderedSet(info.state for info in ordered_states if info.state)

        # Build new configuration in a single pass instead of two set operations
        # (- and |) that each allocate an intermediate OrderedSet.
        new_configuration = OrderedSet(
            s for s in previous_configuration if s not in states_to_exit
        )
        new_configuration.update(states_targets_to_enter)
        self._debug("%s States to enter: %s", self._log_id, states_targets_to_enter)

        initial_transitions = {i.state: i.transition for i in states_for_default_entry}
        return ordered_states, initial_transitions, default_history_content, new_configuration

    def _add_state_to_configuration(self, target: State):
        """Add a state to the configuration if not using atomic updates."""
        if not self.sm.atomic_configuration_update:
            self.sm._config.add(target)

    def stop(self):
        """Stop this engine externally (e.g. when a parent cancels a child invocation)."""
        self._debug("%s Stopping engine", self._log_id)
        self.running = False
        try:
            self._invoke_manager.cancel_all()
        except Exception:
            self._debug("%s Error stopping engine", self._log_id, exc_info=True)

    def __del__(self):
        try:
            self._invoke_manager.cancel_all()
        except Exception:
            pass

    def _active_leaf_states(self):
        """Active configuration states that have no active child."""
        config = self.sm.configuration
        parents = {state._parent for state in config}
        return (state for state in config if state.is_atomic or state not in parents)

    def _emit_done_state(
        self,
        parent: State,
        pending_parallels: "dict[State, tuple[tuple, dict]]",
        donedata_args: tuple = (),
        donedata_kwargs: "dict | None" = None,
    ) -> None:
        kwargs = donedata_kwargs or {}
        BoundEvent(
            f"done.state.{parent.id}",
            _sm=self.sm,
            internal=True,
        ).put(*donedata_args, **kwargs)

        grandparent = parent._parent
        if grandparent and grandparent.parallel:
            prev = pending_parallels.get(grandparent)
            if prev is None:
                pending_parallels[grandparent] = (donedata_args, dict(kwargs))
            else:
                prev_args, prev_kwargs = prev
                prev_kwargs.update(kwargs)
                pending_parallels[grandparent] = (donedata_args or prev_args, prev_kwargs)

    def _handle_final_state(
        self,
        target: State,
        on_entry_result: list,
        pending_parallels: "dict[State, tuple[tuple, dict]]",
    ):
        """Handle final state entry: queue done events. No direct callback dispatch."""
        self._debug("%s Reached final state: %s", self._log_id, target)
        if target._parent is None or target._parent._is_root:
            self._invoke_manager.cancel_all()
            self.running = False
        else:
            donedata_args: tuple = ()
            donedata_kwargs: dict = {}
            for item in on_entry_result:
                if not item:
                    continue
                if isinstance(item, dict):
                    donedata_kwargs.update(item)
                else:
                    donedata_args = (item,)

            self._emit_done_state(
                target._parent,
                pending_parallels,
                donedata_args=donedata_args,
                donedata_kwargs=donedata_kwargs,
            )

    def _complete_emptied_regions(
        self,
        states_to_exit: OrderedSet[State],
        new_configuration: OrderedSet[State],
        new_active_parents: "set[State | None]",
        pending_parallels: "dict[State, tuple[tuple, dict]]",
    ) -> None:
        for exited in states_to_exit:
            parent = exited._parent
            if (
                parent is not None
                and parent.is_compound
                and parent not in states_to_exit
                and parent in new_configuration
                and parent not in new_active_parents
            ):
                self._emit_done_state(parent, pending_parallels)

    def _complete_parallels(
        self,
        pending_parallels: "dict[State, tuple[tuple, dict]]",
    ) -> None:
        for grandparent, (donedata_args, donedata_kwargs) in pending_parallels.items():
            if all(self.is_in_final_state(child) for child in grandparent.states):
                BoundEvent(f"done.state.{grandparent.id}", _sm=self.sm, internal=True).put(
                    *donedata_args, **donedata_kwargs
                )
                if grandparent._parent is None or grandparent._parent._is_root:
                    self._root_parallel_final_pending = grandparent

    def _finalize_entry_completions(
        self,
        states_to_exit: OrderedSet[State],
        new_configuration: OrderedSet[State],
        new_active_parents: "set[State | None] | None",
        pending_parallels: "dict[State, tuple[tuple, dict]]",
    ) -> None:
        if new_active_parents is not None and states_to_exit:
            self._complete_emptied_regions(
                states_to_exit, new_configuration, new_active_parents, pending_parallels
            )
        if pending_parallels:
            self._complete_parallels(pending_parallels)

    def _call_state_callbacks(
        self,
        key: str,
        transition: Transition,
        trigger_data: TriggerData,
        ev_str: "str | None",
        on_error: "Callable[[Exception], None] | None",
        target: "State | None" = None,
        source: "State | None" = None,
    ) -> list:
        executor = self.sm._callbacks._registry.get(key)
        if not self._has_prepare:
            if executor is None:
                return []
            if executor.can_call_noargs:
                return executor.call_noargs(ev_str, on_error)
            ctx = self._ensure_ctx()
            ctx.set_from_trigger(trigger_data)
            ctx.set_transition(transition, target=target, source=source)
            return executor.call_ctx(ctx, on_error)
        args, kwargs = self._get_args_kwargs(
            transition, trigger_data, target=target, source=source
        )
        if executor is None:
            return []
        return executor.call(*args, on_error=on_error, **kwargs)

    def _enter_states(
        self,
        enabled_transitions: list[Transition],
        trigger_data: TriggerData,
        states_to_exit: OrderedSet[State],
        previous_configuration: OrderedSet[State],
    ):
        """Enter the states as determined by the given transitions."""
        on_error = self._on_error_handler()
        ordered_states, initial_transitions, default_history_content, new_configuration = (
            self._prepare_entry_states(enabled_transitions, states_to_exit, previous_configuration)
        )

        # For transition 'on' content, use on_error only for non-error.execution
        # events.  During error.execution processing, errors in transition content
        # must propagate to microstep() where _send_error_execution's guard
        # prevents infinite loops (per SCXML spec: errors during error event
        # processing are ignored).
        is_error_execution = bool(
            trigger_data.event and str(trigger_data.event) == _ERROR_EXECUTION
        )
        on_error_transition = None if is_error_execution else on_error
        on_error_initial = self._on_error_initial_handler(on_error, is_error_execution)

        result = self._execute_transition_content(
            enabled_transitions,
            trigger_data,
            lambda t: t.on.key,
            on_error=on_error_transition,
            previous_configuration=previous_configuration,
            new_configuration=new_configuration,
        )

        if self.sm.atomic_configuration_update:
            self.sm.configuration = new_configuration

        # The root is never entered, so its default history content runs before its children.
        if default_history_content:
            self._execute_default_history_content(
                self._root,
                default_history_content,
                trigger_data,
                previous_configuration=previous_configuration,
                new_configuration=new_configuration,
            )

        new_active_parents = (
            {s._parent for s in new_configuration} if self._may_have_empty_regions else None
        )
        pending_parallels: dict[State, tuple[tuple, dict]] = {}
        registry = self.sm._callbacks._registry
        ev = trigger_data.event
        ev_str = str(ev) if ev is not None else None
        for info in ordered_states:
            target = info.state
            self._debug("%s Entering state: %s", self._log_id, target)
            self._add_state_to_configuration(target)

            on_entry_result = self._call_state_callbacks(
                target.enter.key, info.transition, trigger_data, ev_str, on_error, target=target
            )

            initial_transition = initial_transitions.get(target)
            if initial_transition is not None and initial_transition.on.key in registry:
                self._call_state_callbacks(
                    initial_transition.on.key,
                    initial_transition,
                    trigger_data,
                    ev_str,
                    on_error_initial,
                )

            if default_history_content:
                self._execute_default_history_content(
                    target,
                    default_history_content,
                    trigger_data,
                    previous_configuration=previous_configuration,
                    new_configuration=new_configuration,
                )

            # Mark state for invocation if it has invoke callbacks registered
            if target.invoke.key in registry:
                self._invoke_manager.mark_for_invoke(target, trigger_data.kwargs)

            if target.final:
                self._handle_final_state(target, on_entry_result, pending_parallels)
            elif (
                new_active_parents is not None
                and self._allow_empty_regions
                and target.is_compound
                and target not in new_active_parents
            ):
                self._emit_done_state(target, pending_parallels)

        if new_active_parents is not None or pending_parallels:
            self._finalize_entry_completions(
                states_to_exit, new_configuration, new_active_parents, pending_parallels
            )
        return result

    def compute_entry_set(
        self, transitions, states_to_enter, states_for_default_entry, default_history_content
    ):
        """
        Compute the set of states to be entered based on the given transitions.

        Args:
            transitions: A list of transitions.
            states_to_enter: A set to store the states that need to be entered.
            states_for_default_entry: A set to store compound states requiring default entry
            processing.
            default_history_content: A dictionary to hold temporary content for history states.
        """
        for transition in transitions:
            # Determine the ancestor state (transition domain)
            ancestor = self.get_transition_domain(transition)
            if (
                ancestor is not None
                and not ancestor._is_root
                and (
                    ancestor in transition.targets
                    or (
                        self._complete_on_enclosing_target
                        and len(transition.targets) == 1
                        and ancestor._parent == transition.targets[0]
                    )
                )
            ):
                continue

            # Process each target state of the transition
            for target_state in transition.targets:
                info = StateTransition(transition=transition, state=target_state)
                self.add_descendant_states_to_enter(
                    info, states_to_enter, states_for_default_entry, default_history_content
                )

            # Add ancestor states to enter for each effective target state
            for effective_target in self.get_effective_target_states(transition):
                if effective_target == ancestor:
                    continue
                info = StateTransition(transition=transition, state=effective_target)
                self.add_ancestor_states_to_enter(
                    info,
                    ancestor,
                    states_to_enter,
                    states_for_default_entry,
                    default_history_content,
                )

    def add_descendant_states_to_enter(
        self,
        info: StateTransition,
        states_to_enter,
        states_for_default_entry,
        default_history_content,
    ):
        """
        Add the given state and its descendants to the entry set.

        Args:
            state: The state to add to the entry set.
            states_to_enter: A set to store the states that need to be entered.
            states_for_default_entry: A set to track compound states requiring default entry
            processing.
            default_history_content: A dictionary to hold temporary content for history states.
        """
        state = info.state

        if state and state.is_history:
            self._add_history_states_to_enter(
                info,
                cast(HistoryState, state),
                states_to_enter,
                states_for_default_entry,
                default_history_content,
            )
            return

        # Add the state to the entry set
        states_to_enter.add(info)
        state = info.state

        if state.parallel:
            self._add_regions_to_enter(
                info, states_to_enter, states_for_default_entry, default_history_content
            )
        elif state.is_compound:
            self._add_initial_states_to_enter(
                info, states_to_enter, states_for_default_entry, default_history_content
            )

    def _add_history_states_to_enter(
        self,
        info: StateTransition,
        state: HistoryState,
        states_to_enter,
        states_for_default_entry,
        default_history_content,
    ):
        """Add the states a history state stands for.

        Those it recorded; else its default transition's targets, whose content runs on entry
        of the parent; else the parent's own default entry.
        """
        parent = cast(State, state._parent)
        if state.value in self.sm.history_values:
            self._debug(
                "%s History state '%s.%s' %s restoring: '%s'",
                self._log_id,
                parent,
                state,
                state.type.value,
                [s.id for s in self.sm.history_values[state.value]],
            )
            infos = [
                StateTransition(transition=info.transition, state=history_state)
                for history_state in self.sm.history_values[state.value]
            ]
            for info_to_add in infos:
                if state.type.is_deep:
                    states_to_enter.add(info_to_add)
                else:
                    self.add_descendant_states_to_enter(
                        info_to_add,
                        states_to_enter,
                        states_for_default_entry,
                        default_history_content,
                    )
        elif state.transitions:
            self._debug(
                "%s History state '%s.%s' default content: %s",
                self._log_id,
                parent,
                state,
                [t.target.id for t in state.transitions if t.target],
            )
            infos = [
                StateTransition(transition=transition, state=cast(State, transition.target))
                for transition in state.transitions
            ]
            default_history_content[parent] = infos
            for info_to_add in infos:
                self.add_descendant_states_to_enter(
                    info_to_add,
                    states_to_enter,
                    states_for_default_entry,
                    default_history_content,
                )
        else:
            self._debug(
                "%s History state '%s.%s' has no content, default entry of '%s'",
                self._log_id,
                parent,
                state,
                parent,
            )
            parent_info = StateTransition(transition=info.transition, state=parent)
            if self.get_transition_domain(info.transition) == parent:
                # The parent stays active: only its default descendants are entered.
                self._add_initial_states_to_enter(
                    parent_info, states_to_enter, states_for_default_entry, default_history_content
                )
            else:
                self.add_descendant_states_to_enter(
                    parent_info, states_to_enter, states_for_default_entry, default_history_content
                )
            return

        for info_to_add in infos:
            self.add_ancestor_states_to_enter(
                info_to_add,
                parent,
                states_to_enter,
                states_for_default_entry,
                default_history_content,
            )

    def _add_regions_to_enter(
        self,
        info: StateTransition,
        states_to_enter,
        states_for_default_entry,
        default_history_content,
    ):
        """Add each region of a parallel state, unless a state inside it is already entered."""
        for child_state in info.state.states:
            if not any(s.state.is_descendant(child_state) for s in states_to_enter):
                info_to_add = StateTransition(transition=info.transition, state=child_state)
                self.add_descendant_states_to_enter(
                    info_to_add,
                    states_to_enter,
                    states_for_default_entry,
                    default_history_content,
                )

    def _add_initial_states_to_enter(
        self,
        info: StateTransition,
        states_to_enter,
        states_for_default_entry,
        default_history_content,
    ):
        """Add the states a compound state's initial transition targets."""
        state = info.state
        transition = next((t for t in state.transitions if t.initial), None)
        if transition is None:
            return
        states_for_default_entry.add(StateTransition(transition=transition, state=state))
        # Process all targets (supports multi-target initial transitions for parallel regions)
        for initial_target in transition.targets:
            info_initial = StateTransition(transition=transition, state=initial_target)
            self.add_descendant_states_to_enter(
                info_initial,
                states_to_enter,
                states_for_default_entry,
                default_history_content,
            )
        for initial_target in transition.targets:
            info_initial = StateTransition(transition=transition, state=initial_target)
            self.add_ancestor_states_to_enter(
                info_initial,
                state,
                states_to_enter,
                states_for_default_entry,
                default_history_content,
            )

    def add_ancestor_states_to_enter(
        self,
        info: StateTransition,
        ancestor,
        states_to_enter,
        states_for_default_entry,
        default_history_content,
    ):
        """
        Add ancestors of the given state to the entry set.

        Args:
            state: The state whose ancestors are to be added.
            ancestor: The upper bound ancestor (exclusive) to stop at.
            states_to_enter: A set to store the states that need to be entered.
            states_for_default_entry: A set to track compound states requiring default entry
            processing.
            default_history_content: A dictionary to hold temporary content for history states.
        """
        state = info.state
        assert state
        for anc in state.ancestors(parent=ancestor):
            # Add the ancestor to the entry set
            info_to_add = StateTransition(transition=info.transition, state=anc)
            states_to_enter.add(info_to_add)

            if anc.parallel:
                # Handle parallel states
                for child in anc.states:
                    if not any(s.state.is_descendant(child) for s in states_to_enter):
                        info_to_add = StateTransition(transition=info.transition, state=child)
                        self.add_descendant_states_to_enter(
                            info_to_add,
                            states_to_enter,
                            states_for_default_entry,
                            default_history_content,
                        )

    def _check_root_final_state(self):
        """SCXML spec: terminate when the root configuration is final.

        For top-level parallel states, the machine terminates when all child
        regions have reached their final states — equivalent to the SCXML
        algorithm's ``isInFinalState(scxml_element)`` check.

        Uses a flag set by ``_handle_final_state`` (Information Expert) to
        avoid re-scanning top-level states on every macrostep.  The flag is
        deferred because ``done.state`` events queued by ``_handle_final_state``
        may trigger transitions that exit the parallel, so we verify the
        parallel is still in the configuration before terminating.
        """
        state = self._root_parallel_final_pending
        if state is None:
            return
        self._root_parallel_final_pending = None
        # A done.state transition may have exited the parallel; verify it's
        # still in the configuration before terminating.
        if state in self.sm.configuration and self.is_in_final_state(state):
            self._invoke_manager.cancel_all()
            self.running = False

    def is_in_final_state(self, state: State) -> bool:
        """Whether every region of a parallel state, or a compound state, rests in a final child.

        An atomic state has no children, so it never does.
        """
        if state.parallel:
            return all(self.is_in_final_state(s) for s in state.states)
        config = self.sm.configuration
        if not self._may_have_empty_regions:
            return any(s.final and s in config for s in state.states)
        has_active_child = False
        for s in state.states:
            if s in config:
                if s.final:
                    return True
                has_active_child = True
        return not has_active_child and state.is_compound and state in config
