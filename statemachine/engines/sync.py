from collections.abc import Iterable
from collections.abc import MutableSet
from time import monotonic
from time import sleep
from typing import Any
from typing import cast

from statemachine.event import BoundEvent
from statemachine.event import Event
from statemachine.orderedset import OrderedSet

from ..configuration import Configuration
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

_EMPTY_TRANSITIONS: OrderedSet[Transition] = OrderedSet()


class SyncEngine(BaseEngine):
    _is_sync: bool = True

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
                and not self._compiled.has_history
                and not self._may_have_empty_regions
                and not self._debug_enabled
                and not self.sm._callbacks._registry
            ):
                transitions = self._compiled.default_initial_transitions()
                t_plan = self._transition_plan(transitions[0])
                if t_plan is not None and not any(s.final for s in t_plan.entry_states):
                    entry_states = t_plan.entry_states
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
        ext_q = self.external_queue
        while self.running and ext_q._queue is not None and not ext_q.is_empty():
            if not self._processing.acquire(blocking=False):
                return
            try:
                self._run_locked_loop(self._sentinel)
            finally:
                self._processing.release()

    def dispatch_external(self, bound_event: Event) -> Any:
        if not self.running or _running_engine.get() is self:
            bound_event.put()
            return self.processing_loop()

        if not self._processing.acquire(blocking=False):
            bound_event.put()
            return self.processing_loop()

        try:
            result = self._dispatch_external_locked(bound_event)
        finally:
            self._processing.release()
        self._dekker_drain()
        return result if result is not self._sentinel else None

    def _dispatch_external_locked(self, bound_event: Event) -> Any:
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
                ext_q.put(bound_event.build_trigger(machine=self.sm))
            return self._run_locked_loop(self._sentinel)

        token = _running_engine.set(self)
        try:
            self._macrostep_count += 1
            self._microstep_count = 0
            result = self._direct_step(bound_event)
            if (
                inv._pending
                or (int_q._queue is not None and not int_q.is_empty())
                or (ext_q._queue is not None and not ext_q.is_empty())
                or self._root_parallel_final_pending is not None
                or not self.running
            ):
                self._run_locked_body(result)
        finally:
            _running_engine.reset(token)
        return result

    def _direct_step(self, bound_event: Event) -> Any:
        sm = self.sm
        config = sm._config
        raw_val = getattr(config._model, config._state_field, None)
        if self._may_have_empty_regions or (
            isinstance(raw_val, MutableSet) and type(raw_val) is not OrderedSet
        ):
            self.clear_cache()
            return self._take_external_event(bound_event.build_trigger(machine=sm))

        if raw_val is None:
            return self._no_transition_result(bound_event)

        registry = sm._callbacks._registry
        if type(raw_val) is OrderedSet:
            return self._direct_multi_state_step(bound_event, raw_val, registry)

        raw_state = sm.states_map[raw_val]
        selected: Transition | None = None
        lazy_td: TriggerData | None = None
        if raw_state.is_atomic:
            selected, lazy_td = self._select_for_atomic_state(
                raw_state, bound_event, registry, None
            )
        if selected is None:
            return self._no_transition_result(bound_event)
        return self._direct_single_transition(selected, bound_event, raw_val, 1, registry, lazy_td)

    def _no_transition_result(self, bound_event: Event) -> Any:
        if not self.sm.allow_event_without_transition:
            raise TransitionNotAllowed(bound_event, self.sm.configuration)
        return self._sentinel

    def _select_for_atomic_state(
        self,
        raw_state: State,
        bound_event: Event,
        registry: "dict[str, Any]",
        lazy_td: "TriggerData | None",
    ) -> "tuple[Transition | None, TriggerData | None]":
        compiled = self._compiled
        event_str = bound_event.id
        candidates = compiled._event_match_cache.get((id(raw_state), event_str))
        if candidates is None:
            candidates = compiled.match_event(raw_state, event_str)
        if not candidates:
            return None, lazy_td
        if not registry:
            return candidates[0], lazy_td
        return self._pick_matching_transition(
            candidates, event_str, bound_event, registry, lazy_td
        )

    def _direct_multi_state_step(
        self,
        bound_event: Event,
        raw_val: OrderedSet[Any],
        registry: "dict[str, Any]",
    ) -> Any:
        states_map = self.sm.states_map
        enabled: list[Transition] = []
        lazy_td: TriggerData | None = None
        for val in raw_val:
            raw_state = states_map[val]
            if not raw_state.is_atomic:
                continue
            picked, lazy_td = self._select_for_atomic_state(
                raw_state, bound_event, registry, lazy_td
            )
            if picked is not None:
                enabled.append(picked)

        if not enabled:
            return self._no_transition_result(bound_event)
        if len(enabled) > 1:
            enabled = list(self._filter_conflicting_transitions(OrderedSet(enabled)))
        if len(enabled) == 1:
            return self._direct_single_transition(
                enabled[0], bound_event, raw_val, len(raw_val), registry, lazy_td
            )
        return self._fallback_microstep(enabled, bound_event, lazy_td)

    def _pick_matching_transition(
        self,
        candidates: "tuple[Transition, ...]",
        event_str: str,
        bound_event: Event,
        registry: "dict[str, Any]",
        lazy_td: "TriggerData | None",
    ) -> "tuple[Transition | None, TriggerData | None]":
        for transition in candidates:
            val_exec = registry.get(transition.validators.key)
            cond_exec = registry.get(transition.cond.key)
            if val_exec is None and cond_exec is None:
                return transition, lazy_td
            if (val_exec is None or val_exec.can_call_noargs) and (
                cond_exec is None or cond_exec.can_call_noargs
            ):
                if val_exec is not None:
                    val_exec.call_noargs(event_str, None)
                if cond_exec is None or cond_exec.all_noargs(event_str, self._on_error_handler()):
                    return transition, lazy_td
            else:
                if lazy_td is None:
                    self.clear_cache()
                    lazy_td = bound_event.build_trigger(machine=self.sm)
                if self._conditions_match(transition, lazy_td):
                    return transition, lazy_td
        return None, lazy_td

    def _fallback_microstep(
        self,
        transitions: list[Transition],
        bound_event: Event,
        lazy_td: "TriggerData | None",
    ) -> Any:
        if lazy_td is None:
            self.clear_cache()
            lazy_td = bound_event.build_trigger(machine=self.sm)
        try:
            return self.microstep(transitions, lazy_td)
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
        registry: "dict[str, Any]",
        lazy_td: "TriggerData | None",
    ) -> Any:
        compiled = self._compiled
        t_plan = compiled._default_plan_cache.get(id(transition), _PLAN_MISSING)
        if t_plan is _PLAN_MISSING:
            t_plan = self._transition_plan(transition)
        if (
            t_plan is None
            or compiled.has_history
            or bound_event.id == _ERROR_EXECUTION
            or (
                t_plan.ordered_exit is None
                and not (t_plan.is_root_domain and type(raw_val) is OrderedSet)
            )
            or (
                t_plan.ordered_exit is not None
                and t_plan.is_root_domain
                and prev_len != len(t_plan.ordered_exit)
            )
            or any(s.final for s in t_plan.entry_states)
        ):
            return self._fallback_microstep([transition], bound_event, lazy_td)

        if not registry:
            self._microstep_count += 1
            if not t_plan.unchanged_config:
                self._apply_static_config(self.sm._config, t_plan, raw_val)
            return None

        execs = self._collect_noargs_executors(transition, t_plan, raw_val, registry)
        if execs is None:
            return self._fallback_microstep([transition], bound_event, lazy_td)
        return self._execute_static_noargs(t_plan, bound_event, raw_val, execs)

    def _collect_exit_noargs(
        self,
        t_plan: StaticTransitionPlan,
        raw_val: Any,
        registry: "dict[str, Any]",
    ) -> "list[Any] | None":
        exit_execs: list[Any] = []
        states: Iterable[State]
        if t_plan.ordered_exit is not None:
            states = (info.state for info in t_plan.ordered_exit)
        else:
            states_map = self.sm.states_map
            states = sorted(
                (states_map[v] for v in raw_val),
                key=lambda s: s.document_order,
                reverse=True,
            )
        for state in states:
            ex = registry.get(state.exit.key)
            if ex is not None:
                if not ex.can_call_noargs:
                    return None
                exit_execs.append(ex)
        return exit_execs

    def _collect_enter_noargs(
        self,
        t_plan: StaticTransitionPlan,
        registry: "dict[str, Any]",
    ) -> "list[Any] | None":
        enter_execs: list[Any] = []
        init_transitions = t_plan.initial_transitions
        for info in t_plan.ordered_entry:
            target = info.state
            if target.invoke.key in registry:
                return None
            ex = registry.get(target.enter.key)
            if ex is not None:
                if not ex.can_call_noargs:
                    return None
                enter_execs.append(ex)
            init_t = init_transitions.get(target) if init_transitions else None
            if init_t is not None:
                init_ex = registry.get(init_t.on.key)
                if init_ex is not None:
                    if not init_ex.can_call_noargs:
                        return None
                    enter_execs.append(init_ex)
        return enter_execs

    def _collect_noargs_executors(
        self,
        transition: Transition,
        t_plan: StaticTransitionPlan,
        raw_val: Any,
        registry: "dict[str, Any]",
    ) -> "tuple[Any, list[Any], Any, list[Any], Any] | None":
        before_exec = registry.get(transition.before.key)
        on_exec = registry.get(transition.on.key)
        after_exec = registry.get(transition.after.key)
        if (
            (before_exec is not None and not before_exec.can_call_noargs)
            or (on_exec is not None and not on_exec.can_call_noargs)
            or (after_exec is not None and not after_exec.can_call_noargs)
        ):
            return None

        exit_execs = self._collect_exit_noargs(t_plan, raw_val, registry)
        if exit_execs is None:
            return None

        enter_execs = self._collect_enter_noargs(t_plan, registry)
        if enter_execs is None:
            return None

        if not self.sm.atomic_configuration_update and (
            exit_execs or on_exec is not None or enter_execs
        ):
            return None

        return before_exec, exit_execs, on_exec, enter_execs, after_exec

    def _execute_static_noargs(
        self,
        t_plan: StaticTransitionPlan,
        bound_event: Event,
        raw_val: Any,
        execs: "tuple[Any, list[Any], Any, list[Any], Any]",
    ) -> Any:
        before_exec, exit_execs, on_exec, enter_execs, after_exec = execs
        sm = self.sm
        config = sm._config
        event_str = bound_event.id
        self._microstep_count += 1
        on_error = self._on_error_handler()
        result: list[Any] = []
        try:
            if before_exec is not None:
                result += before_exec.call_noargs(event_str, None)
            for ex in exit_execs:
                ex.call_noargs(event_str, on_error)
            if on_exec is not None:
                result += on_exec.call_noargs(event_str, on_error)
            if not t_plan.unchanged_config:
                self._apply_static_config(config, t_plan, raw_val)
            for ex in enter_execs:
                ex.call_noargs(event_str, on_error)
        except InvalidDefinition:
            config.restore_raw_value(raw_val)
            self.clear()
            raise
        except Exception as e:
            config.restore_raw_value(raw_val)
            if sm.catch_errors_as_events:
                self._send_error_execution(e, bound_event.build_trigger(machine=sm))
                return None
            self.clear()
            raise

        self._execute_static_after(after_exec, event_str, bound_event)
        if not result:
            return None
        return result[0] if len(result) == 1 else result

    def _execute_static_after(self, after_exec: Any, event_str: str, bound_event: Event) -> None:
        if after_exec is None:
            return
        try:
            after_exec.call_noargs(event_str, None)
        except InvalidDefinition:
            self.clear()
            raise
        except Exception as e:
            if self.sm.catch_errors_as_events:
                self._send_error_execution(e, bound_event.build_trigger(machine=self.sm))
            else:
                self.clear()
                raise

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
        if not ordered_states:
            return result
        on_error = self._on_error_handler()
        ev = trigger_data.event
        ev_str = str(ev) if ev is not None else None

        for info in ordered_states:
            self._invoke_manager.cancel_for_state(info.state)
            self._debug("%s Exiting state: %s", self._log_id, info.state)
            self._call_state_callbacks(
                info.state.exit.key,
                info.transition,
                trigger_data,
                ev_str,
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
