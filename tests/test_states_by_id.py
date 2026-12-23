import copy
import pickle
import warnings

import pytest
from statemachine.exceptions import NameClashWarning
from statemachine.states import States

from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


class Order(StateChart):
    class work(State.Compound):
        draft = State(initial=True)
        review = State("Under review", value=20)
        h = HistoryState()
        submit = draft.to(review)

    closed = State(final=True)
    close = work.to(closed)


with warnings.catch_warnings():
    warnings.simplefilter("ignore", NameClashWarning)

    class WithClash(StateChart):
        class outer(State.Compound):
            model = State(initial=True)

        states_map = State(final=True)  # type: ignore[assignment]
        go = outer.to(states_map)


class TestOnTheClass:
    @pytest.mark.parametrize("id", ["work", "draft", "review", "h", "closed"])
    def test_by_id_at_any_depth(self, id):
        assert Order.states[id].id == id

    def test_position_and_slice_see_the_top_level(self):
        assert Order.states[0].id == "work"
        assert Order.states[-1].id == "closed"
        assert [s.id for s in Order.states[0:]] == ["work", "closed"]
        assert len(Order.states) == 2

    def test_unknown_id(self):
        with pytest.raises(KeyError, match="nope"):
            Order.states["nope"]

    def test_states_collection_before_the_class_exists(self):
        a = State()
        assert States({"a": a})["a"] is a


class TestOnTheInstance:
    async def test_is_what_the_shortcut_gives(self, sm_runner):
        sm = await sm_runner.start(Order)
        for id in ("work", "draft", "review", "closed"):
            assert sm.states[id] is getattr(sm, id)

        await sm_runner.send(sm, "submit")
        assert sm.states["review"].is_active
        assert not sm.states["draft"].is_active

    def test_position_slice_and_iteration(self):
        sm = Order()
        assert sm.states[0] is sm.work
        assert list(sm.states) == sm.states[:] == [sm.work, sm.closed]
        assert [s.is_active for s in sm.states] == [True, False]
        assert sm.states == Order.states

    def test_two_machines_do_not_share_states(self):
        one, other = Order(), Order()
        one.send("close")
        assert one.states["closed"].is_active
        assert not other.states["closed"].is_active
        assert not Order.states["closed"].is_active

    def test_names_without_shortcut(self):
        sm = WithClash()
        assert sm.states["model"].is_active
        sm.send("go")
        assert sm.states["states_map"].is_active


class TestCopies:
    @pytest.mark.parametrize(
        "duplicate",
        [copy.copy, copy.deepcopy, lambda sm: pickle.loads(pickle.dumps(sm))],
        ids=["copy", "deepcopy", "pickle"],
    )
    def test_the_states_belong_to_the_copy(self, duplicate):
        sm = Order()
        sm.send("submit")
        other = duplicate(sm)

        assert other.states["review"].is_active
        assert other.states["review"] is other.review
        assert other.states["review"] is not sm.states["review"]

    def test_are_not_pickled(self):
        assert "states" not in Order().__getstate__()
