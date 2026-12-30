import asyncio
import weakref

import pytest
from statemachine.io import create_machine_class_from_definition

from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import UMLStateMachine

# ---------------------------------------------------------------------------
# Machines under test
# ---------------------------------------------------------------------------


# 1. Flat machine with model, guards, and listener callbacks (v1-style)
class OrderControl(StateChart):
    allow_event_without_transition = False
    catch_errors_as_events = False

    waiting_for_payment = State(initial=True)
    processing = State()
    shipping = State()
    completed = State(final=True)

    add_to_order = waiting_for_payment.to(waiting_for_payment)
    receive_payment = waiting_for_payment.to(
        processing, cond="payments_enough"
    ) | waiting_for_payment.to(waiting_for_payment, unless="payments_enough")
    process_order = processing.to(shipping, cond="payment_received")
    ship_order = shipping.to(completed)


class Order:
    def __init__(self):
        self.order_total = 0
        self.payments = []
        self.payment_received = False
        self.state_machine = OrderControl(model=weakref.proxy(self))

    def payments_enough(self, amount):
        return sum(self.payments) + amount >= self.order_total

    def before_add_to_order(self, amount):
        self.order_total += amount
        return self.order_total

    def on_receive_payment(self, amount):
        self.payments.append(amount)
        return self.payments

    def after_receive_payment(self):
        self.payment_received = True


# 2. Compound (nested) states
class CompoundSC(StateChart):
    class active(State.Compound, name="Active"):
        idle = State(initial=True)
        working = State()
        begin = idle.to(working)

    off = State(initial=True)
    done = State(final=True)

    turn_on = off.to(active)
    turn_off = active.to(done)


# 3. Parallel regions
class ParallelSC(StateChart):
    class both(State.Parallel, name="Both"):
        class left(State.Compound, name="Left"):
            l1 = State(initial=True)
            l2 = State()
            go_l = l1.to(l2)
            back_l = l2.to(l1)

        class right(State.Compound, name="Right"):
            r1 = State(initial=True)
            r2 = State()
            go_r = r1.to(r2)
            back_r = r2.to(r1)

    start = State(initial=True)
    enter = start.to(both)


# 4. Guards with boolean expressions
class GuardedSC(StateChart):
    s1 = State(initial=True)
    s2 = State()
    s3 = State(final=True)

    def check_a(self):
        return True

    def check_b(self):
        return False

    go = s1.to(s2, cond="check_a") | s1.to(s3, cond="check_b")
    back = s2.to(s1)


# 5. History states (shallow)
class HistoryShallowSC(StateChart):
    class process(State.Compound, name="Process"):
        step1 = State(initial=True)
        step2 = State()
        advance = step1.to(step2)
        h = HistoryState()

    paused = State(initial=True)

    pause = process.to(paused)
    resume = paused.to(process.h)
    begin = paused.to(process)


# 6. Deep history with nested compound states
class DeepHistorySC(StateChart):
    class outer(State.Compound, name="Outer"):
        class inner(State.Compound, name="Inner"):
            a = State(initial=True)
            b = State()
            go = a.to(b)
            back = b.to(a)

        start = State(initial=True)
        enter_inner = start.to(inner)
        h = HistoryState(type="deep")

    away = State(initial=True)

    dive = away.to(outer)
    leave = outer.to(away)
    restore = away.to(outer.h)


# 7. Many-transition stress machine (wide, not deep)
class ManyTransitionsSC(StateChart):
    s1 = State(initial=True)
    s2 = State()
    s3 = State()
    s4 = State()
    s5 = State()

    go_12 = s1.to(s2)
    go_23 = s2.to(s3)
    go_34 = s3.to(s4)
    go_45 = s4.to(s5)
    go_51 = s5.to(s1)
    reset = s2.to(s1) | s3.to(s1) | s4.to(s1) | s5.to(s1)


