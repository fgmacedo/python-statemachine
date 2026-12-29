"""Tests for sync_delay_mode ('block', 'thread', 'defer'), EventFuture, and process_due_events.

Covers non-blocking delayed events on SyncEngine (issue #706), EventFuture lifecycle and
deadlock/exception safeguards, Condition-based wakeup in block mode, and invoked child
lifetimes under non-blocking delay modes.
"""

import gc
import json
import logging
import threading
import time
import weakref
from concurrent.futures import CancelledError

import pytest
from statemachine.engines import sync as sync_mod
from statemachine.event import BoundEvent
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import StateMachineError
from statemachine.exceptions import TransitionNotAllowed
from statemachine.factory import validate_sync_delay_mode
from statemachine.future import EventFuture
from statemachine.invoke import InvokeContext
from statemachine.invoke import StateChartInvoker
from statemachine.io import load

from statemachine import Event
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine
from statemachine import UMLStateMachine


@pytest.fixture()
def thread_errors(monkeypatch) -> "list[BaseException]":
    errors: "list[BaseException]" = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args.exc_value))
    return errors


class TestSyncDelayModeValidation:
    def test_defaults_to_block_across_base_classes(self):
        assert StateChart.sync_delay_mode == "block"
        assert StateMachine.sync_delay_mode == "block"
        assert UMLStateMachine.sync_delay_mode == "block"

    @pytest.mark.parametrize("mode", ["block", "thread", "defer"])
    def test_valid_modes_accepted(self, mode):
        class SM(StateChart):
            sync_delay_mode = mode
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        sm = SM()
        assert sm._engine._delay_mode == mode

    @pytest.mark.parametrize("bad_mode", ["async", "", None, True, False, 123])
    def test_invalid_mode_at_class_definition_raises(self, bad_mode):
        with pytest.raises(InvalidDefinition, match="Invalid sync_delay_mode"):

            class SM(StateChart):
                sync_delay_mode = bad_mode
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b)

    def test_invalid_mode_validated_by_helper(self):
        assert validate_sync_delay_mode("block") == "block"
        with pytest.raises(InvalidDefinition, match="Invalid sync_delay_mode"):
            validate_sync_delay_mode("polling")

    def test_invalid_mode_inherited_from_mixin_raises_at_class_definition(self):
        class BadMixin:
            sync_delay_mode = "bogus"

        with pytest.raises(InvalidDefinition, match="Invalid sync_delay_mode"):

            class SM(BadMixin, StateChart):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b)

    def test_protected_api_names_not_clobbered_and_stop_still_free(self):
        from statemachine.exceptions import NameClashWarning

        with pytest.warns(NameClashWarning, match="sync_delay_mode"):

            class Clashing(StateChart):
                sync_delay_mode = State(initial=True)
                done = State(final=True)
                process_due_events = sync_delay_mode.to(done)

        sm = Clashing()
        assert sm.sync_delay_mode == "block"
        assert callable(sm.process_due_events)

        class WithStopEvent(StateChart):
            running = State(initial=True)
            stopped = State(final=True)
            stop = running.to(stopped)

        sm2 = WithStopEvent()
        sm2.stop()
        assert sm2.stopped.is_active


