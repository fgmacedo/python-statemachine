from collections.abc import Callable
from collections.abc import MutableSet
from time import monotonic
from time import sleep
from typing import TYPE_CHECKING
from typing import Any
from typing import cast

from statemachine.event import BoundEvent
from statemachine.event import Event
from statemachine.orderedset import OrderedSet

from ..callbacks import CallbacksExecutor
from ..configuration import Configuration
from ..event_data import EMPTY_KWARGS
from ..event_data import DispatchContext
from ..event_data import TriggerData
from ..exceptions import InvalidDefinition
from ..exceptions import TransitionNotAllowed
from ..execution_plan import StaticTransitionPlan
from ..state import InstanceState
from ..state import State
from ..transition import Transition
from .base import _ERROR_EXECUTION
from .base import _PLAN_MISSING
from .base import BaseEngine
from .base import _processing_step
from .base import _running_engine

if TYPE_CHECKING:
    from ..statemachine import StateChart

_EMPTY_TRANSITIONS: OrderedSet[Transition] = OrderedSet()

_OptionalExecutor = CallbacksExecutor | None
_ExitStep = tuple[State, _OptionalExecutor]
_EnterStep = tuple[
    State,
    Transition,
    _OptionalExecutor,
    Transition | None,
    _OptionalExecutor,
]


class _BoundStaticPlan:
    """Per-instance binding of a :class:`StaticTransitionPlan` to resolved callback executors."""

    __slots__ = (
        "before_exec",
        "exit_steps",
        "exit_execs",
        "on_exec",
        "enter_steps",
        "enter_execs",
        "after_exec",
        "invoke_states",
        "has_mid_callbacks",
    )

    def __init__(
        self,
        before_exec: "CallbacksExecutor | None",
        exit_steps: "tuple[_ExitStep, ...]",
        on_exec: "CallbacksExecutor | None",
        enter_steps: "tuple[_EnterStep, ...]",
        after_exec: "CallbacksExecutor | None",
        invoke_states: "tuple[State, ...]",
    ) -> None:
        self.before_exec = before_exec
        self.exit_steps = exit_steps
        self.exit_execs = tuple((st, ex) for st, ex in exit_steps if ex is not None)
        self.on_exec = on_exec
        self.enter_steps = enter_steps
        self.enter_execs = tuple(
            entry for entry in enter_steps if entry[2] is not None or entry[4] is not None
        )
        self.after_exec = after_exec
        self.invoke_states = invoke_states
        self.has_mid_callbacks = bool(self.exit_execs or on_exec is not None or self.enter_execs)


