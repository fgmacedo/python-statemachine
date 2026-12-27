"""Normative specification for inheritance isolation and state-blueprint reuse.

Covers #733 (subclass transitions must not mutate inherited states), decorator isolation,
bare transitions on inherited states, ``from_.any()`` scoping across inheritance, and
reusing ``State.Compound`` definitions across multiple statecharts.
"""

from typing import Any

from statemachine.io import create_machine_class_from_definition

from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


def _class_events(cls: Any) -> list[str]:
    return sorted(e.id for e in cls.events)


def _state_events(state: State) -> list[str]:
    return sorted(e.id for t in state.transitions for e in t.events)


class TestInheritanceIsolation:
    """Issue #733: subclasses own isolated state graphs; base and siblings stay untouched."""

    async def test_subclass_transition_does_not_mutate_base_or_siblings(self, sm_runner):
        class Base(StateChart):
            pending = State(initial=True)
            done = State(final=True)

            finish = pending.to(done)

        class SiblingBefore(Base):
            pass

        class Retryable(Base):
            retry = Base.pending.to.itself(internal=True)

        class SiblingAfter(Base):
            pass

        assert _class_events(Base) == ["finish"]
        assert _state_events(Base.pending) == ["finish"]

        assert _class_events(SiblingBefore) == ["finish"]
        assert _state_events(SiblingBefore.pending) == ["finish"]

        assert _class_events(Retryable) == ["finish", "retry"]
        assert _state_events(Retryable.pending) == ["finish", "retry"]

        assert _class_events(SiblingAfter) == ["finish"]
        assert _state_events(SiblingAfter.pending) == ["finish"]

        assert Retryable.pending is not Base.pending
        assert SiblingBefore.pending is not Base.pending

        sm = await sm_runner.start(Retryable)
        await sm_runner.send(sm, "retry")
        assert set(sm.configuration_values) == {"pending"}
        await sm_runner.send(sm, "finish")
        assert set(sm.configuration_values) == {"done"}

    async def test_bare_transition_from_inherited_state_does_not_mutate_base(self, sm_runner):
        class Base(StateChart):
            pending = State(initial=True)
            done = State(final=True)

            finish = pending.to(done)

        class AutoCancel(Base):
            cancelled = State(final=True)
            Base.pending.to(cancelled, event="abort")

        assert _class_events(Base) == ["finish"]
        assert _state_events(Base.pending) == ["finish"]
        assert _class_events(AutoCancel) == ["abort", "finish"]

        sm_base = await sm_runner.start(Base)
        await sm_runner.send(sm_base, "abort")
        assert set(sm_base.configuration_values) == {"pending"}

        sm_sub = await sm_runner.start(AutoCancel)
        await sm_runner.send(sm_sub, "abort")
        assert set(sm_sub.configuration_values) == {"cancelled"}

    async def test_decorator_on_inherited_state_does_not_mutate_base(self, sm_runner):
        log: list[str] = []

        class Base(StateChart):
            pending = State(initial=True)
            done = State(final=True)

            finish = pending.to(done)

        class Logged(Base):
            @Base.done.enter
            def record_done(self):
                log.append("logged.done")

        sm_base = await sm_runner.start(Base)
        await sm_runner.send(sm_base, "finish")
        assert log == []

        sm_sub = await sm_runner.start(Logged)
        await sm_runner.send(sm_sub, "finish")
        assert log == ["logged.done"]

    async def test_from_any_in_subclass_covers_inherited_states_without_mutating_base(
        self, sm_runner
    ):
        class Base(StateChart):
            draft = State(initial=True)
            review = State()
            published = State(final=True)

            submit = draft.to(review)
            publish = review.to(published)

        class Cancellable(Base):
            cancelled = State(final=True)
            cancel = cancelled.from_.any()

        assert _class_events(Base) == ["publish", "submit"]
        assert _state_events(Base.draft) == ["submit"]
        assert _class_events(Cancellable) == ["cancel", "publish", "submit"]

        sm = await sm_runner.start(Cancellable)
        await sm_runner.send(sm, "submit")
        await sm_runner.send(sm, "cancel")
        assert set(sm.configuration_values) == {"cancelled"}

    async def test_from_any_in_base_does_not_leak_across_multiple_bases(self, sm_runner):
        class Shire(StateChart):
            validate_trap_states = False
            validate_disconnected_states = False
            bag_end = State(initial=True)

        class Mordor(StateChart):
            validate_trap_states = False
            validate_disconnected_states = False
            gate = State()
            doom = State(final=True)
            fall = doom.from_.any()

        class Both(Shire, Mordor):
            validate_trap_states = False
            validate_disconnected_states = False
            validate_final_reachability = False
            cross = Shire.bag_end.to(Mordor.gate)

        # `fall` was declared in Mordor's body, so it covers `gate` but not `bag_end`.
        assert "fall" in _state_events(Both.gate)
        assert "fall" not in _state_events(Both.bag_end)

    async def test_reusing_compound_state_across_two_statecharts(self, sm_runner):
        log: list[str] = []

        class Battle(State.Compound):
            fighting = State(initial=True)
            won = State(final=True)
            victory = fighting.to(won)

            def on_enter_won(self):
                log.append(type(self).__name__)

        class NorthWar(StateChart):
            north = Battle
            peace = State(final=True)
            done_state_north = north.to(peace)

        class SouthWar(StateChart):
            south = Battle
            peace = State(final=True)
            done_state_south = south.to(peace)

        assert [s.id for s in NorthWar.states] == ["north", "peace"]
        assert [s.id for s in SouthWar.states] == ["south", "peace"]

        sm_n = await sm_runner.start(NorthWar)
        await sm_runner.send(sm_n, "victory")
        assert set(sm_n.configuration_values) == {"peace"}

        sm_s = await sm_runner.start(SouthWar)
        await sm_runner.send(sm_s, "victory")
        assert set(sm_s.configuration_values) == {"peace"}

        assert log == ["NorthWar", "SouthWar"]

    async def test_inheriting_from_io_created_statechart(self, sm_runner):
        Base = create_machine_class_from_definition(
            "TrafficBase",
            states={
                "green": {"initial": True, "on": {"cycle": [{"target": "yellow"}]}},
                "yellow": {"on": {"cycle": [{"target": "red"}]}},
                "red": {"on": {"cycle": [{"target": "green"}]}},
            },
        )

        class EmergencyTraffic(Base):
            flashing = State(final=True)
            emergency = flashing.from_.any()

        assert _class_events(Base) == ["cycle"]
        assert _class_events(EmergencyTraffic) == ["cycle", "emergency"]

        sm = await sm_runner.start(EmergencyTraffic)
        await sm_runner.send(sm, "cycle")
        assert set(sm.configuration_values) == {"yellow"}
        await sm_runner.send(sm, "emergency")
        assert set(sm.configuration_values) == {"flashing"}

    async def test_inheriting_top_level_history_state(self, sm_runner):
        class BaseWithHistory(StateChart):
            off = State(initial=True)
            on = State()
            h = HistoryState()
            default = h.to(off)
            press = off.to(on)
            reset = on.to(h)

        class ChildWithHistory(BaseWithHistory):
            h2 = HistoryState()
            default2 = h2.to(BaseWithHistory.on)
            jump = BaseWithHistory.off.to(h2)

        sm = await sm_runner.start(ChildWithHistory)
        await sm_runner.send(sm, "jump")
        assert set(sm.configuration_values) == {"on"}
        await sm_runner.send(sm, "reset")
        assert set(sm.configuration_values) == {"off"}
