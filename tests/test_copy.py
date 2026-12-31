import asyncio
import copy
import logging
import pickle
from copy import deepcopy
from enum import Enum
from enum import auto

import pytest
from statemachine.states import States

from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart

logger = logging.getLogger(__name__)


def copy_pickle(obj):
    return pickle.loads(pickle.dumps(obj))


@pytest.fixture(params=[deepcopy, copy_pickle], ids=["deepcopy", "pickle"])
def copy_method(request):
    return request.param


class GameStates(str, Enum):
    GAME_START = auto()
    GAME_PLAYING = auto()
    TURN_END = auto()
    GAME_END = auto()


class GameStateMachine(StateChart):
    s = States.from_enum(GameStates, initial=GameStates.GAME_START, final=GameStates.GAME_END)

    play = s.GAME_START.to(s.GAME_PLAYING)
    stop = s.GAME_PLAYING.to(s.TURN_END)
    end_game = s.TURN_END.to(s.GAME_END)

    @end_game.cond
    def game_is_over(self) -> bool:
        return True

    advance_round = end_game | s.TURN_END.to(s.GAME_END)


class MyStateMachine(StateChart):
    created = State(initial=True)
    started = State(final=True)

    start = created.to(started)

    def __init__(self):
        super().__init__()
        self.custom = 1
        self.value = [1, 2, 3]


class MySM(StateChart):
    draft = State("Draft", initial=True, value="draft")
    published = State("Published", value="published", final=True)

    publish = draft.to(published, cond="let_me_be_visible")

    def let_me_be_visible(self):
        return True


class PreparedSM(StateChart):
    prepare = State(initial=True)
    done = State(final=True)

    finish = prepare.to(done)

    def prepare_event(self):
        return {"prepared": True}

    def on_finish(self, prepared=False):
        return prepared


class MyModel:
    def __init__(self, name: str) -> None:
        self.name = name
        self._let_me_be_visible = False

    def __repr__(self) -> str:
        return f"{type(self).__name__}@{id(self)}({self.name!r})"

    @property
    def let_me_be_visible(self):
        return self._let_me_be_visible

    @let_me_be_visible.setter
    def let_me_be_visible(self, value):
        self._let_me_be_visible = value


def test_copy(copy_method):
    sm = MySM(MyModel("main_model"))
    sm2 = copy_method(sm)

    assert sm.model is not sm2.model
    assert sm.model.name == sm2.model.name
    assert sm2.draft.is_active

    sm2.model.let_me_be_visible = True
    sm2.send("publish")
    assert sm2.published.is_active


def test_copy_with_listeners(copy_method):
    model1 = MyModel("main_model")
    sm1 = MySM(model1)

    listener_1 = MyModel("observer_1")
    listener_2 = MyModel("observer_2")
    sm1.add_listener(listener_1)
    sm1.add_listener(listener_2)

    sm2 = copy_method(sm1)

    assert sm1.model is not sm2.model
    assert len(sm1._listeners) == len(sm2._listeners)
    assert all(
        listener.name == copied_listener.name
        for listener, copied_listener in zip(
            sm1._listeners.values(), sm2._listeners.values(), strict=True
        )
    )

    sm2.model.let_me_be_visible = True
    for listener in sm2._listeners.values():
        listener.let_me_be_visible = True

    sm2.send("publish")
    assert sm2.published.is_active


def test_copy_with_enum(copy_method):
    sm = GameStateMachine()
    sm.play()
    assert GameStates.GAME_PLAYING in sm.configuration_values

    sm2 = copy_method(sm)
    assert GameStates.GAME_PLAYING in sm2.configuration_values


def test_copy_with_custom_init_and_vars(copy_method):
    sm = MyStateMachine()
    sm.start()

    sm2 = copy_method(sm)
    assert sm2.custom == 1
    assert sm2.value == [1, 2, 3]
    assert sm2.started.is_active


class AsyncTrafficLightMachine(StateChart):
    green = State(initial=True)
    yellow = State()
    red = State()

    cycle = green.to(yellow) | yellow.to(red) | red.to(green)

    async def on_enter_state(self, target):
        """Async callback to ensure the SM uses AsyncEngine."""


def test_copy_async_statemachine_before_activation(copy_method):
    """Regression test for issue #544: async SM fails after pickle/deepcopy.

    When an async SM is copied before activation, the copy must still be
    activatable because ``__setstate__`` re-enqueues the ``__initial__`` event.
    """
    sm = AsyncTrafficLightMachine()
    sm_copy = copy_method(sm)

    async def verify():
        await sm_copy.activate_initial_state()
        assert sm_copy.green.is_active
        await sm_copy.cycle()
        assert sm_copy.yellow.is_active

    asyncio.run(verify())


def test_copy_async_statemachine_after_activation(copy_method):
    """Copying an async SM that is already activated preserves its current state."""

    async def setup_and_verify():
        sm = AsyncTrafficLightMachine()
        await sm.activate_initial_state()
        await sm.cycle()
        assert sm.yellow.is_active

        sm_copy = copy_method(sm)

        await sm_copy.activate_initial_state()
        assert sm_copy.yellow.is_active
        await sm_copy.cycle()
        assert sm_copy.red.is_active

    asyncio.run(setup_and_verify())


def test_copy_with_prepare_event(copy_method):
    assert copy_method(PreparedSM()).send("finish") is True


