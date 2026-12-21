import pytest

from statemachine import Event
from statemachine import State
from statemachine import StateChart
from statemachine import exceptions


@pytest.fixture()
def BaseMachine():
    from statemachine import State
    from statemachine import StateChart

    class BaseMachine(StateChart):
        state_1 = State(initial=True)
        state_2 = State()
        trans_1_2 = state_1.to(state_2)
        trans_2_2 = state_2.to.itself(internal=True)

    return BaseMachine


@pytest.fixture()
def InheritedClass(BaseMachine):
    class InheritedClass(BaseMachine):
        pass

    return InheritedClass


@pytest.fixture()
def ExtendedClass(BaseMachine):
    from statemachine import State

    class ExtendedClass(BaseMachine):
        state_3 = State()
        trans_2_3 = BaseMachine.state_2.to(state_3)
        trans_3_3 = state_3.to.itself(internal=True)

    return ExtendedClass


@pytest.fixture()
def OverridedClass(BaseMachine):
    from statemachine import State

    class OverridedClass(BaseMachine):
        state_2 = State()

        trans_1_2 = BaseMachine.state_1.to(state_2)
        trans_2_2 = state_2.to.itself(internal=True)

    return OverridedClass


@pytest.fixture()
def OverridedTransitionClass(BaseMachine):
    from statemachine import State

    class OverridedTransitionClass(BaseMachine):
        state_3 = State()

        trans_1_2 = BaseMachine.state_1.to(state_3)
        trans_3_3 = state_3.to.itself(internal=True)

    return OverridedTransitionClass


def test_should_inherit_states_and_transitions(BaseMachine, InheritedClass):
    assert InheritedClass.states == [
        BaseMachine.state_1,
        BaseMachine.state_2,
    ]

    expected = [e.name for e in BaseMachine.events]
    actual = [e.name for e in InheritedClass.events]
    assert actual == expected


def test_should_extend_states_and_transitions(BaseMachine, ExtendedClass):
    assert ExtendedClass.states == [
        BaseMachine.state_1,
        BaseMachine.state_2,
        ExtendedClass.state_3,
    ]

    base_events = [e.name for e in BaseMachine.events]
    expected = base_events + [ExtendedClass.trans_2_3.name, ExtendedClass.trans_3_3.name]
    actual = [e.name for e in ExtendedClass.events]
    assert actual == expected


def test_should_execute_transitions(ExtendedClass):
    instance = ExtendedClass()
    instance.trans_1_2()
    instance.trans_2_3()

    assert instance.state_3.is_active


@pytest.mark.parametrize("reverse_builder", [False, True])
def test_subclass_transition_does_not_change_the_base_or_siblings(reverse_builder: bool):
    class Base(StateChart):
        pending = State(initial=True)
        approved = State(final=True)
        approve = pending.to(approved)

    class EarlierSibling(Base):
        pass

    class Reviewable(Base):
        review = Event(
            Base.pending.from_(Base.pending, internal=True)
            if reverse_builder
            else Base.pending.to.itself(internal=True)
        )

    class LaterSibling(Base):
        pass

    for chart in (Base, EarlierSibling, LaterSibling):
        machine = chart()
        assert [event.id for event in machine.events] == ["approve"]
        assert [transition.event for transition in machine.pending.transitions] == ["approve"]
        machine.approve()
        assert machine.approved.is_active

    machine = Reviewable()
    machine.review()
    assert machine.pending.is_active
    machine.approve()
    assert machine.approved.is_active


def test_extension_of_a_nested_state_preserves_the_hierarchy_and_callbacks():
    class Base(StateChart):
        class preparing(State.Compound, initial=True):
            waiting = State(initial=True)
            ready = State()
            mark_ready = waiting.to(ready)

            def on_mark_ready(self):
                self.prepared = True

        done = State(final=True)
        finish = preparing.ready.to(done)

    class WithReview(Base):
        review = Base.preparing.waiting.to.itself(internal=True)

    class WithAudit(WithReview):
        @Base.preparing.waiting.to.itself(internal=True)
        def audit(self):
            self.audited = True

    assert [item.event for item in Base.preparing.waiting.transitions] == ["mark_ready"]
    assert [item.event for item in WithReview.preparing.waiting.transitions] == [
        "mark_ready",
        "review",
    ]
    machine = WithAudit()
    machine.audit()
    assert machine.audited
    machine.review()
    machine.mark_ready()
    assert machine.prepared
    machine.finish()
    assert machine.done.is_active


@pytest.mark.parametrize("single_transition", [False, True])
def test_alias_to_an_inherited_transition_extends_only_the_subclass(single_transition: bool):
    class Base(StateChart):
        pending = State(initial=True)
        approved = State(final=True)
        approve = pending.to(approved)

    class Child(Base):
        confirm = (
            Base.pending.transitions[0] if single_transition else Event(Base.pending.transitions)
        )

    assert [transition.event for transition in Base.pending.transitions] == ["approve"]
    machine = Child()
    machine.send("confirm")
    assert machine.approved.is_active


def test_subclass_wildcard_transition_does_not_attach_to_inherited_states():
    class Base(StateChart):
        pending = State(initial=True)
        approved = State(final=True)
        approve = pending.to(approved)

    class Child(Base):
        cancelled = State(final=True)
        cancel = cancelled.from_.any()

    assert [transition.event for transition in Base.pending.transitions] == ["approve"]
    machine = Child()
    machine.cancel()
    assert machine.cancelled.is_active


def test_subclass_can_transition_from_a_new_state_to_an_inherited_state():
    class Base(StateChart):
        pending = State(initial=True)
        done = State(final=True)
        finish = pending.to(done)

    class Child(Base):
        validate_disconnected_states = False
        paused = State()
        resume = paused.to(Base.pending)

    machine = Child(start_value=Child.paused.value)
    machine.resume()
    machine.finish()
    assert machine.done.is_active


@pytest.mark.xfail(reason="State overriding is not supported")
def test_dont_support_overriden_states(OverridedClass):
    # There's no support for overriding states
    with pytest.raises(exceptions.InvalidDefinition):
        OverridedClass()


@pytest.mark.xfail(reason="Transition overriding is not supported")
def test_support_override_transitions(OverridedTransitionClass):
    instance = OverridedTransitionClass()

    instance.trans_1_2()
    assert instance.state_3.is_active