class DIPayloadSC(StateChart):
    idle = State(initial=True)
    charged = State()

    charge = idle.to(charged, cond="can_charge", on="apply_charge") | charged.to(
        idle, cond="can_charge", on="apply_charge"
    )

    def can_charge(self, amount, state):
        return amount > 0 and state is not None

    def apply_charge(self, amount, source, target, currency="BRL"):
        return (amount, source.id, target.id, currency)


class EventlessChainSC(StateChart):
    s0 = State(initial=True)
    s1 = State()
    s2 = State()
    s3 = State()

    trigger = s0.to(s1)
    s1.to(s2, cond="ready")
    s2.to(s3, cond="ready")
    reset = s3.to(s0)

    def ready(self):
        return True


class UMLWorkflowSC(UMLStateMachine):
    class active(State.Compound, initial=True):
        draft = State(initial=True)
        review = State()
        advance = draft.to(review) | review.to(draft)

    complete = active.review.to(active)
    archived = State()
    archive = active.to(archived)
    reopen = archived.to(active)


class UMLOrthogonalSC(UMLStateMachine):
    class processing(State.Parallel, initial=True):
        class payment(State.Compound):
            p_wait = State(initial=True)
            p_ok = State()
            pay_step = p_wait.to(p_ok) | p_ok.to(p_wait)

        class fulfillment(State.Compound):
            f_wait = State(initial=True)
            f_ok = State()
            pack_step = f_wait.to(f_ok) | f_ok.to(f_wait)


class AsyncWorkflowSC(StateChart):
    idle = State(initial=True)
    busy = State()

    toggle = idle.to(busy) | busy.to(idle)

    async def on_toggle(self):
        return True


class AsyncDIPayloadSC(StateChart):
    idle = State(initial=True)
    busy = State()

    dispatch = idle.to(busy, cond="is_allowed", on="process") | busy.to(
        idle, cond="is_allowed", on="process"
    )

    def is_allowed(self, amount, state):
        return amount > 0 and state is not None

    async def process(self, amount, source, target, currency="BRL"):
        return (amount, source.id, target.id, currency)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def create_order():
    order = Order()
    assert order.state_machine.waiting_for_payment.is_active


def add_to_order(sm, amount):
    sm.add_to_order(amount)


# ---------------------------------------------------------------------------
# Benchmark: instance creation
# ---------------------------------------------------------------------------


@pytest.mark.slow()
class TestSetupPerformance:
    """Benchmark the cost of creating and activating state machine instances."""

    def test_flat_machine(self, benchmark):
        benchmark.pedantic(create_order, rounds=10, iterations=1000)

    def test_compound_machine(self, benchmark):
        benchmark.pedantic(lambda: CompoundSC(), rounds=10, iterations=1000)

    def test_parallel_machine(self, benchmark):
        benchmark.pedantic(lambda: ParallelSC(), rounds=10, iterations=1000)

    def test_guarded_machine(self, benchmark):
        benchmark.pedantic(lambda: GuardedSC(), rounds=10, iterations=1000)

    def test_history_machine(self, benchmark):
        benchmark.pedantic(lambda: HistoryShallowSC(), rounds=10, iterations=1000)

    def test_deep_history_machine(self, benchmark):
        benchmark.pedantic(lambda: DeepHistorySC(), rounds=10, iterations=1000)


# ---------------------------------------------------------------------------
# Benchmark: event throughput
# ---------------------------------------------------------------------------


