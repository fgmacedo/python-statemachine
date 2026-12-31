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
