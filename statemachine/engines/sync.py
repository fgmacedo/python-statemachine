import weakref
from collections.abc import Callable
from itertools import chain
from threading import Lock
from threading import Timer
from threading import current_thread
from time import monotonic
from typing import TYPE_CHECKING
from typing import Any

from statemachine.event import BoundEvent
from statemachine.orderedset import OrderedSet

from ..event_data import TriggerData
from ..exceptions import InvalidDefinition
from ..exceptions import TransitionNotAllowed
from ..factory import validate_sync_delay_mode
from ..future import EventFuture
from ..state import State
from ..transition import Transition
from ..utils import reject_future
from ..utils import resolve_future
from .base import BaseEngine
from .base import _processing_step
from .base import _running_engine

if TYPE_CHECKING:
    from ..statemachine import StateChart


def _cancel_trigger(
    engine_ref: "Callable[[], SyncEngine | None]",
    trigger_ref: "Callable[[], TriggerData | None]",
) -> None:
    engine = engine_ref()
    trigger = trigger_ref()
    if engine is not None and trigger is not None:
        engine._on_future_cancelled(trigger)


def _is_reentrant_engine(engine_ref: "Callable[[], SyncEngine | None]") -> bool:
    engine = engine_ref()
    return engine is not None and _running_engine.get() is engine


def _fire_scheduled_timer(engine_ref: "Callable[[], SyncEngine | None]") -> None:
    engine = engine_ref()
    if engine is not None:
        engine._on_timer_fired(current_thread())