class SyncEngine(BaseEngine):
    _is_sync: bool = True

    def __init__(self, sm: "StateChart"):
        super().__init__(sm)
        self._bound_plans: "dict[int, _BoundStaticPlan] | None" = None

    def _on_callbacks_changed(self) -> None:
        super()._on_callbacks_changed()
        if self._bound_plans is not None:
            self._bound_plans.clear()

    def _get_bound_plan(
        self,
        transition: Transition,
        t_plan: StaticTransitionPlan,
        registry: "dict[str, CallbacksExecutor]",
    ) -> "_BoundStaticPlan | None":
        """Return or build the per-instance :class:`_BoundStaticPlan` for static exits."""
        plans = self._bound_plans
        if plans is None:
            plans = {}
            self._bound_plans = plans
        tid = id(transition)
        bplan = plans.get(tid)
        if bplan is not None:
            return bplan
        if t_plan.ordered_exit is None:
            return None

        before_exec = registry.get(transition.before.key)
        on_exec = registry.get(transition.on.key)
        after_exec = registry.get(transition.after.key)

        exit_steps: tuple[_ExitStep, ...] = tuple(
            (info.state, registry.get(info.state.exit.key)) for info in t_plan.ordered_exit
        )

        init_transitions = t_plan.initial_transitions
        enter_steps: list[_EnterStep] = []
        invoke_states: list[State] = []
        for info in t_plan.ordered_entry:
            target = info.state
            if target.invoke.key in registry:
                invoke_states.append(target)
            enter_ex = registry.get(target.enter.key)
            init_t = init_transitions.get(target) if init_transitions else None
            init_ex = registry.get(init_t.on.key) if init_t is not None else None
            enter_steps.append((target, info.transition, enter_ex, init_t, init_ex))

        bplan = _BoundStaticPlan(
            before_exec=before_exec,
            exit_steps=exit_steps,
            on_exec=on_exec,
            enter_steps=tuple(enter_steps),
            after_exec=after_exec,
            invoke_states=tuple(invoke_states),
        )
        plans[tid] = bplan
        return bplan

    def _refresh_bound_plan(
        self,
        transition: Transition,
        t_plan: StaticTransitionPlan,
        bplan: _BoundStaticPlan,
        gen: int,
    ) -> "tuple[_BoundStaticPlan, int]":
        if self._callbacks_generation == gen:
            return bplan, gen
        refreshed = self._get_bound_plan(transition, t_plan, self.sm._callbacks._registry)
        assert refreshed is not None
        return refreshed, self._callbacks_generation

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

    def start(self, **kwargs):
        if self.sm.current_state_value is not None:
            return

        self.activate_initial_state(**kwargs)

    def activate_initial_state(self, **kwargs):
        """
        Activate the initial state.

        Called automatically on state machine creation from sync code, but in
        async code, the user must call this method explicitly.

        Given how async works on python, there's no built-in way to activate the initial state that
        may depend on async code from the StateMachine.__init__ method.
        """
        if self.sm.current_state_value is None:
            if (
                not kwargs
                and not self.sm.start_configuration_values
                and not self._has_prepare
                and not self._may_have_empty_regions
                and not self._debug_enabled
                and not self.sm._callbacks._registry
            ):
                entry_states = self._compiled.default_initial_entry_states()
                if entry_states is not None:
                    if len(entry_states) == 1:
                        self.sm._config.set_single_value(entry_states[0].value)
                    else:
                        self.sm._config.set_many_states(entry_states)
                    if self._compiled.has_eventless or (
                        self.external_queue._queue is not None
                        and not self.external_queue.is_empty()
                    ):
                        return self.processing_loop()
                    return None
            trigger_data = BoundEvent("__initial__", _sm=self.sm).build_trigger(
                machine=self.sm, **kwargs
            )
            transitions = self._initial_transitions(trigger_data)
            self._processing.acquire(blocking=False)
            try:
                with _processing_step(self):
                    self._enter_states(transitions, trigger_data, OrderedSet(), OrderedSet())
            finally:
                self._reset_ctx()
                self._processing.release()
        return self.processing_loop()

    def processing_loop(self):
        """Process event triggers.

        The event is put on a queue, and only the first event will have the result collected.

        .. note::
            While processing the queue items, if others events are generated, they
            will be processed sequentially (and not nested).

        """
        if not self._processing.acquire(blocking=False):
            return None

        self._debug("%s Processing loop started: %s", self._log_id, self.sm.current_state_value)
        try:
            first_result = self._run_locked_loop(self._sentinel)
        finally:
            self._processing.release()
        self._dekker_drain()
        self._debug("%s Processing loop ended", self._log_id)
        return first_result if first_result is not self._sentinel else None

    def _run_locked_loop(self, first_result: Any) -> Any:
        token = _running_engine.set(self)
        try:
            return self._run_locked_body(first_result)
        finally:
            self._reset_ctx()
            _running_engine.reset(token)

    def _run_locked_body(self, first_result: Any) -> Any:
        took_events = True
        while took_events and self.running:
            self.clear_cache()
            try:
                took_events = self._run_macrostep()
                self._invoke_manager.spawn_pending_sync()
            except Exception:
                self.clear()
                raise
            self._check_root_final_state()
            if not self.running:
                break

            took_external_events, first_result = self._take_due_external_event(first_result)
            took_events = took_events or took_external_events

        if not self.running:
            self._drop_external_events()
        return first_result

    def _dekker_drain(self) -> None:
        """Drain triggers queued by concurrent threads while direct dispatch released the lock."""
        ext_q = self.external_queue
        while self.running and ext_q._queue is not None and not ext_q.is_empty():
            if not self._processing.acquire(blocking=False):
                return
            try:
                self._run_locked_loop(self._sentinel)
            finally:
                self._processing.release()

    def dispatch_external(
        self,
        bound_event: Event,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] = EMPTY_KWARGS,
    ) -> Any:
        """Execute an uncontended external event directly, or enqueue when busy/reentrant."""
        if not self.running or _running_engine.get() is self:
            bound_event.put(*args, **kwargs)
            return self.processing_loop()

        if not self._processing.acquire(blocking=False):
            bound_event.put(*args, **kwargs)
            return self.processing_loop()

        try:
            result = self._dispatch_external_locked(bound_event, args, kwargs)
        finally:
            self._processing.release()
        self._dekker_drain()
        return result if result is not self._sentinel else None

    def _dispatch_external_locked(
        self,
        bound_event: Event,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] = EMPTY_KWARGS,
    ) -> Any:
        ext_q = self.external_queue
        int_q = self.internal_queue
        inv = self._invoke_manager
        compiled = self._compiled
        if (
            not self.running
            or self._debug_enabled
            or (ext_q._queue is not None and not ext_q.is_empty())
            or (int_q._queue is not None and not int_q.is_empty())
            or compiled.has_eventless
            or self._has_prepare
            or inv._active
            or inv._pending
            or inv._pending_outcomes
            or self._root_parallel_final_pending is not None
        ):
            if not self.running and not self.sm.allow_event_without_transition:
                raise TransitionNotAllowed(bound_event, self.sm.configuration)
            if self.running:
                ext_q.put(bound_event.build_trigger(*args, machine=self.sm, **kwargs))
            return self._run_locked_loop(self._sentinel)

        token = _running_engine.set(self)
        try:
            self._macrostep_count += 1
            self._microstep_count = 0
            result = self._direct_step(bound_event, args, kwargs)
            if (
                inv._pending
                or (int_q._queue is not None and not int_q.is_empty())
                or (ext_q._queue is not None and not ext_q.is_empty())
                or self._root_parallel_final_pending is not None
                or not self.running
            ):
                result = self._run_locked_body(result)
        finally:
            self._reset_ctx()
            _running_engine.reset(token)
        return result

    def _direct_step(
        self,
        bound_event: Event,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Select and execute an external event directly from the raw model state."""
        sm = self.sm
        config = sm._config
        raw_val = getattr(config._model, config._state_field, None)
        if self._may_have_empty_regions or (
            isinstance(raw_val, MutableSet) and type(raw_val) is not OrderedSet
        ):
            self.clear_cache()
            return self._take_external_event(
                bound_event.build_trigger(*args, machine=sm, **kwargs)
            )

        if raw_val is None:
            return self._no_transition_result(bound_event)

        registry = sm._callbacks._registry
        if type(raw_val) is OrderedSet:
            return self._direct_multi_state_step(bound_event, raw_val, registry, args, kwargs)

        raw_state = sm.states_map[raw_val]
        selected: Transition | None = None
        if raw_state.is_atomic:
            selected = self._select_for_atomic_state(
                raw_state, bound_event, registry, args, kwargs
            )
        if selected is None:
            return self._no_transition_result(bound_event)
        return self._direct_single_transition(
            selected, bound_event, raw_val, 1, registry, args, kwargs
        )

    def _no_transition_result(self, bound_event: Event) -> Any:
        if not self.sm.allow_event_without_transition:
            raise TransitionNotAllowed(bound_event, self.sm.configuration)
        return self._sentinel

    def _select_for_atomic_state(
        self,
        raw_state: State,
        bound_event: Event,
        registry: "dict[str, CallbacksExecutor]",
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> "Transition | None":
        compiled = self._compiled
        event_str = bound_event.id
        candidates = compiled._event_match_cache.get((id(raw_state), event_str))
        if candidates is None:
            candidates = compiled.match_event(raw_state, event_str)
        if not candidates:
            return None
        if not registry:
            return candidates[0]
        return self._match_candidates(candidates, bound_event, registry, args, kwargs)

    def _ensure_direct_ctx(
        self,
        bound_event: Event,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> DispatchContext:
        ctx = self._ensure_ctx()
        if ctx.event is not bound_event:
            ctx.set_payload(bound_event, args, kwargs)
        return ctx

    def _candidate_matches(
        self,
        transition: Transition,
        bound_event: Event,
        registry: "dict[str, CallbacksExecutor]",
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        ctx: "DispatchContext | None",
    ) -> "tuple[bool, DispatchContext | None]":
        val_exec = registry.get(transition.validators.key)
        cond_exec = registry.get(transition.cond.key)
        if val_exec is None and cond_exec is None:
            return True, ctx
        if (val_exec is None or val_exec.can_call_noargs) and (
            cond_exec is None or cond_exec.can_call_noargs
        ):
            if val_exec is not None:
                val_exec.call_noargs(bound_event.id, None)
            return cond_exec is None or cond_exec.all_noargs(self._on_error_handler()), ctx
        if ctx is None:
            ctx = self._ensure_direct_ctx(bound_event, args, kwargs)
        ctx.set_transition(transition)
        if val_exec is not None:
            val_exec.call_ctx(ctx, None)
        return cond_exec is None or cond_exec.all_ctx(ctx, self._on_error_handler()), ctx

    def _match_candidates(
        self,
        candidates: "tuple[Transition, ...]",
        bound_event: Event,
        registry: "dict[str, CallbacksExecutor]",
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> "Transition | None":
        ctx: DispatchContext | None = None
        for transition in candidates:
            matched, ctx = self._candidate_matches(
                transition, bound_event, registry, args, kwargs, ctx
            )
            if matched:
                return transition
        return None

    def _direct_multi_state_step(
        self,
        bound_event: Event,
        raw_val: OrderedSet[Any],
        registry: "dict[str, CallbacksExecutor]",
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        states_map = self.sm.states_map
        enabled: list[Transition] = []
        for val in raw_val:
            raw_state = states_map[val]
            if not raw_state.is_atomic:
                continue
            picked = self._select_for_atomic_state(raw_state, bound_event, registry, args, kwargs)
            if picked is not None:
                enabled.append(picked)

        if not enabled:
            return self._no_transition_result(bound_event)
        if len(enabled) > 1:
            enabled = list(self._filter_conflicting_transitions(OrderedSet(enabled)))
        if len(enabled) == 1:
            return self._direct_single_transition(
                enabled[0], bound_event, raw_val, len(raw_val), registry, args, kwargs
            )
        return self._fallback_microstep(enabled, bound_event, args, kwargs)

    def _fallback_microstep(
        self,
        transitions: list[Transition],
        bound_event: Event,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        self.clear_cache()
        ctx = self._ctx
        td = (
            ctx.trigger_data
            if (ctx is not None and ctx.event is bound_event and ctx.trigger_data is not None)
            else bound_event.build_trigger(*args, machine=self.sm, **kwargs)
        )
        try:
            return self.microstep(transitions, td)
        except Exception:
            self.clear()
            raise

    @staticmethod
    def _apply_static_config(
        config: Configuration,
        t_plan: StaticTransitionPlan,
        raw_val: Any,
    ) -> None:
        entry_states = t_plan.entry_states
        if t_plan.is_root_domain:
            if len(entry_states) == 1:
                config.set_single_value(entry_states[0].value)
            else:
                config.set_many_states(entry_states)
        else:
            config.replace_ordered_values(
                cast(OrderedSet[Any], raw_val), t_plan.exit_values, entry_states
            )

    def _direct_single_transition(
        self,
        transition: Transition,
        bound_event: Event,
        raw_val: Any,
        prev_len: int,
        registry: "dict[str, CallbacksExecutor]",
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        compiled = self._compiled
        t_plan = compiled._default_plan_cache.get(id(transition), _PLAN_MISSING)
        if t_plan is _PLAN_MISSING:
            t_plan = self._transition_plan(transition)
        if (
            t_plan is None
            or bound_event.id == _ERROR_EXECUTION
            or t_plan.has_final
            or (
                not t_plan.is_root_domain
                and not t_plan.unchanged_config
                and type(raw_val) is not OrderedSet
            )
            or (
                t_plan.ordered_exit is None
                and not (t_plan.is_root_domain and type(raw_val) is OrderedSet)
            )
            or (
                t_plan.ordered_exit is not None
                and t_plan.is_root_domain
                and prev_len != len(t_plan.ordered_exit)
            )
        ):
            return self._fallback_microstep([transition], bound_event, args, kwargs)

        if not registry:
            self._microstep_count += 1
            if compiled.has_history:
                self._record_static_history(t_plan, raw_val)
            if not t_plan.unchanged_config:
                self._apply_static_config(self.sm._config, t_plan, raw_val)
            return None

        bplan = self._get_bound_plan(transition, t_plan, registry)
        if bplan is None:
            return self._fallback_microstep([transition], bound_event, args, kwargs)
        return self._execute_static_transition(
            transition, t_plan, bplan, bound_event, raw_val, args, kwargs
        )

    def _invoke_exec(
        self,
        executor: CallbacksExecutor,
        event_str: str,
        on_error: "Callable[[Exception], None] | None",
        get_ctx: "Callable[[], DispatchContext]",
        transition: Transition,
        *,
        target: "State | None" = None,
        source: "State | None" = None,
        extra_configs: "tuple[OrderedSet[State], OrderedSet[State]] | None" = None,
    ) -> list[Any]:
        if self._has_prepare:
            td = get_ctx().get_trigger_data()
            call_args, call_kw = self._get_args_kwargs(
                transition, td, target=target, source=source
            )
            if extra_configs is not None:
                call_kw = {
                    **call_kw,
                    "previous_configuration": extra_configs[0],
                    "new_configuration": extra_configs[1],
                }
            return executor.call(*call_args, on_error=on_error, **call_kw)
        if executor.can_call_noargs:
            return executor.call_noargs(event_str, on_error)
        ctx = get_ctx()
        ctx.set_transition(transition, target=target, source=source)
        if extra_configs is not None:
            ctx.previous_configuration = extra_configs[0]
            ctx.new_configuration = extra_configs[1]
            ctx.has_configs = True
            try:
                return executor.call_ctx(ctx, on_error)
            finally:
                ctx.has_configs = False
        return executor.call_ctx(ctx, on_error)

    def _compute_static_configurations(
        self,
        t_plan: StaticTransitionPlan,
        raw_val: Any,
    ) -> "tuple[OrderedSet[State], OrderedSet[State]]":
        config = self.sm._config
        prev_cfg = (
            OrderedSet(config._instance_states[v] for v in raw_val)
            if type(raw_val) is OrderedSet
            else OrderedSet((config._instance_states[raw_val],))
        )
        if t_plan.unchanged_config:
            return prev_cfg, prev_cfg
        if t_plan.is_root_domain:
            return prev_cfg, OrderedSet(t_plan.entry_states)
        new_cfg = OrderedSet(s for s in prev_cfg if s.value not in t_plan.exit_values)
        new_cfg.update(t_plan.entry_states)
        return prev_cfg, new_cfg

    def _run_static_exit(
        self,
        transition: Transition,
        t_plan: StaticTransitionPlan,
        bplan: _BoundStaticPlan,
        gen: int,
        non_atomic: bool,
        event_str: str,
        on_error: "Callable[[Exception], None] | None",
        get_ctx: "Callable[[], DispatchContext]",
    ) -> "tuple[_BoundStaticPlan, int]":
        if not non_atomic and not bplan.exit_execs:
            return bplan, gen

        config = self.sm._config
        is_single_root = t_plan.is_root_domain and len(bplan.exit_steps) == 1
        idx = 0
        n_steps = len(bplan.exit_steps)
        while idx < n_steps:
            state, exit_ex = bplan.exit_steps[idx]
            if exit_ex is not None:
                self._invoke_exec(exit_ex, event_str, on_error, get_ctx, transition, source=state)
                bplan, gen = self._refresh_bound_plan(transition, t_plan, bplan, gen)
            if non_atomic:
                if is_single_root:
                    config.set_single_value(None)
                else:
                    config.discard(state)
            idx += 1
        return bplan, gen

    def _run_static_enter(
        self,
        transition: Transition,
        t_plan: StaticTransitionPlan,
        bplan: _BoundStaticPlan,
        gen: int,
        non_atomic: bool,
        raw_val: Any,
        event_str: str,
        on_error: "Callable[[Exception], None] | None",
        get_ctx: "Callable[[], DispatchContext]",
    ) -> "tuple[_BoundStaticPlan, int]":
        config = self.sm._config
        if not non_atomic:
            if not t_plan.unchanged_config:
                self._apply_static_config(config, t_plan, raw_val)
            if not bplan.enter_execs:
                return bplan, gen

        is_single_entry = t_plan.is_root_domain and len(bplan.enter_steps) == 1
        idx = 0
        n_steps = len(bplan.enter_steps)
        while idx < n_steps:
            target, trans, enter_ex, init_t, init_ex = bplan.enter_steps[idx]
            if non_atomic:
                if is_single_entry:
                    config.set_single_value(target.value)
                else:
                    config.add(target)
            if enter_ex is not None:
                self._invoke_exec(enter_ex, event_str, on_error, get_ctx, trans, target=target)
                prev_gen = gen
                bplan, gen = self._refresh_bound_plan(transition, t_plan, bplan, gen)
                if gen != prev_gen:
                    init_ex = bplan.enter_steps[idx][4]
            if init_ex is not None:
                self._invoke_exec(init_ex, event_str, on_error, get_ctx, cast(Transition, init_t))
                bplan, gen = self._refresh_bound_plan(transition, t_plan, bplan, gen)
            idx += 1
        return bplan, gen

    def _run_static_after(
        self,
        transition: Transition,
        after_exec: CallbacksExecutor,
        event_str: str,
        get_ctx: "Callable[[], DispatchContext]",
    ) -> None:
        try:
            self._invoke_exec(
                after_exec,
                event_str,
                None,
                get_ctx,
                transition,
                target=transition.target,
            )
        except InvalidDefinition:
            self.clear()
            raise
        except Exception as e:
            if self.sm.catch_errors_as_events:
                self._send_error_execution(e, get_ctx().get_trigger_data())
            else:
                self.clear()
                raise

    def _run_static_phases(
        self,
        transition: Transition,
        t_plan: StaticTransitionPlan,
        bplan: _BoundStaticPlan,
        raw_val: Any,
        event_str: str,
        on_error: "Callable[[Exception], None] | None",
        get_ctx: "Callable[[], DispatchContext]",
    ) -> "tuple[list[Any], _BoundStaticPlan]":
        result: list[Any] = []
        gen = self._callbacks_generation

        if bplan.before_exec is not None:
            result += self._invoke_exec(bplan.before_exec, event_str, None, get_ctx, transition)
            bplan, gen = self._refresh_bound_plan(transition, t_plan, bplan, gen)

        if self._compiled.has_history:
            self._record_static_history(t_plan, raw_val)

        non_atomic = not self.sm.atomic_configuration_update and bplan.has_mid_callbacks
        bplan, gen = self._run_static_exit(
            transition, t_plan, bplan, gen, non_atomic, event_str, on_error, get_ctx
        )

        if bplan.on_exec is not None:
            extra_configs = (
                self._compute_static_configurations(t_plan, raw_val)
                if (bplan.on_exec.needs_configurations or self._has_prepare)
                else None
            )
            result += self._invoke_exec(
                bplan.on_exec,
                event_str,
                on_error,
                get_ctx,
                transition,
                extra_configs=extra_configs,
            )
            bplan, gen = self._refresh_bound_plan(transition, t_plan, bplan, gen)

        bplan, gen = self._run_static_enter(
            transition, t_plan, bplan, gen, non_atomic, raw_val, event_str, on_error, get_ctx
        )

        if bplan.invoke_states:
            td_kwargs = get_ctx().get_trigger_data().kwargs
            for state in bplan.invoke_states:
                self._invoke_manager.mark_for_invoke(state, td_kwargs)

        return result, bplan

    def _execute_static_transition(
        self,
        transition: Transition,
        t_plan: StaticTransitionPlan,
        bplan: _BoundStaticPlan,
        bound_event: Event,
        raw_val: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Run ``before -> exit -> on -> enter -> after`` using prebound static plan executors."""
        sm = self.sm
        config = sm._config
        event_str = bound_event.id
        self._microstep_count += 1
        on_error = self._on_error_handler()
        ctx: DispatchContext | None = None

        def _get_ctx() -> DispatchContext:
            nonlocal ctx
            if ctx is None:
                ctx = self._ensure_direct_ctx(bound_event, args, kwargs)
            return ctx

        try:
            result, bplan = self._run_static_phases(
                transition, t_plan, bplan, raw_val, event_str, on_error, _get_ctx
            )
        except InvalidDefinition:
            config.restore_raw_value(raw_val)
            self.clear()
            raise
        except Exception as e:
            config.restore_raw_value(raw_val)
            if sm.catch_errors_as_events:
                self._send_error_execution(e, _get_ctx().get_trigger_data())
                return None
            self.clear()
            raise

        if bplan.after_exec is not None:
            self._run_static_after(transition, bplan.after_exec, event_str, _get_ctx)

        if not result:
            return None
        return result[0] if len(result) == 1 else result

    def _run_macrostep(self) -> bool:
        """Take eventless transitions and internal events until neither enables a transition.

        Returns whether any transition was taken. The internal queue is empty on return.
        """
        has_eventless = self._compiled.has_eventless
        if not has_eventless and self.internal_queue.is_empty():
            return False

        took_events = False
        while True:
            self._microstep_count = 0
            self._debug(
                "%s Macrostep %d: eventless/internal queue",
                self._log_id,
                self._macrostep_count,
            )

            self.clear_cache()
            if has_eventless:
                internal_event = TriggerData(self.sm, event=None)
                enabled_transitions = self.select_eventless_transitions(internal_event)
            else:
                enabled_transitions = _EMPTY_TRANSITIONS
            if not enabled_transitions:
                if self.internal_queue.is_empty():
                    return took_events
                internal_event = self.internal_queue.pop()
                enabled_transitions = self.select_transitions(internal_event)
            if enabled_transitions:
                self._debug("%s Enabled transitions: %s", self._log_id, enabled_transitions)
                took_events = True
                self.microstep(list(enabled_transitions), internal_event)

    def _take_due_external_event(self, first_result):
        """Take the external event at the head of the queue, if it is due.

        One at a time, so the macrostep that follows runs the internal events and eventless
        transitions it enabled before the next external event is taken.

        Returns whether the queue held an event, and ``first_result`` updated with the result
        of the first event that enabled a transition.
        """
        self._debug("%s Macrostep %d: external queue", self._log_id, self._macrostep_count)
        if self.external_queue.is_empty():
            return False, first_result

        self.clear_cache()
        external_event = self.external_queue.pop_due(monotonic())
        if external_event is None:
            sleep(self.sm._loop_sleep_in_ms)
            return True, first_result

        self._macrostep_count += 1
        self._microstep_count = 0
        self._debug(
            "%s macrostep %d: event=%s",
            self._log_id,
            self._macrostep_count,
            external_event.event,
        )

        result = self._take_external_event(external_event)
        if first_result is self._sentinel:
            first_result = result
        return True, first_result

    def _take_external_event(self, external_event: TriggerData):
        """Run one external event.

        Returns the event's microstep result, or the sentinel when it enabled no transition.
        """
        # Finalize + autoforward for active invocations
        self._invoke_manager.handle_external_event(external_event)

        enabled_transitions = self.select_transitions(external_event)
        self._debug("%s Enabled transitions: %s", self._log_id, enabled_transitions)
        if not enabled_transitions:
            if not self.sm.allow_event_without_transition:
                raise TransitionNotAllowed(external_event.event, self.sm.configuration)
            return self._sentinel

        try:
            return self.microstep(list(enabled_transitions), external_event)
        except Exception:
            # We clear the queue as we don't have an expected behavior
            # and cannot keep processing
            self.clear()
            raise

    def select_eventless_transitions(self, trigger_data: TriggerData) -> OrderedSet[Transition]:
        """Select the eventless transitions that match the trigger data."""
        enabled_transitions = OrderedSet[Transition]()
        compiled = self._compiled
        states = (
            self._active_leaf_states()
            if self._may_have_empty_regions
            else (state for state in self.sm.configuration if state.is_atomic)
        )
        for state in states:
            raw_state = state._state if type(state) is InstanceState else state
            for transition in compiled.eventless_transitions(raw_state):
                if self._conditions_match(transition, trigger_data):
                    enabled_transitions.add(transition)
                    break
        if len(enabled_transitions) <= 1:
            return enabled_transitions
        return self._filter_conflicting_transitions(enabled_transitions)

    def select_transitions(self, trigger_data: TriggerData) -> OrderedSet[Transition]:
        """Select the transitions that match the trigger data."""
        enabled_transitions = OrderedSet[Transition]()
        event = trigger_data.event
        event_str = str(event) if event is not None else ""
        compiled = self._compiled
        event_cache = compiled._event_match_cache
        states = (
            self._active_leaf_states()
            if self._may_have_empty_regions
            else (state for state in self.sm.configuration if state.is_atomic)
        )
        for state in states:
            raw_state = state._state if type(state) is InstanceState else state
            candidates = event_cache.get((id(raw_state), event_str))
            if candidates is None:
                candidates = compiled.match_event(raw_state, event_str)
            for transition in candidates:
                if self._conditions_match(transition, trigger_data):
                    enabled_transitions.add(transition)
                    break
        if len(enabled_transitions) <= 1:
            return enabled_transitions
        return self._filter_conflicting_transitions(enabled_transitions)

    def microstep(self, transitions: list[Transition], trigger_data: TriggerData):
        """Process a single set of transitions in a 'lock step'.
        This includes exiting states, executing transition content, and entering states.
        """
        self._microstep_count += 1
        self._debug(
            "%s macro:%d micro:%d transitions: %s",
            self._log_id,
            self._macrostep_count,
            self._microstep_count,
            transitions,
        )
        previous_configuration = self.sm.configuration
        try:
            result = self._execute_transition_content(
                transitions, trigger_data, lambda t: t.before.key
            )

            states_to_exit = self._exit_states(transitions, trigger_data)
            result += self._enter_states(
                transitions, trigger_data, states_to_exit, previous_configuration
            )
        except InvalidDefinition:
            self.sm.configuration = previous_configuration
            raise
        except Exception as e:
            self.sm.configuration = previous_configuration
            self._handle_error(e, trigger_data)
            return None

        try:
            self._execute_transition_content(
                transitions,
                trigger_data,
                lambda t: t.after.key,
                set_target_as_state=True,
            )
        except InvalidDefinition:
            raise
        except Exception as e:
            self._handle_error(e, trigger_data)

        if len(result) == 0:
            result = None
        elif len(result) == 1:
            result = result[0]

        return result

    def _exit_states(
        self, enabled_transitions: list[Transition], trigger_data: TriggerData
    ) -> OrderedSet[State]:
        """Compute and process the states to exit for the given transitions."""
        ordered_states, result = self._prepare_exit_states(enabled_transitions)
        if ordered_states:
            on_error = self._on_error_handler()
            for info in ordered_states:
                self._invoke_manager.cancel_for_state(info.state)
                self._debug("%s Exiting state: %s", self._log_id, info.state)
                self._call_state_callbacks(
                    info.state.exit.key,
                    info.transition,
                    trigger_data,
                    on_error,
                    source=info.state,
                )
                self._remove_state_from_configuration(info.state)
        return result

    def enabled_events(self, *args, **kwargs):
        sm = self.sm
        enabled = {}
        for state in sm.configuration:
            for transition in state.transitions:
                for event in transition.events:
                    if event in enabled:
                        continue
                    extended_kwargs = kwargs.copy()
                    extended_kwargs.update(
                        {
                            "machine": sm,
                            "model": sm.model,
                            "event": sm._bind_event(event),
                            "source": transition.source,
                            "target": transition.target,
                            "state": state,
                            "transition": transition,
                        }
                    )
                    try:
                        if sm._callbacks.all(transition.cond.key, *args, **extended_kwargs):
                            enabled[event] = sm._bind_event(event)
                    except Exception:
                        enabled[event] = sm._bind_event(event)
        return list(enabled.values())