def test_prepare_key_is_not_pickled():
    """The key holds an ``id()`` of the current process, so each process computes its own."""
    sm = PreparedSM()

    assert sm._engine._prepare_key.encode() not in pickle.dumps(sm)


class _PicklableCompoundChart(StateChart):
    class shire(State.Compound, initial=True):
        bag_end = State(initial=True)
        pub = State(final=True)
        walk = bag_end.to(pub)

    done = State(final=True)
    leave = shire.to(done)


class _PicklableHistoryChart(StateChart):
    class outer(State.Compound, initial=True):
        class inner(State.Compound, initial=True):
            a = State(initial=True)
            b = State()
            step = a.to(b) | b.to(a)

        sh = HistoryState(type="shallow")
        dh = HistoryState(type="deep")

    outside = State()
    done = State(final=True)

    leave = outer.to(outside)
    restore = outside.to(outer.dh)
    finish = outer.to(done) | outside.to(done)

    def __init__(self):
        self.entered: list[str] = []
        super().__init__()

    def on_enter_b(self):
        self.entered.append("b")


def test_copy_preserves_recorded_history_and_rebinds_state_callbacks(copy_method):
    sm = _PicklableHistoryChart()
    sm.step()
    sm.leave()
    assert "dh" in sm.history_values
    assert "sh" in sm.history_values
    # Pre-copy canonical State identity verifies BaseEngine._record_history unwraps InstanceState.
    assert all(s is _PicklableHistoryChart.states_map[s.value] for s in sm.history_values["dh"])
    assert all(s is _PicklableHistoryChart.states_map[s.value] for s in sm.history_values["sh"])
    assert sm.__getstate__()["history_values"] == {"dh": ["inner", "b"], "sh": ["inner"]}

    sm2 = copy_method(sm)
    assert [s.id for s in sm2.history_values["dh"]] == [s.id for s in sm.history_values["dh"]]
    assert [s.id for s in sm2.history_values["sh"]] == [s.id for s in sm.history_values["sh"]]
    assert all(s is _PicklableHistoryChart.states_map[s.value] for s in sm2.history_values["dh"])
    assert all(s is _PicklableHistoryChart.states_map[s.value] for s in sm2.history_values["sh"])

    sm2.restore()
    assert "b" in sm2.configuration_values
    assert sm2.outer.inner.b.is_history is False
    assert sm2.entered == ["b", "b"]


def test_copy_preserves_terminated_state_and_stopped_engine(copy_method):
    sm = _PicklableHistoryChart()
    sm.finish()
    assert sm.is_terminated is True

    sm2 = copy_method(sm)
    assert sm2.is_terminated is True
    assert sm2.done.is_active

    sm_async_stopped = AsyncTrafficLightMachine()
    sm_async_stopped._engine.stop()
    sm_async_copy = copy_method(sm_async_stopped)
    assert sm_async_copy.is_terminated is True
    assert sm_async_copy.current_state_value is None


def test_setstate_accepts_legacy_payload_without_engine_running_and_raw_state_history():
    sm = _PicklableHistoryChart()
    sm.step()
    sm.leave()
    legacy_state = sm.__getstate__()
    del legacy_state["_engine_running"]
    legacy_state["history_values"] = {
        "dh": [copy.deepcopy(_PicklableHistoryChart.states_map["b"])],
    }

    restored = object.__new__(_PicklableHistoryChart)
    restored.__setstate__(legacy_state)
    assert restored.is_terminated is False
    assert restored.history_values["dh"] == [_PicklableHistoryChart.states_map["b"]]
    assert restored.history_values["dh"][0] is _PicklableHistoryChart.states_map["b"]


class _PicklableModel:
    def __init__(self):
        self.saved_target = None


async def test_copy_template_state_used_twice_in_same_body(sm_runner):
    log: list[str] = []
    template = State(enter=lambda: log.append("entered"))

    class TwoCopies(StateChart):
        first = copy.copy(template)
        first._initial = True
        second = copy.copy(template)
        second._final = True
        go = first.to(second)

    sm = await sm_runner.start(TwoCopies)
    await sm_runner.send(sm, "go")
    assert log == ["entered", "entered"]


def test_copy_deepcopy_and_pickle_on_states_transitions_and_shells():
    model = _PicklableModel()
    sm = _PicklableCompoundChart(model=model)
    model.saved_target = _PicklableCompoundChart.shire.pub

    assert copy.copy(_PicklableCompoundChart.shire) is not None
    assert copy.deepcopy(_PicklableCompoundChart.shire) is not None
    assert copy.deepcopy(sm.shire) is not None
    assert copy.deepcopy(_PicklableCompoundChart.shire.transitions[0]) is not None
    assert copy.deepcopy(model).saved_target == _PicklableCompoundChart.shire.pub

    unpickled_state = pickle.loads(pickle.dumps(_PicklableCompoundChart.shire))
    assert unpickled_state.id == "shire"
    unpickled_model = pickle.loads(pickle.dumps(model))
    assert unpickled_model.saved_target == _PicklableCompoundChart.shire.pub

    bundle = States({"a": State(initial=True), "b": State(final=True)})
    assert copy.deepcopy(bundle).a.initial is True
    assert pickle.loads(pickle.dumps(bundle)).b.final is True

    class standalone_box(State.Compound):
        a = State(initial=True)
        b = State(final=True)
        go = a.to(b)

    copied_shell = copy.deepcopy(standalone_box)
    assert copied_shell.a.id == "a"