class SyncEngine(BaseEngine):
    def __init__(self, sm: "StateChart"):
        super().__init__(sm)
        self._delay_mode: str = validate_sync_delay_mode(sm.sync_delay_mode)
        self._timer_lock = Lock()
        self._timer: "Timer | None" = None
        self._timer_due: "float | None" = None

    def put(self, trigger_data: TriggerData, internal: bool = False):
        if (
            self._delay_mode != "block"
            and not internal
            and trigger_data.future is None
            and trigger_data.event is not None
            and trigger_data.event.delay > 0
        ):
            engine_ref = weakref.ref(self)
            trigger_ref = weakref.ref(trigger_data)
            trigger_data.future = EventFuture(
                on_cancel=lambda: _cancel_trigger(engine_ref, trigger_ref),
                is_reentrant=lambda: _is_reentrant_engine(engine_ref),
                can_wait=self._delay_mode == "thread",
            )
        super().put(trigger_data, internal=internal)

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

    def process_due_events(self):
        """Process every queued external event whose delay has already elapsed without blocking."""
        return self.processing_loop(wait_for_delays=False)

    def processing_loop(
        self,
        caller_future: "EventFuture[Any] | None" = None,
        *,
        wait_for_delays: bool = True,
    ):
        """Process event triggers.

        The event is put on a queue, and only the first event will have the result collected.

        .. note::
            While processing the queue items, if others events are generated, they
            will be processed sequentially (and not nested).

        """
        should_block = wait_for_delays and self._delay_mode == "block"
        first_result = self._sentinel
        while True:
            # We make sure that only the first event enters the processing critical section,
            # next events will only be put on the queue and processed by the same loop.
            if not self._processing.acquire(blocking=False):
                break

            try:
                loop_result = self._run_processing_loop(should_block=should_block)
                if first_result is self._sentinel:
                    first_result = loop_result
            finally:
                self._processing.release()

            if not self.running:
                self._drop_external_events()
                self._sync_timer()
                break

            next_due = self.external_queue.next_execution_time()
            if next_due is None:
                self._sync_timer()
                break

            if next_due <= monotonic():
                continue

            self._sync_timer()
            break

        if caller_future is not None:
            return caller_future
        return first_result if first_result is not self._sentinel else None

    def _run_processing_loop(self, *, should_block: bool):
        self._debug("%s Processing loop started: %s", self._log_id, self.sm.current_state_value)
        first_result = self._sentinel
        active: list[Any] = [None, None]
        with _processing_step(self):
            try:
                took_events = True
                while took_events and self.running:
                    self.clear_cache()
                    took_events = self._run_macrostep()
                    # Spawn invoke handlers for states entered during this macrostep.
                    self._invoke_manager.spawn_pending_sync()
                    self._check_root_final_state()
                    if not self.running:
                        self._drop_external_events()
                        if active[0] is not None:
                            resolve_future(active[0], active[1])
                            active[0] = None
                            active[1] = None
                        break

                    if active[0] is not None:
                        resolve_future(active[0], active[1])
                        active[0] = None
                        active[1] = None

                    took_external_events, first_result = self._take_due_external_event(
                        first_result, active, should_block=should_block
                    )
                    took_events = took_events or took_external_events

                if not self.running:
                    self._drop_external_events()
                if active[0] is not None:
                    resolve_future(active[0], active[1])
                    active[0] = None
                    active[1] = None
            except Exception as exc:
                pending = self.external_queue.drain()
                self.internal_queue.clear()
                self._cancel_timer()
                has_unfutured_pending = any(trigger.future is None for trigger in pending)
                for trigger in pending:
                    reject_future(trigger.future, exc)
                step_future = active[0]
                active[0] = None
                active[1] = None
                rejected_step = reject_future(step_future, exc)
                step_future = None
                if not rejected_step or has_unfutured_pending:
                    raise
            finally:
                self.clear_cache()

        self._debug("%s Processing loop ended", self._log_id)
        return first_result

    def _run_macrostep(self) -> bool:
        """Take eventless transitions and internal events until neither enables a transition.

        Returns whether any transition was taken. The internal queue is empty on return.
        """
        took_events = False
        while True:
            self._microstep_count = 0
            self._debug(
                "%s Macrostep %d: eventless/internal queue",
                self._log_id,
                self._macrostep_count,
            )

            self.clear_cache()
            internal_event = TriggerData(self.sm, event=None)  # this one is a "null object"
            enabled_transitions = self.select_eventless_transitions(internal_event)
            if not enabled_transitions:
                if self.internal_queue.is_empty():
                    return took_events
                internal_event = self.internal_queue.pop()
                enabled_transitions = self.select_transitions(internal_event)
            if enabled_transitions:
                self._debug("%s Enabled transitions: %s", self._log_id, enabled_transitions)
                took_events = True
                self.microstep(list(enabled_transitions), internal_event)

    def _take_due_external_event(self, first_result, active: list[Any], *, should_block: bool):
        """Take the external event at the head of the queue, if it is due.

        One at a time, so the macrostep that follows runs the internal events and eventless
        transitions it enabled before the next external event is taken.

        Returns whether the loop should continue, and ``first_result`` updated with the result
        of the first non-futured event that enabled a transition.
        """
        while True:
            self._debug("%s Macrostep %d: external queue", self._log_id, self._macrostep_count)
            if self.external_queue.is_empty():
                return False, first_result

            now = monotonic()
            external_event, next_due = self.external_queue.pop_due_or_next(now)
            if external_event is None:
                if next_due is None:
                    return False, first_result
                if should_block:
                    remaining = max(0.0, next_due - now)
                    self.external_queue.wait_until(next_due, remaining, lambda: not self.running)
                    return True, first_result
                return False, first_result

            if isinstance(external_event.future, EventFuture):
                if not external_event.future._set_running():
                    continue

            self.clear_cache()
            self._macrostep_count += 1
            self._microstep_count = 0
            self._debug(
                "%s macrostep %d: event=%s",
                self._log_id,
                self._macrostep_count,
                external_event.event,
            )

            active[0] = external_event.future
            active[1] = None
            external_event.future = None
            result = self._take_external_event(external_event)
            if result is not self._sentinel:
                active[1] = result
            if active[0] is None and first_result is self._sentinel:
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

        return self.microstep(list(enabled_transitions), external_event)

    def _on_timer_fired(self, timer: object) -> None:
        if not self.running:
            return
        with self._timer_lock:
            if self._timer is timer:
                self._timer = None
                self._timer_due = None
        self.processing_loop()

    def _sync_timer(self) -> None:
        """Atomically align the active timer with the earliest pending external trigger."""
        if self._delay_mode != "thread":
            return
        with self._timer_lock:
            next_due = self.external_queue.next_execution_time() if self.running else None
            if next_due is None:
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
                    self._timer_due = None
                return
            if self._timer is not None and self._timer_due == next_due:
                return
            if self._timer is not None:
                self._timer.cancel()
            delay_s = max(0.0, next_due - monotonic())
            timer = Timer(delay_s, _fire_scheduled_timer, args=(weakref.ref(self),))
            timer.daemon = True
            self._timer = timer
            self._timer_due = next_due
            timer.start()

    def _cancel_timer(self) -> None:
        if self._delay_mode != "thread":
            return
        with self._timer_lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
                self._timer_due = None

    def _on_future_cancelled(self, trigger_data: TriggerData) -> None:
        if self.external_queue.cancel_trigger(trigger_data):
            self._sync_timer()

    def cancel_event(self, send_id: str):
        if self.external_queue.cancel(send_id):
            self._sync_timer()

    def stop(self):
        super().stop()
        self._cancel_timer()
        self._drop_external_events()

    def __del__(self):
        try:
            self._cancel_timer()
            self._drop_external_events()
        except Exception:  # pragma: no cover - defensive during interpreter shutdown
            pass
        super().__del__()

    def select_eventless_transitions(self, trigger_data: TriggerData):
        """
        Select the eventless transitions that match the trigger data.
        """
        return self._select_transitions(trigger_data, lambda t, _e: t.is_eventless)

    def select_transitions(self, trigger_data: TriggerData) -> OrderedSet[Transition]:
        """
        Select the transitions that match the trigger data.
        """
        return self._select_transitions(trigger_data, lambda t, e: t.match(e))

    def _first_transition_that_matches(
        self,
        state: State,
        trigger_data: TriggerData,
        predicate: Callable,
    ) -> "Transition | None":
        for s in chain([state], state.ancestors()):
            transition: Transition
            for transition in s.transitions:
                if (
                    not transition.initial
                    and predicate(transition, trigger_data.event)
                    and self._conditions_match(transition, trigger_data)
                ):
                    return transition
        return None

    def _select_transitions(
        self, trigger_data: TriggerData, predicate: Callable
    ) -> OrderedSet[Transition]:
        """Select the transitions that match the trigger data."""
        enabled_transitions = OrderedSet[Transition]()

        states = (
            self._active_leaf_states()
            if self._may_have_empty_regions
            else (state for state in self.sm.configuration if state.is_atomic)
        )
        for state in states:
            transition = self._first_transition_that_matches(state, trigger_data, predicate)
            if transition is not None:
                enabled_transitions.add(transition)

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
        on_error = self._on_error_handler()

        for info in ordered_states:
            # Cancel invocations for this state before executing exit handlers.
            self._invoke_manager.cancel_for_state(info.state)

            args, kwargs = self._get_args_kwargs(info.transition, trigger_data, source=info.state)

            # Execute `onexit` handlers — same per-block error isolation as onentry.
            self._debug("%s Exiting state: %s", self._log_id, info.state)
            self.sm._callbacks.call(info.state.exit.key, *args, on_error=on_error, **kwargs)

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