class TestEventFutureProtocol:
    def test_result_and_repr_lifecycle(self):
        fut: EventFuture[str] = EventFuture()
        assert not fut.done()
        assert not fut.cancelled()
        assert not fut.running()
        assert repr(fut) == "<EventFuture state=PENDING>"

        assert fut._set_running() is True
        assert fut.running()
        assert not fut.done()
        assert repr(fut) == "<EventFuture state=RUNNING>"
        assert fut.cancel() is False
        assert fut._set_running() is False

        fut._set_result("lit")
        assert fut.done()
        assert not fut.running()
        assert not fut.cancelled()
        assert fut.result() == "lit"
        assert fut.exception() is None
        assert repr(fut) == "<EventFuture state=FINISHED returned 'lit'>"

        # Idempotent after settlement
        fut._set_result("ignored")
        assert fut._set_exception(RuntimeError("ignored")) is False
        assert fut.result() == "lit"

    def test_exception_and_repr(self, thread_errors):
        fut: EventFuture[str] = EventFuture()
        err = ValueError("boom")
        assert fut._set_exception(err) is True
        assert fut.done()
        assert repr(fut) == "<EventFuture state=FINISHED raised ValueError>"

        assert fut.exception() is err
        with pytest.raises(ValueError, match="boom"):
            fut.result()

        del fut
        gc.collect()
        assert thread_errors == []

    def test_unretrieved_exception_forwards_to_excepthook(self, thread_errors):
        fut: EventFuture[str] = EventFuture()
        fut._set_exception(RuntimeError("unseen"))
        del fut
        gc.collect()
        assert len(thread_errors) == 1
        assert isinstance(thread_errors[0], RuntimeError)
        assert str(thread_errors[0]) == "unseen"

    def test_cancel_lifecycle_and_idempotency(self):
        called = []
        fut: EventFuture[str] = EventFuture(on_cancel=lambda: called.append("cancelled"))
        assert fut.cancel() is True
        assert fut.cancel() is True
        assert called == ["cancelled"]
        assert fut.done()
        assert fut.cancelled()
        assert repr(fut) == "<EventFuture state=CANCELLED>"
        assert fut._set_running() is False

        with pytest.raises(CancelledError):
            fut.result()
        with pytest.raises(CancelledError):
            fut.exception()

        # Cancel without on_cancel callback
        bare: EventFuture[str] = EventFuture()
        assert bare.cancel() is True
        assert bare.cancelled()

    def test_done_callbacks_before_and_after_settlement_and_callback_error(self, caplog):
        seen: list[str] = []
        fut: EventFuture[str] = EventFuture()

        def bad_cb(_f):
            raise RuntimeError("callback boom")

        fut.add_done_callback(bad_cb)
        fut.add_done_callback(lambda f: seen.append(f"before:{f.result()}"))

        with caplog.at_level(logging.ERROR):
            fut._set_result("ok")

        fut.add_done_callback(lambda f: seen.append(f"after:{f.result()}"))
        assert seen == ["before:ok", "after:ok"]
        assert "Exception calling EventFuture done callback" in caplog.text

    def test_wait_timeout_and_deadlock_guards(self):
        fut: EventFuture[str] = EventFuture(can_wait=True)
        with pytest.raises(TimeoutError):
            fut.result(timeout=0.01)
        with pytest.raises(TimeoutError):
            fut.exception(timeout=0.01)

        deferred: EventFuture[str] = EventFuture(can_wait=False)
        with pytest.raises(StateMachineError, match="sync_delay_mode='defer'"):
            deferred.result()
        with pytest.raises(StateMachineError, match="sync_delay_mode='defer'"):
            deferred.exception()

        reentrant: EventFuture[str] = EventFuture(can_wait=True, is_reentrant=lambda: True)
        with pytest.raises(StateMachineError, match="inside a callback"):
            reentrant.result()

        # Once settled, both return without waiting
        deferred._set_result("ready")
        assert deferred.result() == "ready"
        reentrant._set_result("also-ready")
        assert reentrant.result() == "also-ready"


class TestBlockModeConditionWakeup:
    @pytest.mark.timeout(5)
    def test_cancel_from_another_thread_wakes_blocked_send_promptly(self):
        class SM(StateChart):
            idle = State(initial=True)
            done = State(final=True)
            expire = idle.to(done)

        sm = SM()

        def cancel_soon():
            time.sleep(0.03)
            sm.cancel_event("long_wait")

        t = threading.Thread(target=cancel_soon)
        t0 = time.monotonic()
        t.start()
        result = sm.send("expire", delay=10_000, send_id="long_wait")
        elapsed = time.monotonic() - t0
        t.join(timeout=2)

        assert result is None
        assert sm.idle.is_active
        assert elapsed < 1.0

    @pytest.mark.timeout(5)
    def test_stop_from_another_thread_wakes_blocked_send_promptly(self):
        class SM(StateChart):
            idle = State(initial=True)
            done = State(final=True)
            expire = idle.to(done)

        sm = SM()

        def stop_soon():
            time.sleep(0.03)
            sm._engine.stop()

        t = threading.Thread(target=stop_soon)
        t0 = time.monotonic()
        t.start()
        sm.send("expire", delay=10_000)
        elapsed = time.monotonic() - t0
        t.join(timeout=2)

        assert sm.is_terminated
        assert elapsed < 1.0

    def test_process_due_events_in_block_mode_does_not_block_on_future_events(self, clock):
        class SM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b, on=lambda: "went")

        sm = SM()
        BoundEvent(id="go", name="Go", delay=5000, _sm=sm).put()
        assert sm.process_due_events() is None
        assert sm.a.is_active

        clock.now += 5.0
        assert sm.process_due_events() == "went"
        assert sm.b.is_active

    def test_wait_until_returns_immediately_when_stopped_or_head_changed(self, clock):
        class SM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        sm = SM()
        queue = sm._engine.external_queue

        # Stopped before wait
        queue.wait_until(2000.0, 10.0, should_stop=lambda: True)

        # Empty queue
        queue.wait_until(2000.0, 10.0, should_stop=lambda: False)

        # Earlier event already at head
        BoundEvent(id="go", name="Go", delay=10, _sm=sm).put()
        queue.wait_until(2000.0, 10.0, should_stop=lambda: False)
        queue.clear()


