import asyncio
from collections.abc import Callable
from time import monotonic
from typing import TYPE_CHECKING

from ..event_data import EventData
from ..event_data import TriggerData
from ..exceptions import InvalidDefinition
from ..exceptions import StateMachineError
from ..exceptions import TransitionNotAllowed
from ..i18n import _
from ..orderedset import OrderedSet
from ..state import InstanceState
from ..state import State
from ..utils import reject_future
from ..utils import resolve_future
from .base import _ERROR_EXECUTION
from .base import BaseEngine
from .base import _running_engine

if TYPE_CHECKING:
    from ..statemachine import StateChart
    from ..transition import Transition

_EMPTY_TRANSITIONS: "OrderedSet[Transition]" = OrderedSet()


class _MacrostepCaller:
    """The caller of the external event whose macrostep is running, answered once the
    macrostep ends, so that an exception raised by its internal events or eventless
    transitions still reaches it."""

    def __init__(self):
        self.future: "asyncio.Future[object] | None" = None
        self.result: object = None

    def answer(self):
        resolve_future(self.future, self.result)
        self.future = None
        self.result = None

    def reject(self, exc: Exception) -> bool:
        """Reject the caller with ``exc``; returns whether a caller was still waiting."""
        return reject_future(self.future, exc)

    def interrupt(self):
        self.reject(
            StateMachineError(
                _(
                    "The task running the processing loop was cancelled while it processed "
                    "this event."
                )
            )
        )


