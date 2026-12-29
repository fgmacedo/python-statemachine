"""Events sent to an async machine from another thread or another event loop."""

import asyncio
import threading
import time

import pytest
from statemachine.contrib.timeout import timeout
from statemachine.exceptions import TransitionNotAllowed
from statemachine.io import load
from statemachine.utils import _cached_loop
from statemachine.utils import reject_future
from statemachine.utils import resolve_future

from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine

TIMEOUT = 5


@pytest.fixture(params=[False, True], ids=["default", "asyncio-debug"])
def debug(request):
    return request.param


def run(coroutine, debug=False):
    """Run on a loop of its own, in a daemon thread, so a send that hangs fails the test."""
    outcome = []

    def target():
        try:
            outcome.append((asyncio.run(coroutine, debug=debug), None))
        except BaseException as e:
            outcome.append((None, e))

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(TIMEOUT)
    assert outcome, "the event loop is still waiting"
    result, error = outcome[0]
    if error is not None:
        raise error
    return result


async def wait_until(condition):
    deadline = time.monotonic() + TIMEOUT
    while not condition():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.01)


def run_in_thread(func):
    thread = threading.Thread(target=func, daemon=True)
    thread.start()
    return thread


class Relay(StateChart):
    """``slow`` holds the processing lock until ``release`` is set."""

    catch_errors_as_events = False

    s = State(initial=True)
    slow = s.to.itself(internal=True)
    echo = s.to.itself(internal=True)
    fail = s.to.itself(internal=True)

    def __init__(self, **kwargs):
        self.holding = threading.Event()
        self.release = threading.Event()
        self.threads = []
        super().__init__(**kwargs)

    async def on_slow(self):
        self.holding.set()
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        return "slow"

    async def on_echo(self, value=None, loop=None):
        self.threads.append(threading.current_thread())
        return loop if loop is not None else value

    async def on_fail(self):
        raise ValueError("boom")


class Listener(Relay):
    """A sync handler sends the events the test hands to it, and never ends by itself."""

    def __init__(self, **kwargs):
        self.ctx_ready = threading.Event()
        super().__init__(**kwargs)

    def on_invoke_s(self, ctx):
        self.ctx = ctx
        self.ctx_ready.set()


async def start_listener():
    sm = Listener()
    await sm.activate_initial_state()
    await wait_until(sm.ctx_ready.is_set)
    return sm