@pytest.mark.timeout(10)
class TestThreadDelayMode:
    def test_initial_on_enter_delayed_send_does_not_block_constructor_issue_706(self):
        class TimeoutSC(StateChart):
            sync_delay_mode = "thread"

            waiting = State(initial=True)
            acked = State(final=True)
            timed_out = State(final=True)

            ack = waiting.to(acked)
            expire = waiting.to(timed_out)

            def on_enter_waiting(self):
                self._timer = self.send("expire", delay=5000)

            def on_exit_waiting(self):
                self._timer.cancel()

        t0 = time.monotonic()
        sm = TimeoutSC()
        init_elapsed = time.monotonic() - t0

        assert init_elapsed < 0.2
        assert sm.waiting.is_active
        assert isinstance(sm._timer, EventFuture)
        assert not sm._timer.done()

        sm.send("ack")
        assert sm.acked.is_active
        assert sm.is_terminated
        assert sm._timer.cancelled()

    def test_delayed_send_returns_event_future_with_callback_result(self):
        class SM(StateChart):
            sync_delay_mode = "thread"

            dark = State(initial=True)
            lit = State(final=True)
            light = dark.to(lit, on=lambda: "beacon-lit")

        sm = SM()
        t0 = time.monotonic()
        fut = sm.send("light", delay=40)
        send_elapsed = time.monotonic() - t0

        assert send_elapsed < 0.03
        assert isinstance(fut, EventFuture)
        assert fut.result(timeout=2.0) == "beacon-lit"
        assert fut.done()
        assert sm.lit.is_active

    def test_event_declaration_delay_and_zero_override(self):
        class SM(StateChart):
            sync_delay_mode = "thread"

            a = State(initial=True)
            b = State(final=True)
            go = Event(a.to(b, on=lambda: "done"), delay=40)

        sm1 = SM()
        fut = sm1.go()
        assert isinstance(fut, EventFuture)
        assert fut.result(timeout=2.0) == "done"

        sm2 = SM()
        assert sm2.send("go", delay=0) == "done"
        assert sm2.b.is_active

    def test_reschedules_timer_for_earlier_event_and_keeps_earlier_for_later_event(self):
        order: list[str] = []

        class SM(StateChart):
            sync_delay_mode = "thread"

            idle = State(initial=True)
            done = State(final=True)
            ping = idle.to.itself(internal=True, on="record")
            finish = idle.to(done)

            def record(self, tag):
                order.append(tag)
                return tag

        sm = SM()
        t0 = time.monotonic()
        slow = sm.send("ping", delay=5000, send_id="slow", tag="slow")
        fast = sm.send("ping", delay=30, tag="fast")
        later = sm.send("ping", delay=6000, send_id="later", tag="later")

        assert fast.result(timeout=2.0) == "fast"
        assert time.monotonic() - t0 < 1.0
        assert order == ["fast"]

        # Cancel remaining timers cleanly before exiting
        sm.cancel_event("slow")
        assert slow.result() is None
        assert later.cancel() is True
        sm.send("finish")
        assert sm.is_terminated

    def test_cancel_event_reschedules_to_next_pending_event(self):
        class SM(StateChart):
            sync_delay_mode = "thread"

            idle = State(initial=True)
            done = State(final=True)
            step = idle.to(done, on="record")

            def record(self, label):
                return label

        sm = SM()
        first = sm.send("step", delay=30, send_id="first", label="first")
        second = sm.send("step", delay=60, label="second")

        sm.cancel_event("first")
        assert first.done()
        assert first.result() is None
        assert second.result(timeout=2.0) == "second"
        assert sm.done.is_active

    def test_termination_cancels_pending_timer_and_answers_pending_futures(self):
        class SC(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            c = State(final=True)
            finish = a.to(b)
            expire = a.to(c)

        sm_sc = SC()
        pending_sc = sm_sc.send("expire", delay=5000)
        timer = sm_sc._engine._timer
        assert timer is not None
        sm_sc.send("finish")
        assert sm_sc.is_terminated
        assert pending_sc.done()
        assert pending_sc.result() is None
        timer.join(timeout=1.0)
        assert not timer.is_alive()

        # Sending a delayed event to an already-terminated StateChart resolves to None
        after_term = sm_sc.send("expire", delay=5000)
        assert isinstance(after_term, EventFuture)
        assert after_term.done()
        assert after_term.result() is None

        class SM(StateMachine):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            c = State(final=True)
            finish = a.to(b)
            expire = a.to(c)

        sm_strict = SM()
        pending_sm = sm_strict.send("expire", delay=5000)
        sm_strict.send("finish")
        assert pending_sm.done()
        with pytest.raises(TransitionNotAllowed):
            pending_sm.result()

        with pytest.raises(TransitionNotAllowed):
            sm_strict.send("expire", delay=5000)

    def test_exception_retrieved_by_caller_does_not_hit_excepthook(self, thread_errors):
        class FailingSM(StateMachine):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b, on="boom")

            def boom(self):
                raise ValueError("delayed boom")

        sm = FailingSM()
        first = sm.send("go", delay=30)
        second = sm.send("go", delay=5000)

        with pytest.raises(ValueError, match="delayed boom"):
            first.result(timeout=2.0)
        # Pending event queued behind the failing macrostep is also rejected (#686 parity)
        with pytest.raises(ValueError, match="delayed boom"):
            second.result(timeout=2.0)

        del first, second
        gc.collect()
        assert thread_errors == []

    def test_fire_and_forget_exception_routes_to_excepthook_immediately(self, thread_errors):
        hook_called = threading.Event()

        def tracking_hook(args):
            thread_errors.append(args.exc_value)
            hook_called.set()

        orig = threading.excepthook
        threading.excepthook = tracking_hook
        try:

            class FailingSM(StateMachine):
                sync_delay_mode = "thread"
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b, on="boom")

                def on_enter_a(self):
                    self.send("go", delay=25)

                def boom(self):
                    raise ValueError("fire-and-forget boom")

            sm = FailingSM()
            assert sm.a.is_active
            assert hook_called.wait(timeout=2.0)
            assert [str(e) for e in thread_errors] == ["fire-and-forget boom"]
        finally:
            threading.excepthook = orig

    def test_transition_not_allowed_rejects_delayed_future(self):
        class StrictSM(StateMachine):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        sm = StrictSM()
        fut = sm.send("unknown_event", delay=25)
        with pytest.raises(TransitionNotAllowed):
            fut.result(timeout=2.0)

    def test_statechart_catches_delayed_callback_error_as_error_execution(self):
        class ResilientSC(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State()
            recovered = State(final=True)

            go = a.to(b, on="boom")
            error_execution = b.to(recovered)

            def boom(self):
                raise ValueError("handled")

        sm = ResilientSC()
        fut = sm.send("go", delay=25)
        assert fut.result(timeout=2.0) is None
        assert sm.recovered.is_active

    def test_waiting_inside_callback_raises_deadlock_error(self):
        errors: list[Exception] = []

        class ReentrantSM(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            start = a.to.itself(internal=True, on="bad_wait")
            finish = a.to(b)

            def bad_wait(self):
                fut = self.send("finish", delay=5000)
                try:
                    fut.result(timeout=1.0)
                except StateMachineError as exc:
                    errors.append(exc)
                finally:
                    fut.cancel()

        sm = ReentrantSM()
        sm.send("start")
        assert len(errors) == 1
        assert "inside a callback" in str(errors[0])

    def test_concurrent_send_while_processing_lock_held(self):
        entered = threading.Event()
        release = threading.Event()

        class SlowSM(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State()
            c = State(final=True)

            step1 = a.to(b, on="hold")
            step2 = b.to(c, on=lambda: "from-step2")

            def hold(self):
                entered.set()
                release.wait(timeout=2.0)
                return "from-step1"

        sm = SlowSM()
        r1: list[object] = []

        def run_step1():
            r1.append(sm.send("step1"))

        t = threading.Thread(target=run_step1)
        t.start()
        assert entered.wait(timeout=2.0)

        # Sent while thread t holds _processing
        fut2 = sm.send("step2", delay=30)
        assert isinstance(fut2, EventFuture)
        release.set()
        t.join(timeout=2.0)

        assert r1 == ["from-step1"]
        assert fut2.result(timeout=2.0) == "from-step2"
        assert sm.c.is_active

    def test_post_release_recheck_drains_immediate_event_sent_during_exit(self):
        class SM(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State()
            c = State(final=True)
            step1 = a.to(b)
            step2 = b.to(c)

        sm = SM()
        # Inject an already-due event right when next_execution_time is checked after release
        orig_next = sm._engine.external_queue.next_execution_time
        injected = False

        def inject_once():
            nonlocal injected
            if not injected:
                injected = True
                BoundEvent(id="step2", name="Step 2", delay=0, _sm=sm).put()
            return orig_next()

        sm._engine.external_queue.next_execution_time = inject_once  # type: ignore[method-assign]
        sm.send("step1")
        assert sm.c.is_active

    def test_concurrent_cancel_right_after_pop_skips_execution(self):
        ran: list[str] = []

        class SM(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b, on=lambda: ran.append("ran"))

        sm = SM()
        fut = sm.send("go", delay=5000)
        orig_pop = sm._engine.external_queue.pop_due_or_next

        def pop_and_cancel(_now):
            # Pop the trigger and cancel its future before _set_running() claims it
            trigger = sm._engine.external_queue.pop()
            fut.cancel()
            return trigger, None

        sm._engine.external_queue.pop_due_or_next = pop_and_cancel  # type: ignore[method-assign]
        try:
            sm.process_due_events()
        finally:
            sm._engine.external_queue.pop_due_or_next = orig_pop  # type: ignore[method-assign]

        assert ran == []
        assert sm.a.is_active
        assert fut.cancelled()

    def test_engine_stop_and_timer_fire_after_stop_or_gc(self):
        class SM(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        sm = SM()
        fut = sm.send("go", delay=5000)
        timer = sm._engine._timer
        assert timer is not None
        sm._engine.stop()
        timer.join(timeout=1.0)
        assert not timer.is_alive()

        # Calling timer callback with a stale timer leaves the active timer untouched
        sm2 = SM()
        fut2 = sm2.send("go", delay=5000)
        active_timer = sm2._engine._timer
        assert active_timer is not None
        sm2._engine._on_timer_fired(object())
        assert sm2._engine._timer is active_timer
        fut2.cancel()

        # Stopping settles pending futures and cancels the timer
        sync_mod._fire_scheduled_timer(weakref.ref(sm._engine))
        assert fut.done()
        assert fut.result() is None

        dead_engine_ref = weakref.ref(sm._engine)
        del sm, fut
        gc.collect()
        sync_mod._fire_scheduled_timer(dead_engine_ref)

        # _cancel_trigger with dead weakrefs is a safe no-op
        sync_mod._cancel_trigger(dead_engine_ref, dead_engine_ref)  # type: ignore[arg-type]

    def test_sync_timer_noop_when_not_running_or_unchanged_head(self):
        class SM(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            ping = a.to.itself(internal=True)
            go = a.to(b)

        sm = SM()
        head = sm.send("ping", delay=5000, send_id="head")
        later = sm.send("ping", delay=10_000, send_id="later")
        active_timer = sm._engine._timer
        assert active_timer is not None

        # Cancelling a non-head event or nonexistent send_id does not respawn the head timer
        assert later.cancel() is True
        assert sm._engine._timer is active_timer
        sm.cancel_event("nonexistent")
        assert sm._engine._timer is active_timer

        head.cancel()
        sm.send("go")
        assert sm.is_terminated
        sm._engine._sync_timer()
        assert sm._engine._timer is None

    def test_cancelled_non_head_triggers_compact_and_release_payloads(self):
        class Payload:
            pass

        class SM(StateChart):
            sync_delay_mode = "defer"
            idle = State(initial=True)
            ping = idle.to.itself(internal=True)

        sm = SM()
        head = sm.send("ping", delay=60_000, send_id="head")
        payload_refs = []
        for i in range(40):
            p = Payload()
            payload_refs.append(weakref.ref(p))
            fut = sm.send("ping", delay=120_000 + i, send_id=f"c{i}", payload=p)
            if i % 2 == 0:
                fut.cancel()
            else:
                sm.cancel_event(f"c{i}")
            del p, fut

        gc.collect()
        assert all(ref() is None for ref in payload_refs)
        assert len(sm._engine.external_queue.queue.queue) == 1
        head.cancel()

    def test_done_callback_sees_terminated_parallel_and_dropped_siblings(self):
        observed: list[tuple[bool, bool]] = []

        class ParallelFinal(StateChart):
            sync_delay_mode = "thread"

            class work(State.Parallel, initial=True):
                class r1(State.Compound):
                    a = State(initial=True)
                    f1 = State(final=True)
                    done_r1 = a.to(f1)

                class r2(State.Compound):
                    b = State(initial=True)
                    f2 = State(final=True)
                    done_r2 = b.to(f2)

            noop = work.to.itself(internal=True)

        sm = ParallelFinal()
        sm.send("done_r1")
        sibling = sm.send("noop", delay=5000)
        finisher = sm.send("done_r2", delay=20)
        finisher.add_done_callback(lambda _f: observed.append((sm.is_terminated, sibling.done())))

        finisher.result(timeout=2.0)
        assert observed == [(True, True)]
        assert sibling.result() is None

    def test_done_callback_on_error_runs_inside_processing_step_and_keeps_recovery(self):
        callback_errors: list[Exception] = []

        class RecoverySM(StateMachine):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            c = State(final=True)

            fail = a.to(b, on="boom")
            recover = a.to(c, on=lambda: "recovered")

            def boom(self):
                raise ValueError("trip")

        sm = RecoverySM()
        recovery_holder: list[EventFuture[object]] = []
        f1 = sm.send("fail", delay=25)
        f2 = sm.send("recover", delay=5000)

        def on_f2_done(fut):
            # Calling .result() on a new delayed event from inside the done callback must hit
            # the reentrancy guard instead of deadlocking.
            new_fut = sm.send("recover", delay=25)
            recovery_holder.append(new_fut)
            try:
                new_fut.result(timeout=1.0)
            except StateMachineError as exc:
                callback_errors.append(exc)

        f2.add_done_callback(on_f2_done)

        with pytest.raises(ValueError, match="trip"):
            f1.result(timeout=2.0)
        with pytest.raises(ValueError, match="trip"):
            f2.result(timeout=2.0)

        assert len(callback_errors) == 1
        assert "inside a callback" in str(callback_errors[0])
        assert recovery_holder[0].result(timeout=2.0) == "recovered"
        assert sm.c.is_active

    def test_post_release_retry_preserves_first_result_under_contention(self):
        class SM(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State()
            c = State(final=True)
            step1 = a.to(b, on=lambda: "v1")
            step2 = b.to(c, on=lambda: "v2")

        sm = SM()
        orig_next = sm._engine.external_queue.next_execution_time
        orig_acquire = sm._engine._processing.acquire
        triggered = False

        def inject_and_contend():
            nonlocal triggered
            if not triggered:
                triggered = True
                BoundEvent(id="step2", name="Step 2", delay=0, _sm=sm).put()
                # Simulate another thread taking the lock right before retry acquire
                sm._engine._processing.acquire(blocking=False)
            return orig_next()

        sm._engine.external_queue.next_execution_time = inject_and_contend  # type: ignore[method-assign]
        try:
            result = sm.send("step1")
        finally:
            sm._engine.external_queue.next_execution_time = orig_next  # type: ignore[method-assign]
            if sm._engine._processing.locked():
                sm._engine._processing.release()
            assert orig_acquire is not None

        assert result == "v1"
        sm.process_due_events()
        assert sm.c.is_active

    def test_cancel_trigger_twice_returns_false_and_engine_del_settles_futures(self):
        class SM(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        sm = SM()
        trigger = BoundEvent(id="go", name="Go", delay=5000, _sm=sm).put()
        assert sm._engine.external_queue.cancel_trigger(trigger) is True
        assert sm._engine.external_queue.cancel_trigger(trigger) is False
        sm._engine._on_future_cancelled(trigger)

        # Trigger engine __del__ with a pending future: future must be settled, not stranded
        sm2 = SM()
        pending = sm2.send("go", delay=5000)
        sm2._engine.__del__()
        assert pending.done()
        assert pending.result() is None

    def test_event_future_has_no_reference_cycle(self):
        class SM(StateChart):
            sync_delay_mode = "thread"
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b, on=lambda: "ok")

        sm = SM()

        def schedule_and_wait():
            fut = sm.send("go", delay=20)
            assert fut.result(timeout=2.0) == "ok"
            return weakref.ref(fut)

        fut_ref = schedule_and_wait()
        # Freed immediately via refcounting without needing gc.collect()
        assert fut_ref() is None


class TestDeferDelayMode:
    def test_initial_on_enter_delayed_send_returns_immediately_without_threads(self, clock):
        before_threads = set(threading.enumerate())

        class DeferredSC(StateChart):
            sync_delay_mode = "defer"

            waiting = State(initial=True)
            timed_out = State(final=True)
            expire = waiting.to(timed_out, on=lambda: "expired")

            def on_enter_waiting(self):
                self._timeout = self.send("expire", delay=500)

        sm = DeferredSC()
        assert set(threading.enumerate()) == before_threads
        assert sm.waiting.is_active
        assert isinstance(sm._timeout, EventFuture)
        assert not sm._timeout.done()

        # Waiting on an unsettled deferred future raises instead of deadlocking
        with pytest.raises(StateMachineError, match="sync_delay_mode='defer'"):
            sm._timeout.result()

        # Not due yet
        clock.now += 0.2
        sm.process_due_events()
        assert sm.waiting.is_active
        assert not sm._timeout.done()

        # Now due
        clock.now += 0.3
        sm.process_due_events()
        assert sm.timed_out.is_active
        assert sm._timeout.done()
        assert sm._timeout.result() == "expired"

    def test_later_send_drains_due_delayed_events_in_order(self, clock):
        trace: list[str] = []

        class SM(StateChart):
            sync_delay_mode = "defer"
            idle = State(initial=True)
            ping = idle.to.itself(internal=True, on="record")

            def record(self, tag):
                trace.append(tag)
                return tag

        sm = SM()
        f1 = sm.send("ping", delay=100, tag="t100")
        f2 = sm.send("ping", delay=200, tag="t200")
        clock.now += 0.15

        assert sm.send("ping", tag="now") == "now"
        assert f1.result() == "t100"
        assert trace == ["t100", "now"]
        assert f1.done()
        assert not f2.done()

        clock.now += 0.1
        sm.process_due_events()
        assert trace == ["t100", "now", "t200"]
        assert f2.result() == "t200"

    def test_immediate_send_raises_when_earlier_due_delayed_event_fails(self, clock):
        class StrictDeferred(StateMachine):
            sync_delay_mode = "defer"
            a = State(initial=True)
            b = State(final=True)
            fail = a.to(b, on="boom")
            ok = a.to(b, on=lambda: "ok")

            def boom(self):
                raise ValueError("earlier failed")

        sm = StrictDeferred()
        f_fail = sm.send("fail", delay=50)
        clock.now += 0.1

        with pytest.raises(ValueError, match="earlier failed"):
            sm.send("ok")
        with pytest.raises(ValueError, match="earlier failed"):
            f_fail.result()

    def test_defer_cancellation_and_exception(self, clock):
        class StrictDeferred(StateMachine):
            sync_delay_mode = "defer"
            a = State(initial=True)
            b = State(final=True)
            ok = a.to(b)
            fail = a.to(b, on="boom")

            def boom(self):
                raise ValueError("deferred boom")

        sm = StrictDeferred()
        cancelled = sm.send("ok", delay=50)
        assert cancelled.cancel() is True
        failing = sm.send("fail", delay=100)

        clock.now += 0.2
        sm.process_due_events()
        assert failing.done()
        with pytest.raises(ValueError, match="deferred boom"):
            failing.result()
        with pytest.raises(CancelledError):
            cancelled.result()


@pytest.mark.timeout(10)
class TestInvokedChildWithNonBlockingDelays:
    @pytest.mark.parametrize("mode", ["thread", "defer"])
    def test_statechart_invoker_waits_for_child_with_delayed_completion(self, mode):
        class ChildSM(StateChart):
            sync_delay_mode = mode
            working = State(initial=True)
            done = State(final=True)
            finish = working.to(done)

            def on_enter_working(self):
                self.send("finish", delay=40)

        class ParentSM(StateChart):
            running = State(initial=True, invoke=ChildSM)
            completed = State(final=True)
            done_invoke_running = running.to(completed)

        parent = ParentSM()
        deadline = time.monotonic() + 3.0
        while not parent.is_terminated and time.monotonic() < deadline:
            time.sleep(0.02)
        assert parent.completed.is_active

    def test_statechart_invoker_cancelled_before_and_during_construction(self):
        started = threading.Event()
        release = threading.Event()

        class SlowInitChild(StateChart):
            sync_delay_mode = "thread"
            waiting = State(initial=True)
            done = State(final=True)
            expire = waiting.to(done)

            def on_enter_waiting(self):
                started.set()
                release.wait(timeout=2.0)
                self.send("expire", delay=5000)

        # Cancelled before run() starts
        inv1 = StateChartInvoker(SlowInitChild)
        ctx1 = InvokeContext(
            invokeid="c1",
            state_id="s",
            send=lambda *a, **kw: None,
            machine=None,  # type: ignore[arg-type]
        )
        ctx1.cancelled.set()
        inv1.run(ctx1)
        assert inv1._child is None

        # Cancelled while child constructor is running: child timer must be stopped
        inv2 = StateChartInvoker(SlowInitChild)
        ctx2 = InvokeContext(
            invokeid="c2",
            state_id="s",
            send=lambda *a, **kw: None,
            machine=None,  # type: ignore[arg-type]
        )
        t = threading.Thread(target=inv2.run, args=(ctx2,))
        t.start()
        assert started.wait(timeout=2.0)
        ctx2.cancelled.set()
        inv2.on_cancel()
        release.set()
        t.join(timeout=2.0)
        assert inv2._child is None

    def test_wait_for_child_completion_waits_through_in_flight_step_and_chained_delays(self):
        from statemachine.invoke import _wait_for_child_completion

        class ChainedChild(StateChart):
            sync_delay_mode = "defer"
            s1 = State(initial=True)
            s2 = State()
            done = State(final=True)

            step1 = s1.to(s2)
            step2 = s2.to(done)

            def on_enter_s1(self):
                self.send("step1", delay=20)

            def on_enter_s2(self):
                self.send("step2", delay=20)

        child = ChainedChild()
        cancelled = threading.Event()

        # Hold child._engine._processing briefly so _wait_for_child_completion exercises
        # the acquire timeout retry without exiting prematurely mid-transition.
        assert child._engine._processing.acquire(blocking=False)

        def release_later():
            time.sleep(0.03)
            child._engine._processing.release()

        releaser = threading.Thread(target=release_later)
        releaser.start()
        _wait_for_child_completion(child, cancelled)
        releaser.join(timeout=2.0)

        assert child.is_terminated
        assert child.done.is_active

    @pytest.mark.parametrize("mode", ["thread", "defer"])
    def test_declarative_invoker_waits_for_child_with_delayed_event(self, mode):
        class BaseChart(StateChart):
            sync_delay_mode = mode

        doc = {
            "states": {
                "parent_wait": {
                    "initial": True,
                    "invoke": [
                        {
                            "id": "child1",
                            "content": {
                                "states": {
                                    "sub0": {
                                        "initial": True,
                                        "enter": [
                                            {"send": {"event": "ready", "target": "#_parent"}},
                                            {"send": {"event": "child_timeout", "delay": "2s"}},
                                        ],
                                        "transitions": [
                                            {
                                                "event": "go_finish",
                                                "target": "sub_final",
                                                "on": [
                                                    {
                                                        "send": {
                                                            "event": "child_ok",
                                                            "target": "#_parent",
                                                        }
                                                    }
                                                ],
                                            },
                                            {"event": "child_timeout", "target": "sub_final"},
                                        ],
                                    },
                                    "sub_final": {"final": True},
                                }
                            },
                        }
                    ],
                    "transitions": [
                        {
                            "event": "ready",
                            "target": "parent_wait",
                            "internal": True,
                            "on": [{"send": {"event": "go_finish", "target": "#_child1"}}],
                        },
                        {"event": "child_ok", "target": "passed"},
                        {"event": "done.invoke", "target": "failed"},
                    ],
                },
                "passed": {"final": True},
                "failed": {"final": True},
            }
        }

        cls = load(json.dumps(doc), format="json", base_class=BaseChart)
        sm = cls()
        deadline = time.monotonic() + 3.0
        while not sm.is_terminated and time.monotonic() < deadline:
            time.sleep(0.02)
            sm.process_due_events()
        assert sm.states["passed"].is_active


class TestAsyncProcessDueEvents:
    @pytest.mark.asyncio()
    async def test_async_process_due_events_does_not_wait_for_future_events(self, clock):
        class AsyncSM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

            async def on_go(self):
                return "async-went"

        sm = AsyncSM()
        await sm.activate_initial_state()
        BoundEvent(id="go", name="Go", delay=5000, _sm=sm).put()

        assert await sm.process_due_events() is None
        assert sm.a.is_active

        clock.now += 5.0
        assert await sm.process_due_events() == "async-went"
        assert sm.b.is_active