class AsyncEngine(BaseEngine):
    """Async engine with full StateChart support.

    Mirrors :class:`SyncEngine` algorithm but uses ``async``/``await`` for callback dispatch.
    All pure-computation helpers are inherited from :class:`BaseEngine`.
    """

    def __init__(self, sm: "StateChart"):
        super().__init__(sm)
        self._lock_waiters: "set[asyncio.Future[object]]" = set()

    def put(self, trigger_data: TriggerData, internal: bool = False):
        """Override to attach an asyncio.Future to a trigger put from outside the loop.

        Such a trigger always lands on the external queue, and its caller awaits the future
        for its result. Futures are only created when:
        - No future is already attached
        - There is a running asyncio loop
        - The call is NOT from within the processing loop (reentrant calls
          from callbacks must not get futures, as that would deadlock)
        """
        if trigger_data.future is None and _running_engine.get() is None:
            try:
                loop = asyncio.get_running_loop()
                trigger_data.future = loop.create_future()
            except RuntimeError:
                pass  # No running loop — sync caller
        super().put(trigger_data, internal=internal)

    def _reject_pending_futures(self, exc: Exception):
        """Reject all unresolved futures in the external queue."""
        self.external_queue.reject_futures(exc)

    # --- Callback dispatch overrides (async versions of BaseEngine methods) ---

    async def _get_args_kwargs(
        self,
        transition: "Transition",
        trigger_data: TriggerData,
        target: "State | None" = None,
        source: "State | None" = None,
    ):
        cache_key = (id(transition), id(trigger_data), id(target), id(source))

        if cache_key in self._cache:
            return self._cache[cache_key]

        event_data = EventData(trigger_data=trigger_data, transition=transition)
        # See the sync engine for the rationale: bind `state`/`target` to the
        # entered state and `state`/`source` to the exited state, keeping the
        # generic enter/exit callbacks symmetric across compound boundaries.
        if target:
            event_data.state = target
            event_data.target = target
        if source:
            event_data.state = source
            event_data.source = source

        args, kwargs = event_data.args, event_data.extended_kwargs

        result = await self.sm._callbacks.async_call(self._prepare_key, *args, **kwargs)
        for new_kwargs in result:
            kwargs.update(new_kwargs)

        self._cache[cache_key] = (args, kwargs)
        return args, kwargs

    async def _conditions_match(self, transition: "Transition", trigger_data: TriggerData):
        registry = self.sm._callbacks._registry
        val_exec = registry.get(transition.validators.key)
        cond_exec = registry.get(transition.cond.key)
        if not self._has_prepare:
            if val_exec is None and cond_exec is None:
                return True
            if (val_exec is None or val_exec.can_async_call_noargs) and (
                cond_exec is None or cond_exec.can_async_call_noargs
            ):
                event = trigger_data.event
                ev_str = str(event) if event is not None else None
                if val_exec is not None:
                    await val_exec.async_call_noargs(ev_str, None)
                if cond_exec is not None:
                    return await cond_exec.async_all_noargs(ev_str, self._on_error_handler())
                return True
            ctx = self._ensure_ctx()
            ctx.set_from_trigger(trigger_data)
            ctx.set_transition(transition)
            if val_exec is not None:
                await val_exec.async_call_ctx(ctx, None)
            if cond_exec is not None:
                return await cond_exec.async_all_ctx(ctx, self._on_error_handler())
            return True

        args, kwargs = await self._get_args_kwargs(transition, trigger_data)
        on_error = self._on_error_handler()

        if val_exec is not None:
            await val_exec.async_call(*args, on_error=None, **kwargs)
        if cond_exec is not None:
            return await cond_exec.async_all(*args, on_error=on_error, **kwargs)
        return True

    async def select_eventless_transitions(
        self, trigger_data: TriggerData
    ) -> "OrderedSet[Transition]":
        enabled_transitions: "OrderedSet[Transition]" = OrderedSet()
        compiled = self._compiled
        states = (
            self._active_leaf_states()
            if self._may_have_empty_regions
            else (state for state in self.sm.configuration if state.is_atomic)
        )
        for state in states:
            raw_state = state._state if type(state) is InstanceState else state
            for transition in compiled.eventless_transitions(raw_state):
                if await self._conditions_match(transition, trigger_data):
                    enabled_transitions.add(transition)
                    break
        if len(enabled_transitions) <= 1:
            return enabled_transitions
        return self._filter_conflicting_transitions(enabled_transitions)

    async def select_transitions(self, trigger_data: TriggerData) -> "OrderedSet[Transition]":
        enabled_transitions: "OrderedSet[Transition]" = OrderedSet()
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
                if await self._conditions_match(transition, trigger_data):
                    enabled_transitions.add(transition)
                    break
        if len(enabled_transitions) <= 1:
            return enabled_transitions
        return self._filter_conflicting_transitions(enabled_transitions)

    async def _execute_transition_content(
        self,
        enabled_transitions: "list[Transition]",
        trigger_data: TriggerData,
        get_key: "Callable[[Transition], str]",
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
                if executor.can_async_call_noargs:
                    result += await executor.async_call_noargs(ev_str, on_error)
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
                    result += await executor.async_call_ctx(ctx, on_error)
                finally:
                    ctx.has_configs = False
                continue
            target = transition.target if set_target_as_state else None
            args, kwargs = await self._get_args_kwargs(
                transition,
                trigger_data,
                target=target,
            )
            if kwargs_extra:
                kwargs.update(kwargs_extra)

            if executor is not None:
                result += await executor.async_call(*args, on_error=on_error, **kwargs)

        return result

    async def _execute_default_history_content(  # type: ignore[override]
        self, parent, default_history_content, trigger_data, **kwargs
    ):
        infos = default_history_content.get(parent)
        if infos:
            await self._execute_transition_content(
                [info.transition for info in infos], trigger_data, lambda t: t.on.key, **kwargs
            )

    async def _async_call_state_callbacks(
        self,
        key: str,
        transition: "Transition",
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
            if executor.can_async_call_noargs:
                return await executor.async_call_noargs(ev_str, on_error)
            ctx = self._ensure_ctx()
            ctx.set_from_trigger(trigger_data)
            ctx.set_transition(transition, target=target, source=source)
            return await executor.async_call_ctx(ctx, on_error)
        args, kwargs = await self._get_args_kwargs(
            transition, trigger_data, target=target, source=source
        )
        if executor is None:
            return []
        return await executor.async_call(*args, on_error=on_error, **kwargs)

    async def _exit_states(
        self, enabled_transitions: "list[Transition]", trigger_data: TriggerData
    ) -> "OrderedSet[State]":
        ordered_states, result = self._prepare_exit_states(enabled_transitions)
        if not ordered_states:
            return result
        on_error = self._on_error_handler()
        ev = trigger_data.event
        ev_str = str(ev) if ev is not None else None

        for info in ordered_states:
            self._invoke_manager.cancel_for_state(info.state)
            self._debug("%s Exiting state: %s", self._log_id, info.state)
            await self._async_call_state_callbacks(
                info.state.exit.key,
                info.transition,
                trigger_data,
                ev_str,
                on_error,
                source=info.state,
            )
            self._remove_state_from_configuration(info.state)

        return result

    async def _enter_states(
        self,
        enabled_transitions: "list[Transition]",
        trigger_data: TriggerData,
        states_to_exit: "OrderedSet[State]",
        previous_configuration: "OrderedSet[State]",
    ):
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

        result = await self._execute_transition_content(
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
            await self._execute_default_history_content(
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

            on_entry_result = await self._async_call_state_callbacks(
                target.enter.key, info.transition, trigger_data, ev_str, on_error, target=target
            )

            initial_transition = initial_transitions.get(target)
            if initial_transition is not None and initial_transition.on.key in registry:
                await self._async_call_state_callbacks(
                    initial_transition.on.key,
                    initial_transition,
                    trigger_data,
                    ev_str,
                    on_error_initial,
                )

            if default_history_content:
                await self._execute_default_history_content(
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

    async def microstep(self, transitions: "list[Transition]", trigger_data: TriggerData):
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
            result = await self._execute_transition_content(
                transitions, trigger_data, lambda t: t.before.key
            )

            states_to_exit = await self._exit_states(transitions, trigger_data)
            result += await self._enter_states(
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
            await self._execute_transition_content(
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

    # --- Engine loop ---

    async def activate_initial_state(self, **kwargs):
        """Activate the initial state.

        In async code, the user must call this method explicitly (or it will be lazily
        activated on the first event). There's no built-in way to call async code from
        ``StateMachine.__init__``.

        Any ``**kwargs`` are forwarded to initial state entry callbacks via dependency
        injection, just like event kwargs on ``send()``.
        """
        return await self.processing_loop()

    async def processing_loop(self, caller_future: "asyncio.Future[object] | None" = None):
        """Process event triggers, a macrostep at a time.

        Each macrostep takes eventless transitions and internal events until neither enables a
        transition, spawns the invocations of the states it entered, and then takes the
        external events that are due.

        When ``caller_future`` is provided, the caller can ``await`` it to
        receive its own event's result — even if another coroutine holds the
        processing lock. If that coroutine is cancelled, the caller takes the loop over.
        """
        while not self._processing.acquire(blocking=False):
            if caller_future is None:
                return None
            await self._wait_for_result_or_release(caller_future)
            if caller_future.done():
                return caller_future.result()

        try:
            return await self._run_processing_loop(caller_future)
        finally:
            self._processing.release()
            self._wake_lock_waiters()

    async def _wait_for_result_or_release(self, caller_future: "asyncio.Future[object]"):
        """Wait until the caller's event is answered or the processing lock is released.

        A caller cancelled here cancels its future, so its event, still processed, answers
        nobody.
        """
        released = caller_future.get_loop().create_future()
        self._lock_waiters.add(released)
        if not self._processing.locked():
            # Another thread released it before it could see this waiter.
            resolve_future(released, None)
        try:
            await asyncio.wait((caller_future, released), return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            caller_future.cancel()
            raise
        finally:
            self._lock_waiters.discard(released)

    def _wake_lock_waiters(self):
        for released in list(self._lock_waiters):
            resolve_future(released, None)

    async def _drain_processing_loop(self, macrostep: "_MacrostepCaller"):
        first_result = self._sentinel
        token = _running_engine.set(self)
        try:
            took_events = True
            while took_events and self.running:
                self.clear_cache()
                if self._compiled.has_eventless or (
                    self.internal_queue._queue is not None and not self.internal_queue.is_empty()
                ):
                    took_events = await self._run_macrostep()
                else:
                    took_events = False

                if self._invoke_manager._pending or self._invoke_manager._active:
                    await self._invoke_manager.spawn_pending_async()
                macrostep.answer()
                self._check_root_final_state()
                if not self.running:
                    break

                took_external_events, first_result = await self._take_due_external_event(
                    first_result, macrostep
                )
                took_events = took_events or took_external_events

            macrostep.answer()
            if not self.running:
                self._drop_external_events()
        finally:
            _running_engine.reset(token)
        return first_result

    async def _run_processing_loop(self, caller_future: "asyncio.Future[object] | None"):
        self._debug("%s Processing loop started: %s", self._log_id, self.sm.current_state_value)
        first_result = self._sentinel
        macrostep = _MacrostepCaller()
        try:
            first_result = await self._drain_processing_loop(macrostep)
        except Exception as exc:
            answered = caller_future is None or caller_future.done()
            self._reject_pending_futures(exc)
            self.clear()
            if not macrostep.reject(exc) and (
                answered or (caller_future is not None and not caller_future.done())
            ):
                raise
        except BaseException:
            self.internal_queue.clear()
            macrostep.interrupt()
            if caller_future is not None:
                caller_future.cancel()
            raise

        self._debug("%s Processing loop ended", self._log_id)
        result = first_result if first_result is not self._sentinel else None
        if caller_future is not None:
            if caller_future.done():
                return caller_future.result()
            await asyncio.sleep(0)
            resolve_future(caller_future, result)
            return caller_future.result()
        return result

    async def _run_macrostep(self) -> bool:
        """Take eventless transitions and internal events until neither enables a transition.

        Returns whether any transition was taken. The internal queue is empty on return.
        """
        has_eventless = self._compiled.has_eventless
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
                enabled_transitions = await self.select_eventless_transitions(internal_event)
            else:
                enabled_transitions = _EMPTY_TRANSITIONS
            if not enabled_transitions:
                if self.internal_queue.is_empty():
                    return took_events
                internal_event = self.internal_queue.pop()
                enabled_transitions = await self.select_transitions(internal_event)
            if enabled_transitions:
                self._debug("%s Enabled transitions: %s", self._log_id, enabled_transitions)
                took_events = True
                await self.microstep(list(enabled_transitions), internal_event)

    async def _take_due_external_event(self, first_result, macrostep: "_MacrostepCaller"):
        """Take the external event at the head of the queue, if it is due.

        One at a time, so the macrostep that follows runs the internal events and eventless
        transitions it enabled before the next external event is taken. The event's caller is
        left in ``macrostep``, to be answered once that macrostep ends.

        Returns whether the queue held an event, and ``first_result`` updated with the result
        of the first event that enabled a transition.
        """
        self._debug("%s Macrostep %d: external queue", self._log_id, self._macrostep_count)
        if self._lock_waiters and not self.external_queue.is_empty():
            await asyncio.sleep(0)
        if self.external_queue.is_empty():
            return False, first_result

        self.clear_cache()
        external_event = self.external_queue.pop_due(monotonic())
        if external_event is None:
            await asyncio.sleep(self.sm._loop_sleep_in_ms)
            return True, first_result

        self._macrostep_count += 1
        self._microstep_count = 0
        self._debug(
            "%s macrostep %d: event=%s",
            self._log_id,
            self._macrostep_count,
            external_event.event,
        )

        # Handle lazy initial state activation.
        if external_event.event == "__initial__":
            transitions = self._initial_transitions(external_event)
            await self._enter_states(transitions, external_event, OrderedSet(), OrderedSet())
            return True, first_result

        macrostep.future = external_event.future
        result = await self._take_external_event(external_event)
        if result is not self._sentinel:
            macrostep.result = result
        if first_result is self._sentinel:
            first_result = result
        return True, first_result

    async def _take_external_event(self, external_event: TriggerData):
        """Run one external event.

        Returns the event's microstep result, or the sentinel when it enabled no transition.
        """
        # Finalize + autoforward for active invocations
        self._invoke_manager.handle_external_event(external_event)

        enabled_transitions = await self.select_transitions(external_event)
        self._debug("%s Enabled transitions: %s", self._log_id, enabled_transitions)
        if enabled_transitions:
            return await self.microstep(list(enabled_transitions), external_event)
        if not self.sm.allow_event_without_transition:
            raise TransitionNotAllowed(external_event.event, self.sm.configuration)
        return self._sentinel

    async def enabled_events(self, *args, **kwargs):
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
                        if await sm._callbacks.async_all(
                            transition.cond.key, *args, **extended_kwargs
                        ):
                            enabled[event] = sm._bind_event(event)
                    except Exception:
                        enabled[event] = sm._bind_event(event)
        return list(enabled.values())
