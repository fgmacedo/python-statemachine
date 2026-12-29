"""Normative specification for inheritance isolation and state-blueprint reuse.

Covers #733 (subclass transitions must not mutate inherited states), decorator isolation,
bare transitions on inherited states, ``from_.any()`` scoping across inheritance, and
reusing ``State.Compound`` definitions across multiple statecharts.
"""

from typing import Any

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.io import create_machine_class_from_definition

from statemachine import Event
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

    async def test_diamond_inheritance_does_not_duplicate_transitions_or_crash_history(
        self, sm_runner
    ):
        class HA(StateChart):
            s1 = State(initial=True)
            s2 = State()
            h = HistoryState()
            default = h.to(s1)
            go = s1.to(s2)
            back = s2.to(h)

        class HB(HA):
            pass

        class HC(HA):
            pass

        class HD(HB, HC):
            pass

        assert len(HD.s1.transitions) == 1
        assert len(HD.s2.transitions) == 1
        sm = await sm_runner.start(HD)
        await sm_runner.send(sm, "go")
        await sm_runner.send(sm, "back")
        assert set(sm.configuration_values) == {"s1"}

    def test_redeclaring_inherited_state_or_history_raises_explicit_error(self):
        class Base(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            h = HistoryState()
            default = h.to(s1)
            go = s1.to(s2)

        with pytest.raises(InvalidDefinition, match="already inherited from 'Base'"):

            class ChildState(Base):
                s2 = State("Finished", value="finished", final=True)

        with pytest.raises(InvalidDefinition, match="already inherited from 'Base'"):

            class ChildHistory(Base):
                h = HistoryState()

        with pytest.raises(InvalidDefinition, match="already inherited from 'Base'"):

            class ChildStateAsHistory(Base):
                s2 = HistoryState()

        with pytest.raises(InvalidDefinition, match="already inherited from 'Base'"):

            class ChildHistoryAsState(Base):
                h = State(final=True)

    async def test_decorator_on_inherited_event_in_subclass_without_mutating_base(self, sm_runner):
        log: list[str] = []

        class Base(StateChart):
            pending = State(initial=True)
            done = State(final=True)
            finish = pending.to(done)
            empty_ev = Event()

        class Sub(Base):
            @Base.finish.on
            def extra(self):
                log.append("sub.extra")

        sm_base = await sm_runner.start(Base)
        await sm_runner.send(sm_base, "finish")
        assert log == []

        sm_sub = await sm_runner.start(Sub)
        await sm_runner.send(sm_sub, "finish")
        assert log == ["sub.extra"]

        with pytest.raises(InvalidDefinition, match="with no transitions"):

            class BadSub(Base):
                @Base.empty_ev.on
                def unused(self):
                    pass

    async def test_decorator_only_intermediate_subclass_propagates_to_grandchild(self, sm_runner):
        log: list[str] = []

        class Base(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        class Mid(Base):
            @Base.b.enter
            def mid_enter(self):
                log.append("mid_enter")

            @Base.go.on
            def mid_on(self):
                log.append("mid_on")

        class Leaf(Mid):
            pass

        sm_base = await sm_runner.start(Base)
        await sm_runner.send(sm_base, "go")
        assert log == []

        sm_leaf = await sm_runner.start(Leaf)
        await sm_runner.send(sm_leaf, "go")
        assert log == ["mid_on", "mid_enter"]

    async def test_spec_list_grouper_add_on_sealed_state_in_subclass(self, sm_runner):
        log: list[str] = []

        class Base(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        class Sub(Base):
            Base.b.enter.add(None)
            Base.b.enter.add("on_sub_b")

            def on_sub_b(self):
                log.append("sub_b")

        sm_base = await sm_runner.start(Base)
        await sm_runner.send(sm_base, "go")
        assert log == []

        sm_sub = await sm_runner.start(Sub)
        await sm_runner.send(sm_sub, "go")
        assert log == ["sub_b"]

        with pytest.raises(InvalidDefinition, match="sealed state outside a class body"):
            Base.b.enter.add("late")

    async def test_string_callbacks_on_inherited_state_and_compiled_event(self, sm_runner):
        class BaseCB(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        class SubStrCB(BaseCB):
            log: list[str] = []
            BaseCB.b.enter("record")

            def record(self):
                self.log.append("hit")

        sm_cb = await sm_runner.start(SubStrCB)
        await sm_runner.send(sm_cb, "go")
        assert sm_cb.log == ["hit"]

        class SubEventStrCB(BaseCB):
            log: list[str] = []
            BaseCB.go.on("record_ev")

            def record_ev(self):
                self.log.append("ev_hit")

        sm_ev = await sm_runner.start(SubEventStrCB)
        await sm_runner.send(sm_ev, "go")
        assert sm_ev.log == ["ev_hit"]

    def test_subclass_nested_compound_method_collision_and_shared_helper_dedup(self):
        class Base(StateChart):
            class s1(State.Compound, initial=True):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b, on="helper")

                def helper(self):
                    return "base_s1"

        class Child(Base):
            class s2(State.Compound):
                c = State(initial=True)
                d = State(final=True)
                go2 = c.to(d, on="helper")

                def helper(self):
                    return "child_s2"

            switch = Base.s1.to(s2)

        assert Child().send("go") == "base_s1"
        sm_child = Child()
        sm_child.send("switch")
        assert sm_child.send("go2") == "child_s2"

        class BaseDec(StateChart):
            class s1(State.Compound, initial=True):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b)

                @go.on
                def tick(self):
                    return "base"

        class ChildDec(BaseDec):
            class s2(State.Compound):
                c = State(initial=True)
                d = State(final=True)
                go2 = c.to(d)

                @go2.on
                def tick(self):
                    return "child"

            switch = BaseDec.s1.to(s2)

        sm = ChildDec()
        assert sm.send("go") == "base"

        def _shared_fn(self):
            return "ok"

        class BaseSharedHelper(StateChart):
            class c1(State.Compound, initial=True):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b, on="shared_helper")
                shared_helper = _shared_fn

            class c2(State.Compound):
                x = State(initial=True)
                y = State(final=True)
                go2 = x.to(y, on="shared_helper")
                shared_helper = _shared_fn

            switch = c1.to(c2)

        class ChildSharedHelper(BaseSharedHelper):
            pass

        assert ChildSharedHelper().send("go") == "ok"

    async def test_plain_python_mixin_and_shared_module_states(self, sm_runner):
        class CancelMixin:
            cancelled = State(final=True)
            cancel = cancelled.from_.any()

        class Order(CancelMixin, StateChart):
            draft = State(initial=True)
            paid = State(final=True)
            pay = draft.to(paid)

        sm = await sm_runner.start(Order)
        await sm_runner.send(sm, "cancel")
        assert set(sm.configuration_values) == {"cancelled"}

        class SelfLoopMixin:
            a = State(initial=True)
            b = State(final=True)
            stay = a.to.itself()
            go = a.to(b)

        class Sub1(SelfLoopMixin, StateChart):
            pass

        class Sub2(SelfLoopMixin, StateChart):
            pass

        sm1 = await sm_runner.start(Sub1)
        await sm_runner.send(sm1, "stay")
        assert set(sm1.configuration_values) == {"a"}
        await sm_runner.send(sm1, "go")
        assert set(sm1.configuration_values) == {"b"}

        sm2 = await sm_runner.start(Sub2)
        await sm_runner.send(sm2, "go")
        assert set(sm2.configuration_values) == {"b"}

        s_init = State(initial=True)
        s_end = State(final=True)

        class M1(StateChart):
            start = s_init
            end = s_end
            go = start.to(end)

        class M2(StateChart):
            start = s_init
            end = s_end
            jump = start.to(end)

        assert [e.id for e in M1.events] == ["go"]
        assert [e.id for e in M2.events] == ["jump"]

    async def test_inherited_protected_name_and_io_compound_subclass(self, sm_runner):
        class BaseProtected(StateChart):
            model = State(initial=True)
            done = State(final=True)
            send = Event(model.to(done), id="go")

        class SubProtected(BaseProtected):
            pass

        sm = await sm_runner.start(SubProtected)
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"done"}

        IOBase = create_machine_class_from_definition(
            "IOCompoundBase",
            states={
                "outer": {
                    "initial": True,
                    "states": {
                        "x": {"initial": True, "on": {"step": [{"target": "y"}]}},
                        "y": {},
                    },
                    "history": {"h": {"type": "shallow"}},
                    "on": {"leave": [{"target": "end"}]},
                },
                "end": {"final": True},
            },
            validate_trap_states=False,
        )

        class PyChildOfIO(IOBase):
            pass

        sm_io = await sm_runner.start(PyChildOfIO)
        await sm_runner.send(sm_io, "leave")
        assert set(sm_io.configuration_values) == {"end"}

    async def test_plain_mixin_decorated_event_nested_override_and_from_any_scoping(
        self, sm_runner
    ):
        # 1. Decorator-only event in a plain mixin is picked up.
        class Base(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        class EventMixin:
            @Base.a.to(Base.b)
            def alt_go(self):
                return "from_mixin"

        class WithEventMixin(EventMixin, Base):
            pass

        sm = await sm_runner.start(WithEventMixin)
        assert await sm_runner.send(sm, "alt_go") == "from_mixin"

        # 2. Subclass overriding a method defined inside a plain mixin's compound state.
        class NestedMixin:
            class box(State.Compound, initial=True):
                x = State(initial=True)
                y = State(final=True)
                step = x.to(y, on="helper")

                def helper(self):
                    return "mixin"

        class BaseWithNestedMixin(NestedMixin, StateChart):
            pass

        class SubOverride(BaseWithNestedMixin):
            def helper(self):
                return "override"

        sm_ov = await sm_runner.start(SubOverride)
        assert await sm_runner.send(sm_ov, "step") == "override"

        # 3. Mixin `from_.any()` covers states of its host class and bases, without leaking down.
        class OrderBase(StateChart):
            pending = State(initial=True)
            paid = State(final=True)
            pay = pending.to(paid)

        class CancelMixin:
            cancelled = State(final=True)
            cancel = cancelled.from_.any()

        class CancellableOrder(OrderBase, CancelMixin):
            shipped = State()
            ship = OrderBase.pending.to(shipped)
            deliver = shipped.to(OrderBase.paid)

        assert "cancel" in _state_events(CancellableOrder.pending)
        assert "cancel" in _state_events(CancellableOrder.shipped)

        class ChildOfCancellable(CancellableOrder):
            archived = State()
            archive = CancellableOrder.shipped.to(archived)
            finish_archive = archived.to(OrderBase.paid)

        assert "cancel" not in _state_events(ChildOfCancellable.archived)
