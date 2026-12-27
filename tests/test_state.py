import copy
import weakref

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.orderedset import OrderedSet
from statemachine.states import States

from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


@pytest.fixture()
def sm_class():
    class SM(StateChart):
        pending = State(initial=True)
        waiting_approval = State()
        approved = State(final=True)

        start = pending.to(waiting_approval)
        approve = waiting_approval.to(approved)

    return SM


class TestState:
    def test_name_derived_from_id(self, sm_class):
        assert sm_class.pending.name == "Pending"
        assert sm_class.waiting_approval.name == "Waiting approval"
        assert sm_class.approved.name == "Approved"

    def test_state_from_instance_is_hashable(self, sm_class):
        sm = sm_class()
        states_set = {sm.pending, sm.waiting_approval, sm.approved, sm.approved}
        assert states_set == {sm.pending, sm.waiting_approval, sm.approved}

    def test_state_knows_if_its_initial(self, sm_class):
        sm = sm_class()
        assert sm.pending.initial
        assert not sm.waiting_approval.initial
        assert not sm.approved.initial

    def test_state_knows_if_its_final(self, sm_class):
        sm = sm_class()
        assert not sm.pending.final
        assert not sm.waiting_approval.final
        assert sm.approved.final


def test_ordered_set_clear():
    """OrderedSet.clear empties the set."""
    s = OrderedSet([1, 2, 3])
    s.clear()
    assert len(s) == 0


def test_ordered_set_getitem():
    """OrderedSet supports index access."""
    s = OrderedSet([10, 20, 30])
    assert s[0] == 10
    assert s[2] == 30


def test_ordered_set_getitem_negative_index():
    """OrderedSet supports negative index access like Python sequences."""
    s = OrderedSet([10, 20, 30])
    assert s[-1] == 30
    assert s[-2] == 20
    assert s[-3] == 10


def test_ordered_set_getitem_out_of_range():
    """OrderedSet raises IndexError for out-of-range index."""
    s = OrderedSet([10, 20])
    with pytest.raises(IndexError, match="index 5 out of range"):
        s[5]


def test_ordered_set_getitem_negative_out_of_range():
    """OrderedSet raises IndexError for negative out-of-range index."""
    s = OrderedSet([10, 20])
    with pytest.raises(IndexError, match=r"index -3 out of range"):
        s[-3]


def test_ordered_set_union():
    """OrderedSet.union returns new set with elements from both."""
    s1 = OrderedSet([1, 2])
    result = s1.union([3, 4], [5, 6])
    assert list(result) == [1, 2, 3, 4, 5, 6]


def test_states_getattr_unknown_name():
    """States exposes its members as attributes and rejects anything else."""
    states = States({"draft": State("Draft")})
    assert states.draft.name == "Draft"
    with pytest.raises(AttributeError, match="published not found in States"):
        _ = states.published


class TestStateIdentityAndCustomization:
    """State subclasses, custom attributes, weakrefs, root visibility, and sealed safety."""

    async def test_state_subclass_custom_attrs_and_class_body_list_membership(self, sm_runner):
        class ColoredState(State):
            pass

        class Doc(StateChart):
            draft = ColoredState(initial=True)
            draft.color = "amber"
            published = ColoredState(final=True)
            published.color = "green"

            editable = [draft]
            publish = draft.to(published, cond="is_editable")

            def is_editable(self):
                return any(s in self.editable for s in self.configuration)

        assert isinstance(Doc.draft, ColoredState)
        assert Doc.draft.color == "amber"
        assert Doc.published.color == "green"

        sm = await sm_runner.start(Doc)
        await sm_runner.send(sm, "publish")
        assert set(sm.configuration_values) == {"published"}

    def test_weakref_supported_on_state_and_transition(self):
        class Simple(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        ref_state = weakref.ref(Simple.a)
        ref_trans = weakref.ref(Simple.a.transitions[0])
        assert ref_state() is Simple.a
        assert ref_trans() is Simple.a.transitions[0]

    async def test_root_state_does_not_leak_in_public_parent_or_ancestors(self, sm_runner):
        class Simple(StateChart):
            s1 = State(initial=True)

            class outer(State.Compound):
                inner = State(initial=True)

            go = s1.to(outer) | outer.to(s1)

        assert Simple.s1.parent is None
        assert list(Simple.s1.ancestors()) == []
        assert Simple.outer.inner.parent is Simple.outer
        assert list(Simple.outer.inner.ancestors()) == [Simple.outer]

        sm = await sm_runner.start(Simple)
        assert sm.s1.parent is None
        assert list(sm.s1.ancestors()) == []
        assert sm.outer.inner.parent is sm.outer
        assert list(sm.outer.inner.ancestors()) == [sm.outer]

    def test_to_and_from_on_sealed_state_outside_class_body_do_not_mutate_source(self):
        class Sealed(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        before = len(Sealed.a.transitions)
        tl1 = Sealed.a.to(Sealed.b)
        tl2 = Sealed.b.from_(Sealed.a)
        assert len(tl1) == 1
        assert len(tl2) == 1
        assert len(Sealed.a.transitions) == before

    def test_redeclaring_compiled_state_from_another_machine_rejected(self):
        class MachineA(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        with pytest.raises(InvalidDefinition, match="already-compiled state"):

            class MachineB(StateChart):
                x = MachineA.a
                y = MachineA.b
                go = x.to(y)

    def test_copy_on_history_instance_state_nested_shell_and_slotted_state_subclass(self):
        class SlottedState(State):
            __slots__ = ("metadata", "unset_slot", "related")

            def __init__(self, *args, metadata=None, related=None, **kwargs):
                super().__init__(*args, **kwargs)
                self.metadata = metadata
                self.related = related

        class SubSlottedState(SlottedState):
            __slots__ = ("metadata",)

        class SingleSlotState(State):
            __slots__ = "tag"

            def __init__(self, *args, tag=None, **kwargs):
                super().__init__(*args, **kwargs)
                self.tag = tag

        # copy.copy on HistoryState preserves `type`
        h = HistoryState(type="deep")
        h_copy = copy.copy(h)
        assert h_copy.type == h.type
        assert h_copy._token != h._token

        # copy.copy on slotted State subclasses preserves custom slots and skips unset slots
        s_single = SingleSlotState(final=True, tag="end")
        s_slotted = SubSlottedState(initial=True, metadata="v1", related=s_single)
        s_copy = copy.copy(s_slotted)
        assert s_copy.metadata == "v1"
        assert not hasattr(s_copy, "unset_slot")

        assert copy.copy(s_single).tag == "end"

        class Chart(StateChart):
            start = s_slotted
            finish = s_single
            go = start.to(finish)

        assert Chart.start.metadata == "v1"
        assert Chart.finish.tag == "end"

        # copy.copy on InstanceState and standalone _NestedStateShell
        sm = Chart()
        ist_copy = copy.copy(sm.start)
        assert ist_copy == Chart.start
        assert ist_copy.is_active is True

        class StandaloneBox(State.Compound):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        shell_copy = copy.copy(StandaloneBox)
        assert shell_copy._blueprint is StandaloneBox._blueprint
        assert shell_copy._token != StandaloneBox._token
        assert [s.id for s in shell_copy.states] == ["a", "b"]