@pytest.mark.slow()
class TestEventPerformance:
    """Benchmark event processing (self-transitions and state changes)."""

    def test_flat_self_transition(self, benchmark):
        """Self-transition on a flat machine with model/listener."""
        order = Order()
        sm = order.state_machine
        benchmark.pedantic(add_to_order, args=(sm, 1), rounds=10, iterations=1000)

    def test_compound_enter_exit(self, benchmark):
        """Enter and exit a compound state repeatedly."""

        def cycle():
            sm = CompoundSC()
            sm.turn_on()
            sm.begin()
            sm.turn_off()

        benchmark.pedantic(cycle, rounds=10, iterations=500)

    def test_parallel_region_events(self, benchmark):
        """Send events within parallel regions."""
        sm = ParallelSC()
        sm.enter()

        def cycle():
            sm.go_l()
            sm.go_r()
            sm.back_l()
            sm.back_r()

        benchmark.pedantic(cycle, rounds=10, iterations=500)

    def test_guarded_transitions(self, benchmark):
        """Guard evaluation + transition selection."""
        sm = GuardedSC()

        def cycle():
            sm.go()
            sm.back()

        benchmark.pedantic(cycle, rounds=10, iterations=1000)

    def test_history_pause_resume(self, benchmark):
        """Shallow history: pause and resume compound state."""
        sm = HistoryShallowSC()
        sm.begin()
        sm.advance()

        def cycle():
            sm.pause()
            sm.resume()

        benchmark.pedantic(cycle, rounds=10, iterations=500)

    def test_deep_history_cycle(self, benchmark):
        """Deep history: leave and restore nested compound state."""
        sm = DeepHistorySC()
        sm.dive()
        sm.enter_inner()
        sm.go()

        def cycle():
            sm.leave()
            sm.restore()

        benchmark.pedantic(cycle, rounds=10, iterations=500)

    def test_many_transitions_full_cycle(self, benchmark):
        """Traverse a 5-state ring (s1→s2→s3→s4→s5→s1)."""
        sm = ManyTransitionsSC()

        def cycle():
            sm.go_12()
            sm.go_23()
            sm.go_34()
            sm.go_45()
            sm.go_51()

        benchmark.pedantic(cycle, rounds=10, iterations=500)

    def test_many_transitions_reset(self, benchmark):
        """Composite event (|) selecting among multiple source states."""
        sm = ManyTransitionsSC()

        def cycle():
            sm.go_12()
            sm.go_23()
            sm.go_34()
            sm.reset()

        benchmark.pedantic(cycle, rounds=10, iterations=500)

    def test_di_payload_cycle(self, benchmark):
        """Dependency-injected guard and action with positional and keyword payloads."""
        sm = DIPayloadSC()

        def cycle():
            sm.charge(50, currency="USD")
            sm.charge(50, currency="BRL")

        benchmark.pedantic(cycle, rounds=10, iterations=500)

    def test_eventless_chain(self, benchmark):
        """Automatic eventless macrostep chain with guard evaluation."""
        sm = EventlessChainSC()

        def cycle():
            sm.trigger()
            sm.reset()

        benchmark.pedantic(cycle, rounds=10, iterations=250)


# ---------------------------------------------------------------------------
# Benchmark: class creation, inheritance, and IO factory
# ---------------------------------------------------------------------------


def _make_small_class():
    class TrafficLightBench(StateChart):
        green = State(initial=True)
        yellow = State()
        red = State()
        cycle = green.to(yellow) | yellow.to(red) | red.to(green)

    return TrafficLightBench


def _make_compound_parallel_class():
    class JourneyBench(StateChart):
        class shire(State.Compound, initial=True):
            bag_end = State(initial=True)
            pub = State()
            h = HistoryState()
            h.to(bag_end)
            walk = bag_end.to(pub) | pub.to(bag_end)

            def on_enter_pub(self):
                pass

        class war(State.Parallel):
            class north(State.Compound):
                idle = State(initial=True)
                done = State(final=True)
                win_n = idle.to(done)

            class south(State.Compound):
                idle2 = State(initial=True)
                done2 = State(final=True)
                win_s = idle2.to(done2)

        depart = shire.to(war)
        return_home = war.to(shire.h)

    return JourneyBench


def _make_200_states_class():
    states = [State(initial=True), *(State() for _ in range(1, 200))]
    ns: dict[str, object] = {f"s{i}": st for i, st in enumerate(states)}
    for i in range(199):
        ns[f"go_{i}"] = states[i].to(states[i + 1])
    ns["loop"] = states[199].to(states[0])
    return type("BigChartBench", (StateChart,), ns)


_SmallBenchBase = _make_small_class()
_BigBenchBase = _make_200_states_class()


def _make_small_subclass():
    class SmallSubBench(_SmallBenchBase):
        pass

    return SmallSubBench