class ReleasedAfterFailedAcquire:
    """Lock held initially and released right after the first non-blocking acquire fails,
    simulating another thread releasing the processing lock before a waiter registers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.lock.acquire()

    def acquire(self, blocking):
        acquired = self.lock.acquire(blocking=blocking)
        if not acquired:
            self.lock.release()
        return acquired

    def __getattr__(self, name):
        return getattr(self.lock, name)


class TestContextSendFromThread:
    def test_event_is_processed_by_the_loop_of_the_invocation(self, debug):
        async def main():
            sm = await start_listener()
            assert await asyncio.to_thread(sm.ctx.send, "echo", value=1) is None
            await wait_until(lambda: sm.threads)
            assert sm.threads == [threading.current_thread()]

        run(main(), debug)

    def test_sender_thread_gets_no_event_loop(self):
        """Nothing would close it when the thread ends."""

        async def main():
            sm = await start_listener()

            def send():
                sm.ctx.send("echo")
                return hasattr(_cached_loop, "loop")

            assert await asyncio.to_thread(send) is False

        run(main())

    def test_event_sent_while_the_loop_holds_the_lock(self, debug):
        async def main():
            sm = await start_listener()
            slow = asyncio.create_task(sm.send("slow"))
            await wait_until(sm.holding.is_set)
            assert await asyncio.to_thread(sm.ctx.send, "echo") is None
            sm.release.set()
            assert await slow == "slow"
            assert sm.threads == [threading.current_thread()]

        run(main(), debug)

    def test_error_goes_to_the_exception_handler_of_the_loop(self, debug):
        async def main():
            reported = []
            asyncio.get_running_loop().set_exception_handler(
                lambda _loop, context: reported.append(context["exception"])
            )
            sm = await start_listener()
            await asyncio.to_thread(sm.ctx.send, "fail")
            await wait_until(lambda: reported)
            assert [str(e) for e in reported] == ["boom"]
            assert await sm.send("echo", value=2) == 2

        run(main(), debug)

    def test_error_while_the_loop_holds_the_lock_does_not_fail_the_holder(self, debug):
        async def main():
            reported = []
            asyncio.get_running_loop().set_exception_handler(
                lambda _loop, context: reported.append(context["exception"])
            )
            sm = await start_listener()
            slow = asyncio.create_task(sm.send("slow"))
            await wait_until(sm.holding.is_set)
            assert await asyncio.to_thread(sm.ctx.send, "fail") is None
            sm.release.set()
            assert await slow == "slow"
            await wait_until(lambda: reported)
            assert [str(e) for e in reported] == ["boom"]
            assert await sm.send("echo", value=2) == 2

        run(main(), debug)

    def test_send_after_termination_goes_to_the_exception_handler(self, debug):
        class Terminable(StateMachine):
            active = State(initial=True)
            done = State(final=True)
            finish = active.to(done)
            echo = active.to.itself(internal=True)

            def __init__(self, **kwargs):
                self.ctx_ready = threading.Event()
                super().__init__(**kwargs)

            def on_invoke_active(self, ctx):
                self.ctx = ctx
                self.ctx_ready.set()

            async def on_echo(self):
                return "ok"

        async def main():
            reported = []
            asyncio.get_running_loop().set_exception_handler(
                lambda _loop, context: reported.append(context["exception"])
            )
            sm = Terminable()
            await sm.activate_initial_state()
            await wait_until(sm.ctx_ready.is_set)
            await sm.send("finish")
            assert await asyncio.to_thread(sm.ctx.send, "echo") is None
            await wait_until(lambda: reported)
            assert isinstance(reported[0], TransitionNotAllowed)

        run(main(), debug)

    def test_event_sent_while_another_thread_releases_the_lock(self, debug):
        async def main():
            sm = await start_listener()
            sm._engine._processing = ReleasedAfterFailedAcquire()
            assert await asyncio.to_thread(sm.ctx.send, "echo", value=9) is None
            await wait_until(lambda: sm.threads)
            assert sm.threads == [threading.current_thread()]

        run(main(), debug)

    def test_payload_kwarg_named_loop_is_forwarded(self, debug):
        received = []

        class LoopPayload(Listener):
            async def on_echo(self, value=None, loop=None):
                received.append(loop)
                return await super().on_echo(value=value, loop=loop)

        async def main():
            sm = LoopPayload()
            await sm.activate_initial_state()
            await wait_until(sm.ctx_ready.is_set)
            assert await asyncio.to_thread(sm.ctx.send, "echo", loop="payload") is None
            await wait_until(lambda: received)
            assert received == ["payload"]

        run(main(), debug)

    def test_burst_sends_coalesce_to_one_delivery_task(self, debug):
        async def main():
            sm = await start_listener()
            slow = asyncio.create_task(sm.send("slow"))
            await wait_until(sm.holding.is_set)

            def burst():
                for i in range(50):
                    sm.ctx.send("echo", value=i)

            await asyncio.to_thread(burst)
            await asyncio.sleep(0)
            assert sm._engine._invoke_manager._delivery_task is not None
            assert len(sm._engine._lock_waiters) <= 1
            sm.release.set()
            assert await slow == "slow"
            await wait_until(lambda: len(sm.threads) == 50)

        run(main(), debug)

    def test_callback_error_after_delivered_event_goes_to_exception_handler(self, debug):
        class Chained(Listener):
            trigger_chain = Listener.s.to.itself(internal=True)

            async def on_trigger_chain(self):
                self.fail.put()
                return "ok"

        async def main():
            reported = []
            asyncio.get_running_loop().set_exception_handler(
                lambda _loop, context: reported.append(context["exception"])
            )
            sm = Chained()
            await sm.activate_initial_state()
            await wait_until(sm.ctx_ready.is_set)
            await asyncio.to_thread(sm.ctx.send, "trigger_chain")
            await wait_until(lambda: reported)
            assert [str(e) for e in reported] == ["boom"]

        run(main(), debug)

    def test_cancelled_delayed_delivery_does_not_report_error(self, debug):
        reported = []

        async def main():
            asyncio.get_running_loop().set_exception_handler(
                lambda _loop, context: reported.append(context)
            )
            sm = await start_listener()
            await asyncio.to_thread(sm.ctx.send, "echo", delay=60_000)
            await asyncio.sleep(0.02)

        run(main(), debug)
        assert reported == []

    def test_coroutine_handler_awaits_the_result(self, debug):
        async def main():
            sm = await start_listener()
            assert await sm.ctx.send("echo", value=3) == 3

        run(main(), debug)

    def test_coroutine_on_another_loop_awaits_ctx_send(self, debug):
        async def main():
            sm = await start_listener()

            async def foreign():
                return await sm.ctx.send("echo", value=6)

            assert await asyncio.to_thread(run, foreign(), debug) == 6

        run(main(), debug)

    def test_event_sent_after_the_loop_ended_is_processed_by_the_sender(self):
        sm = run(start_listener())
        assert sm.ctx.send("echo", value=4) == 4
        assert sm.threads == [threading.current_thread()]

    def test_machine_used_from_sync_code(self):
        """No loop outlives the call that entered the state, so the sender processes the event."""
        sm = Listener()
        sm.activate_initial_state()
        assert sm.ctx_ready.wait(TIMEOUT)
        assert sm.ctx.send("echo", value=5) == 5

    def test_machine_used_from_sync_code_while_sync_loop_is_running(self):
        """Even while ``_cached_loop`` is running during a sync call, ``ctx.send`` must not
        hand off to that loop (which stops as soon as the sync call returns)."""
        sm = Listener()
        sm.activate_initial_state()
        assert sm.ctx_ready.wait(TIMEOUT)

        def send_fail_while_holding():
            assert sm.holding.wait(TIMEOUT)
            sm.ctx.send("fail")
            sm.release.set()

        sender = run_in_thread(send_fail_while_holding)
        with pytest.raises(ValueError, match="boom"):
            sm.send("slow")
        sender.join(TIMEOUT)


class TestSendFromAnotherLoop:
    @pytest.mark.parametrize("locked", [True, False], ids=["locked", "idle"])
    def test_caller_gets_its_result_and_exception(self, debug, locked):
        async def main():
            sm = Relay()
            await sm.activate_initial_state()
            slow = None
            if locked:
                slow = asyncio.create_task(sm.send("slow"))
                await wait_until(sm.holding.is_set)

            async def foreign():
                results = asyncio.gather(
                    sm.send("echo", value=3), sm.send("fail"), return_exceptions=True
                )
                await asyncio.sleep(0.05)
                sm.release.set()
                return await results

            result, error = await asyncio.to_thread(run, foreign(), debug)
            assert result == 3
            assert str(error) == "boom"
            if slow:
                assert await slow == "slow"

        run(main(), debug)

    def test_failure_rejects_events_queued_behind_it_from_another_loop(self, debug):
        async def main():
            sm = Relay()
            await sm.activate_initial_state()
            slow = asyncio.create_task(sm.send("slow"))
            await wait_until(sm.holding.is_set)

            async def foreign():
                results = asyncio.gather(
                    sm.send("fail"), sm.send("echo", value=3), return_exceptions=True
                )
                await asyncio.sleep(0.05)
                sm.release.set()
                return await results

            first, second = await asyncio.to_thread(run, foreign(), debug)
            assert str(first) == "boom"
            assert str(second) == "boom"
            assert await slow == "slow"

        run(main(), debug)

    @pytest.mark.parametrize("base", [StateMachine, StateChart])
    def test_termination_drops_events_queued_from_another_loop(self, debug, base):
        class Ending(base):
            active = State(initial=True)
            done = State(final=True)
            finish = active.to(done)
            echo = active.to.itself(internal=True)

            def __init__(self, **kwargs):
                self.holding = threading.Event()
                self.release = threading.Event()
                super().__init__(**kwargs)

            async def before_finish(self):
                self.holding.set()
                while not self.release.is_set():
                    await asyncio.sleep(0.01)

            async def on_echo(self):
                return "ok"

        async def main():
            sm = Ending()
            await sm.activate_initial_state()
            finishing = asyncio.create_task(sm.send("finish"))
            await wait_until(sm.holding.is_set)

            async def foreign():
                pending = asyncio.create_task(sm.send("echo"))
                await asyncio.sleep(0.05)
                sm.release.set()
                return await pending

            if base is StateMachine:
                with pytest.raises(TransitionNotAllowed):
                    await asyncio.to_thread(run, foreign(), debug)
            else:
                assert await asyncio.to_thread(run, foreign(), debug) is None
            await finishing

        run(main(), debug)


class TestLockHeldByAnotherThread:
    @pytest.fixture()
    def held(self):
        """A machine whose lock is held by a plain thread."""
        sm = Relay()
        sm.activate_initial_state()
        errors = []

        def hold():
            try:
                sm.send("slow")
            except BaseException as e:
                errors.append(e)
            finally:
                _cached_loop.loop.close()

        thread = run_in_thread(hold)
        assert sm.holding.wait(TIMEOUT)
        yield sm
        sm.release.set()
        thread.join(TIMEOUT)
        assert errors == []

    def test_waiting_caller_is_woken_with_its_result(self, held, debug):
        async def main():
            asyncio.get_running_loop().call_later(0.05, held.release.set)
            return await held.send("echo", value=4)

        assert run(main(), debug) == 4

    def test_waiting_caller_is_woken_with_its_exception(self, held, debug):
        async def main():
            asyncio.get_running_loop().call_later(0.05, held.release.set)
            await held.send("fail")

        with pytest.raises(ValueError, match="boom"):
            run(main(), debug)

    def test_caller_of_a_cancelled_event_is_woken(self, held, debug):
        async def main():
            waiting = asyncio.ensure_future(held.send("echo", send_id="x", value=5))
            await asyncio.sleep(0.05)
            await asyncio.to_thread(held.cancel_event, "x")
            return await waiting

        assert run(main(), debug) is None

    def test_caller_cancelled_while_its_answer_is_on_the_way(self, debug):
        async def main():
            future = asyncio.get_running_loop().create_future()
            answering = run_in_thread(lambda: resolve_future(future, "late"))
            answering.join(TIMEOUT)
            future.cancel()
            await asyncio.sleep(0)
            assert future.cancelled()

        run(main(), debug)

    def test_answering_a_caller_whose_loop_was_closed(self, held):
        loop = asyncio.new_event_loop()
        abandoned = loop.create_task(self.echo(held))
        loop.run_until_complete(asyncio.sleep(0.05))
        loop.close()
        held.release.set()
        assert run(self.echo(held)) == 7
        assert not abandoned.done()
        abandoned._log_destroy_pending = False

    def test_rejecting_a_future_whose_loop_was_closed_returns_false(self):
        loop = asyncio.new_event_loop()
        future = loop.create_future()
        loop.close()
        assert reject_future(future, ValueError("late")) is False

    @staticmethod
    async def echo(sm):
        return await sm.send("echo", value=7)

    def test_caller_acquires_lock_before_cross_thread_settlement_runs(self, debug):
        """Another thread settles the caller's future via ``call_soon_threadsafe`` and releases
        the lock before the caller's task takes its first step on its own loop."""
        sm = Relay()
        sm.activate_initial_state()
        errors = []

        def hold():
            try:
                sm.send("slow")
            except BaseException as e:
                errors.append(e)
            finally:
                _cached_loop.loop.close()

        async def main():
            holder = run_in_thread(hold)
            assert sm.holding.wait(TIMEOUT)
            # ``sm.send`` puts both triggers synchronously; tasks are scheduled on this loop
            # before the holder settles their futures and releases the lock.
            t_echo = asyncio.create_task(sm.send("echo", value=42))
            t_fail = asyncio.create_task(sm.send("fail"))
            sm.release.set()
            holder.join(TIMEOUT)
            assert await t_echo == 42
            with pytest.raises(ValueError, match="boom"):
                await t_fail

        run(main(), debug)
        assert errors == []

    def test_lock_released_before_the_caller_starts_waiting(self):
        """The holder found the queue empty and releases the lock right after the caller,
        having failed to take it, and before the caller asks to be woken."""
        sm = Relay()
        sm.activate_initial_state()
        sm._engine._processing = ReleasedAfterFailedAcquire()
        assert run(self.echo(sm)) == 7


