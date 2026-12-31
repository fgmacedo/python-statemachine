"""Regions are entered in document order and exited in the reverse order."""

import pytest

from statemachine import State
from statemachine import StateChart
from statemachine import UMLStateMachine


class NestedRegions(StateChart):
    off = State(initial=True)

    class p(State.Parallel):
        class a(State.Compound):
            class a1(State.Compound, initial=True):
                a11 = State(initial=True)

        class b(State.Compound):
            b1 = State(initial=True)

    last = State()

    enter = off.to(p)
    leave = p.to(last)
    reset = last.to(off)

    def __init__(self, **kwargs):
        self.trace: list[str] = []
        super().__init__(**kwargs)

    def on_enter_state(self, state):
        self.trace.append(f"enter {state.id}")

    def on_exit_state(self, state):
        self.trace.append(f"exit {state.id}")


class UMLNestedRegions(NestedRegions, UMLStateMachine):
    pass


def test_document_order_follows_the_declaration_depth_first():
    states = sorted(NestedRegions.states_map.values(), key=lambda state: state.document_order)

    assert [state.id for state in states] == ["off", "p", "a", "a1", "a11", "b", "b1", "last"]
    assert len({state.document_order for state in states}) == len(states)


@pytest.mark.parametrize("cls", [NestedRegions, UMLNestedRegions])
async def test_a_region_is_entered_and_exited_as_a_block(sm_runner, cls):
    sm = await sm_runner.start(cls)
    sm.trace.clear()

    await sm_runner.send(sm, "enter")
    entered = ["p", "a", "a1", "a11", "b", "b1"]
    assert sm.trace == ["exit off", *(f"enter {state_id}" for state_id in entered)]
    assert list(sm.configuration_values) == entered

    sm.trace.clear()
    await sm_runner.send(sm, "leave")
    assert sm.trace == [*(f"exit {state_id}" for state_id in reversed(entered)), "enter last"]


async def test_conflict_right_after_entry_is_won_by_the_region_declared_first(sm_runner):
    class Conflict(StateChart):
        class p(State.Parallel, initial=True):
            class a(State.Compound):
                class a1(State.Compound, initial=True):
                    class a2(State.Compound, initial=True):
                        a3 = State(initial=True)

            class b(State.Compound):
                b1 = State(initial=True)

        from_a = State(final=True)
        from_b = State(final=True)

        go = p.a.a1.a2.a3.to(from_a) | p.b.b1.to(from_b)

    sm = await sm_runner.start(Conflict)

    await sm_runner.send(sm, "go")

    assert list(sm.configuration_values) == ["from_a"]


class MovedRegions(StateChart):
    """Moving region ``a`` puts its active state after the one of ``b`` in the configuration."""

    class p(State.Parallel, initial=True):
        class a(State.Compound):
            a1 = State(initial=True)
            a2 = State()
            move_a = a1.to(a2)

        class b(State.Compound):
            b1 = State(initial=True)
            b2 = State()
            move_b = b1.to(b2)

    from_a = State(final=True)
    from_b = State(final=True)

    leave = p.a.a2.to(from_a) | p.b.b1.to(from_b)
    stay = p.a.a2.to.itself(on="record", cond="check") | p.b.b1.to.itself(
        on="record", cond="check"
    )

    def __init__(self, **kwargs):
        self.trace: list[str] = []
        super().__init__(**kwargs)

    def check(self, source):
        self.trace.append(f"check {source.id}")
        return True

    def record(self, source):
        self.trace.append(f"on {source.id}")


class UMLMovedRegions(MovedRegions, UMLStateMachine):
    pass


@pytest.mark.parametrize("cls", [MovedRegions, UMLMovedRegions])
class TestAfterARegionMoves:
    async def test_conflict_is_won_by_the_region_declared_first(self, sm_runner, cls):
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "move_a")

        await sm_runner.send(sm, "leave")

        assert list(sm.configuration_values) == ["from_a"]

    async def test_guards_and_actions_follow_the_document_order(self, sm_runner, cls):
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "move_a")

        await sm_runner.send(sm, "stay")

        assert sm.trace == ["check a2", "check b1", "on a2", "on b1"]


async def test_eventless_conflict_is_won_by_the_region_declared_first(sm_runner):
    class Eventless(StateChart):
        ready = False

        class p(State.Parallel, initial=True):
            class a(State.Compound):
                a1 = State(initial=True)
                a2 = State()
                move_a = a1.to(a2)

            class b(State.Compound):
                b1 = State(initial=True)
                prepare = b1.to.itself(internal=True, on="set_ready")

        from_a = State(final=True)
        from_b = State(final=True)

        p.a.a2.to(from_a, cond="ready")
        p.b.b1.to(from_b, cond="ready")

        def set_ready(self):
            self.ready = True

    sm = await sm_runner.start(Eventless)
    await sm_runner.send(sm, "move_a")

    await sm_runner.send(sm, "prepare")

    assert list(sm.configuration_values) == ["from_a"]


async def test_a_nested_state_still_wins_over_its_ancestor(sm_runner):
    class Nested(StateChart):
        class p(State.Parallel, initial=True):
            class a(State.Compound):
                a1 = State(initial=True)

            class b(State.Compound):
                b1 = State(initial=True)

        from_p = State(final=True)
        from_b = State(final=True)

        go = p.to(from_p) | p.b.b1.to(from_b)

    sm = await sm_runner.start(Nested)

    await sm_runner.send(sm, "go")

    assert list(sm.configuration_values) == ["from_b"]