def _make_200_states_subclass():
    class BigSubBench(_BigBenchBase):
        pass

    return BigSubBench


def _make_io_dict_class():
    return create_machine_class_from_definition(
        "IOTrafficBench",
        states={
            "green": {"initial": True, "on": {"cycle": [{"target": "yellow"}]}},
            "yellow": {"on": {"cycle": [{"target": "red"}]}},
            "red": {"on": {"cycle": [{"target": "green"}]}},
        },
    )


@pytest.mark.slow()
class TestClassCreationPerformance:
    """Benchmark statechart class definition, subclassing, and dict IO compilation."""

    def test_class_3_states(self, benchmark):
        benchmark.pedantic(_make_small_class, rounds=10, iterations=200)

    def test_class_compound_parallel(self, benchmark):
        benchmark.pedantic(_make_compound_parallel_class, rounds=10, iterations=100)

    def test_class_200_states(self, benchmark):
        benchmark.pedantic(_make_200_states_class, rounds=10, iterations=10)

    def test_subclass_3_states(self, benchmark):
        benchmark.pedantic(_make_small_subclass, rounds=10, iterations=200)

    def test_subclass_200_states(self, benchmark):
        benchmark.pedantic(_make_200_states_subclass, rounds=10, iterations=10)

    def test_io_dict_3_states(self, benchmark):
        benchmark.pedantic(_make_io_dict_class, rounds=10, iterations=200)

    def test_uml_class_compound(self, benchmark):
        def make_uml_class():
            class UMLBench(UMLStateMachine):
                class phase(State.Compound, initial=True):
                    step_a = State(initial=True)
                    step_b = State()
                    advance = step_a.to(step_b)

                finish = phase.step_b.to(phase)
                done = State(final=True)
                close = phase.to(done)

            return UMLBench

        benchmark.pedantic(make_uml_class, rounds=10, iterations=100)


@pytest.mark.slow()
class TestUMLPerformance:
    """Benchmark UMLStateMachine setup, enclosing-target completion, and orthogonal regions."""

    def test_uml_setup(self, benchmark):
        benchmark.pedantic(UMLWorkflowSC, rounds=10, iterations=500)

    def test_uml_enclosing_completion(self, benchmark):
        sm = UMLWorkflowSC()

        def cycle():
            sm.advance()
            sm.complete()
            sm.archive()
            sm.reopen()

        benchmark.pedantic(cycle, rounds=10, iterations=250)

    def test_uml_orthogonal_regions(self, benchmark):
        sm = UMLOrthogonalSC()

        def cycle():
            sm.pay_step()
            sm.pack_step()
            sm.pay_step()
            sm.pack_step()

        benchmark.pedantic(cycle, rounds=10, iterations=250)


@pytest.mark.slow()
class TestAsyncPerformance:
    """Benchmark native AsyncEngine transitions with and without dependency-injected payloads."""

    def test_async_flat_cycle(self, benchmark):
        loop = asyncio.new_event_loop()
        try:

            async def setup() -> AsyncWorkflowSC:
                instance = AsyncWorkflowSC()
                await instance.activate_initial_state()
                return instance

            sm = loop.run_until_complete(setup())

            async def batch():
                for _ in range(50):
                    await sm.toggle()
                    await sm.toggle()

            benchmark.pedantic(lambda: loop.run_until_complete(batch()), rounds=10, iterations=1)
        finally:
            loop.close()

    def test_async_di_payload_cycle(self, benchmark):
        loop = asyncio.new_event_loop()
        try:

            async def setup() -> AsyncDIPayloadSC:
                instance = AsyncDIPayloadSC()
                await instance.activate_initial_state()
                return instance

            sm = loop.run_until_complete(setup())

            async def batch():
                for _ in range(50):
                    await sm.dispatch(25, currency="USD")
                    await sm.dispatch(25, currency="BRL")

            benchmark.pedantic(lambda: loop.run_until_complete(batch()), rounds=10, iterations=1)
        finally:
            loop.close()