class TestInvokeAfterSendFromSyncHandler:
    def test_invoke_of_the_entered_state_runs_to_its_end(self, debug):
        class Import(StateChart):
            downloading = State(initial=True)
            parsing = State()
            ready = State(final=True)
            downloaded = downloading.to(parsing)
            done_invoke_parsing = parsing.to(ready)

            def on_invoke_downloading(self, ctx):
                ctx.send("downloaded")

            async def on_invoke_parsing(self):
                await asyncio.sleep(0.01)

        async def main():
            sm = Import()
            await sm.activate_initial_state()
            await wait_until(lambda: sm.is_terminated)
            assert sm.configuration_values == {"ready"}

        run(main(), debug)

    def test_event_a_document_child_sends_to_its_parent(self, debug):
        threads = []

        class Model:
            state = None

            async def is_allowed(self):
                threads.append(threading.current_thread())
                return True

        Parent = load(
            """
            name: Parent
            states:
              waiting:
                initial: true
                invoke:
                  - content:
                      states:
                        running:
                          initial: true
                          enter:
                            - send: {event: finish, target: "#_parent"}
                transitions:
                  - {event: finish, target: finished, cond: is_allowed}
              finished:
                final: true
            """,
            format="yaml",
            validate=True,
        )

        async def main():
            sm = Parent(Model())
            await sm.activate_initial_state()
            await wait_until(lambda: sm.is_terminated)
            assert set(threads) == {threading.current_thread()}

        run(main(), debug)

    def test_timeout_entering_async_invoked_state(self, debug):
        class Retry(StateChart):
            waiting = State(initial=True, invoke=timeout(0.01, on="expired"))
            retrying = State()
            ready = State(final=True)
            expired = waiting.to(retrying)
            done_invoke_retrying = retrying.to(ready)

            async def on_invoke_retrying(self):
                await asyncio.sleep(0.01)

        async def main():
            sm = Retry()
            await sm.activate_initial_state()
            await wait_until(lambda: sm.is_terminated)
            assert sm.configuration_values == {"ready"}

        run(main(), debug)

    @pytest.mark.parametrize("fails", [False, True], ids=["done", "error"])
    def test_outcome_of_a_handler_that_left_its_state_is_ignored_on_sync_engine(self, fails):
        """On the sync engine, a handler that queues ``done.invoke`` or ``error.execution``
        while the transition leaving its state is still running must have that outcome dropped."""
        handler_queued_outcome = threading.Event()
        in_before_leave = threading.Event()

        class SyncJob(StateMachine):
            working = State(initial=True)
            left = State()
            leave = working.to(left)
            check = left.to.itself()

            def on_invoke_working(self, ctx):
                assert in_before_leave.wait(TIMEOUT)
                if fails:
                    raise ValueError("late")
                return "late"

            def before_leave(self):
                in_before_leave.set()
                assert handler_queued_outcome.wait(TIMEOUT)

            def on_check(self):
                return "checked"

        sm = SyncJob()
        original_put = sm._engine.external_queue.put

        def spy_put(trigger_data):
            original_put(trigger_data)
            if str(trigger_data.event).startswith(("done.invoke.", "error.execution")):
                handler_queued_outcome.set()

        sm._engine.external_queue.put = spy_put
        sm.send("leave")
        assert sm.configuration_values == {"left"}
        assert sm.send("check") == "checked"

    @pytest.mark.parametrize("fails", [False, True], ids=["done", "error"])
    def test_outcome_of_a_handler_that_left_its_state_is_ignored(self, debug, fails):
        """The handler ends while the event it sent is still being processed."""
        outcome_queued = threading.Event()

        class Job(StateMachine):
            working = State(initial=True)
            left = State()
            leave = working.to(left)
            check = left.to.itself()

            def on_invoke_working(self, ctx):
                ctx.send("leave")
                if fails:
                    raise ValueError("late")

            async def before_leave(self):
                await wait_until(outcome_queued.is_set)

            async def on_check(self):
                return "checked"

        async def main():
            reported = []
            asyncio.get_running_loop().set_exception_handler(
                lambda _loop, context: reported.append(context)
            )
            sm = Job()
            original_put = sm._engine.external_queue.put

            def spy_put(trigger_data):
                original_put(trigger_data)
                if str(trigger_data.event).startswith(("done.invoke.", "error.execution")):
                    outcome_queued.set()

            sm._engine.external_queue.put = spy_put
            await sm.activate_initial_state()
            await wait_until(lambda: sm.configuration_values == {"left"})
            assert await sm.send("check") == "checked"
            await asyncio.sleep(0.05)
            assert reported == []
            with pytest.raises(TransitionNotAllowed):
                await sm.send("leave")

        run(main(), debug)

    def test_domain_event_carrying_handler_exception_is_not_dropped(self, debug):
        """Dropping ``error.execution`` must not cancel a domain event carrying the same error."""
        outcome_queued = threading.Event()
        reported_errors = []

        class Job(StateMachine):
            working = State(initial=True)
            left = State()
            leave = working.to(left)
            report = left.to.itself()

            def on_invoke_working(self, ctx):
                err = ValueError("shared")
                ctx.send("leave")
                ctx.send("report", error=err)
                raise err

            async def before_leave(self):
                await wait_until(outcome_queued.is_set)

            async def on_report(self, error):
                reported_errors.append(error)

        async def main():
            sm = Job()
            original_put = sm._engine.external_queue.put

            def spy_put(trigger_data):
                original_put(trigger_data)
                if str(trigger_data.event) == "error.execution":
                    outcome_queued.set()

            sm._engine.external_queue.put = spy_put
            await sm.activate_initial_state()
            await wait_until(lambda: len(reported_errors) == 1)
            assert str(reported_errors[0]) == "shared"

        run(main(), debug)


class TestInvokeOfAClosedLoop:
    @pytest.mark.parametrize("catch_errors", [False, True])
    def test_state_is_left(self, catch_errors):
        class SM(StateChart):
            catch_errors_as_events = catch_errors

            loading = State(initial=True)
            left = State(final=True)
            leave = loading.to(left)

            async def on_invoke_loading(self):
                await asyncio.Event().wait()

        async def start():
            sm = SM()
            await sm.activate_initial_state()
            await asyncio.sleep(0)
            return sm

        async def leave():
            await sm.send("leave")

        loop = asyncio.new_event_loop()
        sm = loop.run_until_complete(start())
        loop.close()
        (invocation,) = sm._engine._invoke_manager._active.values()
        invocation.task._log_destroy_pending = False

        run(leave())

        assert sm.configuration_values == {"left"}
        assert invocation.ctx.cancelled.is_set()

    def test_every_invocation_is_cancelled_when_the_machine_ends(self):
        class SM(StateChart):
            class both(State.Parallel):
                class a(State.Compound):
                    a1 = State(initial=True)
                    a2 = State(final=True)
                    finish = a1.to(a2)

                class b(State.Compound):
                    b1 = State(initial=True)
                    b2 = State(final=True)
                    finish = b1.to(b2)

            async def on_invoke_a(self):
                await asyncio.Event().wait()

            async def on_invoke_b(self):
                await asyncio.Event().wait()

        async def start():
            sm = SM()
            await sm.activate_initial_state()
            await asyncio.sleep(0)
            return sm

        async def finish():
            await sm.send("finish")

        loop = asyncio.new_event_loop()
        sm = loop.run_until_complete(start())
        loop.close()
        invocations = list(sm._engine._invoke_manager._active.values())
        for invocation in invocations:
            invocation.task._log_destroy_pending = False

        run(finish())

        assert sm.is_terminated
        assert [inv.ctx.cancelled.is_set() for inv in invocations] == [True, True]
