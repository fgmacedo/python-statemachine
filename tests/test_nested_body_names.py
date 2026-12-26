"""Callback names declared in nested bodies: each body has its own, and inner hides outer."""

import pickle
import warnings
from functools import partial

import pytest
from statemachine.contrib.diagram.extract import extract
from statemachine.exceptions import InvalidDefinition

from statemachine import Event
from statemachine import State
from statemachine import StateChart

pytestmark = pytest.mark.timeout(5)


class War(StateChart):
    """The same names in two regions and in the statechart, each reached a different way."""

    class war(State.Parallel):
        class quest(State.Compound):
            start = State(initial=True, exit="log")
            end = State(final=True)
            go = start.to(end, on="log", cond="ready and not late")

            def log(self):
                self.calls.append("quest")

            def ready(self):
                return True

            def late(self):
                return False

            def on_enter_state(self, target):
                self.calls.append(f"quest enters {target.id}")

            def on_go(self):
                return "quest"

        class battle(State.Compound):
            fighting = State(initial=True, exit="log")
            won = State(final=True)
            go = fighting.to(won, on="log", cond="ready")
            force = fighting.to(won)

            def log(self):
                self.calls.append("battle")

            def ready(self):
                return False

            def on_enter_state(self, target):
                self.calls.append(f"battle enters {target.id}")

            def on_go(self):
                return "battle"

    peace = State(final=True)
    treaty = war.to(peace, on="log")

    def __init__(self, *args, **kwargs):
        self.calls = []
        super().__init__(*args, **kwargs)

    def log(self):
        self.calls.append("statechart")


class TestEachBodyHasItsOwnNames:
    async def test_every_reference_finds_the_name_of_its_body(self, sm_runner):
        sm = await sm_runner.start(War)
        assert sorted(sm.calls) == [
            "battle enters battle",
            "battle enters fighting",
            "quest enters quest",
            "quest enters start",
        ]

        sm.calls.clear()
        assert await sm_runner.send(sm, "go") == [None, "quest"]
        assert sm.calls == ["quest", "quest", "quest enters end"]
        assert "fighting" in sm.configuration_values

        sm.calls.clear()
        await sm_runner.send(sm, "force")
        assert sm.calls == ["battle", "battle enters won"]

    async def test_transition_of_the_statechart_finds_the_name_of_the_statechart(self, sm_runner):
        sm = await sm_runner.start(War)
        sm.calls.clear()
        await sm_runner.send(sm, "treaty")
        assert sorted(sm.calls) == ["battle", "quest", "statechart"]

    async def test_inner_body_hides_the_enclosing_one(self, sm_runner):
        class Journey(StateChart):
            class moria(State.Compound):
                class halls(State.Compound, initial=True):
                    entrance = State(initial=True)
                    bridge = State()
                    cross = entrance.to(bridge, on="mark")
                    back = bridge.to(entrance, on="only_moria")

                    def mark(self):
                        return "halls"

                daylight = State()
                escape = halls.to(daylight, on="mark")

                def mark(self):
                    return "moria"

                def only_moria(self):
                    return "moria"

            road = State(final=True)
            leave = moria.to(road, on="mark")

            def mark(self):
                return "statechart"

            def only_moria(self):
                return "statechart"

        sm = await sm_runner.start(Journey)
        results = [await sm_runner.send(sm, e) for e in ("cross", "back", "escape", "leave")]
        assert results == ["halls", "moria", "moria", "statechart"]

    async def test_convention_of_a_state_declared_in_its_own_body(self, sm_runner):
        calls = []

        class Journey(StateChart):
            class shire(State.Compound, exit="note"):
                home = State(initial=True)

                def on_enter_shire(self):
                    calls.append("shire enters")

                def note(self):
                    calls.append("shire leaves")

            road = State(final=True)
            leave = shire.to(road)

            def on_enter_shire(self):
                calls.append("statechart")

            def note(self):
                calls.append("statechart")

        sm = await sm_runner.start(Journey)
        await sm_runner.send(sm, "leave")
        assert calls == ["shire enters", "shire leaves"]

    async def test_model_and_listeners_still_run(self, sm_runner):
        calls = []

        class Observer:
            def __init__(self, name):
                self.name = name

            def on_enter_end(self):
                calls.append(self.name)

        class Quest(StateChart):
            class quest(State.Compound):
                start = State(initial=True)
                end = State()
                go = start.to(end)

                def on_enter_end(self):
                    calls.append("body")

            def on_enter_end(self):
                calls.append("statechart")

        sm = await sm_runner.start(Quest, model=Observer("model"), listeners=[Observer("init")])
        sm.add_listener(Observer("late"))
        await sm_runner.send(sm, "go")
        assert calls == ["body", "model", "init", "late"]

    async def test_function_named_as_a_method_of_the_statechart(self, sm_runner):
        class Journey(StateChart):
            class shire(State.Compound):
                bag_end = State(initial=True)
                green_dragon = State()
                visit_pub = bag_end.to(green_dragon)

                @visit_pub.on
                def ready(self):
                    return ("shire", self.ready())

            def ready(self):
                return "statechart"

        sm = await sm_runner.start(Journey)
        assert await sm_runner.send(sm, "visit_pub") == ("shire", "statechart")

    async def test_function_used_by_a_transition_of_an_outer_state(self, sm_runner):
        outside = State(initial=True)

        class Journey(StateChart):
            road = outside

            class shire(State.Compound):
                home = State(initial=True)

                @home.from_(outside)
                def go(self):
                    return type(self).__name__

            class bree(State.Compound):
                inn = State(initial=True)
                room = State()

                @inn.to(room)
                def go(self):
                    return "bree"

            ride = shire.to(bree)

        sm = await sm_runner.start(Journey)
        assert await sm_runner.send(sm, "go") == "Journey"

    @pytest.mark.parametrize("name", ["kick", "limit"])
    async def test_name_of_an_event_or_plain_value_of_the_statechart(self, sm_runner, name):
        class Gate(StateChart):
            class gate(State.Compound):
                closed = State(initial=True)
                opened = State()
                push = closed.to(opened, on=name)

                def kick(self):
                    return "body"

                def limit(self):
                    return "body"

            broken = State(final=True)
            kick = gate.to(broken)
            limit = 0

        assert isinstance(Gate.kick, Event)
        assert Gate.limit == 0
        sm = await sm_runner.start(Gate)
        assert await sm_runner.send(sm, "push") == "body"
        await sm_runner.send(sm, "kick")
        assert "broken" in sm.configuration_values

    def test_name_missing_from_the_scope(self):
        class Journey(StateChart):
            class left(State.Compound):
                a = State(initial=True)

                def log(self): ...

            class right(State.Compound):
                b = State(initial=True)

                def log(self): ...

            swap = left.to(right, on="log")

        with pytest.raises(InvalidDefinition, match="Did not found name 'log'"):
            Journey()

    async def test_bound_methods_and_partials(self, sm_runner):
        class Chronicle:
            def __init__(self, text):
                self.text = text

            def tell(self):
                return self.text

        class Journey(StateChart):
            class left(State.Compound):
                a = State(initial=True)
                b = State()
                go = a.to(b, on="make")
                make = Chronicle("left").tell

            class right(State.Compound):
                c = State(initial=True)
                make = partial(Chronicle.tell, Chronicle("right"))

            swap = left.to(right)

        sm = await sm_runner.start(Journey)
        assert await sm_runner.send(sm, "go") == "left"


class TestLibraryNames:
    @pytest.mark.parametrize("name", ["send", "name", "states", "is_terminated"])
    @pytest.mark.filterwarnings("ignore::statemachine.exceptions.NameClashWarning")
    async def test_never_replaced_by_a_nested_body(self, sm_runner, name):
        def callback(self):
            return "body"

        class Journey(StateChart):
            class shire(State.Compound):
                bag_end = State(initial=True)
                green_dragon = State()
                visit_pub = bag_end.to(green_dragon, on=name)
                locals()[name] = callback

        assert vars(Journey).get(name) is not callback
        sm = await sm_runner.start(Journey)
        assert await sm_runner.send(sm, "visit_pub") == "body"

    @pytest.mark.filterwarnings("ignore::statemachine.exceptions.NameClashWarning")
    @pytest.mark.parametrize("name", ["model", "state_field", "history_values"])
    async def test_attributes_of_the_instance(self, sm_runner, name):
        class Quest(StateChart):
            class quest(State.Compound):
                start = State(initial=True)
                end = State()
                go = start.to(end, on=name)

                locals()[name] = lambda self: "body"

        class Side(Quest): ...

        sm = await sm_runner.start(Side)
        assert await sm_runner.send(sm, "go") == "body"

    @pytest.mark.parametrize("nested", [True, False])
    async def test_name_of_another_state_of_the_statechart(self, sm_runner, nested):
        class Alarms(StateChart):
            class night(State.Compound):
                if nested:
                    alarm = State(initial=True)
                else:
                    quiet = State(initial=True)

        class House(Alarms):
            class day(State.Compound):
                home = State(initial=True)
                away = State()
                go = home.to(away, on="alarm" if nested else "night")

                def alarm(self):
                    return "body"

                def night(self):
                    return "body"

            sunrise = Alarms.night.to(day)

        sm = await sm_runner.start(House)
        await sm_runner.send(sm, "sunrise")
        assert await sm_runner.send(sm, "go") == "body"


class TestNameOfASingleBody:
    """Declared in one body only, a name belongs to the whole statechart, as before."""

    @pytest.fixture()
    def Journey(self):
        class Journey(StateChart):
            class shire(State.Compound):
                bag_end = State(initial=True)
                green_dragon = State()
                visit_pub = bag_end.to(green_dragon, on="pack")

                def pack(self):
                    return "shire"

                def on_enter_state(self, target):
                    vars(self).setdefault("entered", []).append(target.id)

            road = State(final=True)
            leave = shire.to(road, on="pack")

        return Journey

    async def test_visible_to_the_whole_statechart(self, sm_runner, Journey):
        sm = await sm_runner.start(Journey)
        assert sm.pack() == "shire"
        assert await sm_runner.send(sm, "leave") == "shire"
        assert sm.entered == ["shire", "bag_end", "road"]

    async def test_replaced_on_the_class(self, sm_runner, Journey, monkeypatch):
        monkeypatch.setattr(Journey, "pack", lambda self: "patched")
        sm = await sm_runner.start(Journey)
        assert await sm_runner.send(sm, "visit_pub") == "patched"

    async def test_overridden_by_a_new_body_of_a_subclass(self, sm_runner, Journey):
        class Child(Journey):
            class bree(State.Compound):
                inn = State(initial=True)

                def pack(self):
                    return "bree"

            ride = Journey.shire.to(bree)
            rest = bree.to(Journey.road)

        sm = await sm_runner.start(Child)
        assert await sm_runner.send(sm, "visit_pub") == "bree"
        base = await sm_runner.start(Journey)
        assert await sm_runner.send(base, "visit_pub") == "shire"


class TestInheritance:
    async def test_subclass_keeps_the_names_of_each_body(self, sm_runner):
        class Campaign(War):
            def log(self):
                self.calls.append("campaign")

        for statechart, outer in [(Campaign, "campaign"), (War, "statechart")]:
            sm = await sm_runner.start(statechart)
            sm.calls.clear()
            await sm_runner.send(sm, "go")
            await sm_runner.send(sm, "treaty")
            assert sm.calls == ["quest", "quest", "quest enters end", "battle", outer]

    async def test_body_added_to_a_base_whose_bodies_share_the_name(self, sm_runner):
        calls = []

        class Base(StateChart):
            class left(State.Compound):
                a = State(initial=True)

                def on_enter_state(self, target):
                    calls.append(f"left: {target.id}")

            class right(State.Compound):
                b = State(initial=True)

                def on_enter_state(self, target):
                    calls.append(f"right: {target.id}")

            rest = State()
            swap = left.to(right)
            stop = right.to(rest)
            wake = rest.to(left)

        class Child(Base):
            class extra(State.Compound):
                c = State(initial=True)

                def on_enter_state(self, target):
                    calls.append(f"extra: {target.id}")

            resume = Base.rest.to(extra)
            again = extra.to(Base.left)

        sm = await sm_runner.start(Child)
        for event in ("swap", "stop", "resume"):
            await sm_runner.send(sm, event)
        assert calls == [
            *("left: left", "left: a"),
            *("right: right", "right: b"),
            *("extra: extra", "extra: c"),
        ]

    def test_pickle(self):
        sm = pickle.loads(pickle.dumps(War()))
        sm.calls.clear()
        sm.send("go")
        assert sm.calls == ["quest", "quest", "quest enters end"]


class TestPrepareEvent:
    MESSAGE = (
        "Callback 'prepare_event' is declared in more than one body: {}. "
        "It runs for every event of the statechart, so declare it only once."
    )

    def test_in_two_nested_bodies(self):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Journey(StateChart):
                class left(State.Compound):
                    a = State(initial=True)

                    def prepare_event(self): ...

                class right(State.Compound):
                    b = State(initial=True)

                    def prepare_event(self): ...

                swap = left.to(right)

        assert str(exc_info.value) == self.MESSAGE.format("left, right")

    def test_in_a_nested_body_and_the_statechart(self):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Journey(StateChart):
                class left(State.Compound):
                    a = State(initial=True)

                    def prepare_event(self): ...

                def prepare_event(self): ...

        assert str(exc_info.value) == self.MESSAGE.format("left, Journey")

    async def test_in_a_single_nested_body(self, sm_runner):
        class Journey(StateChart):
            class left(State.Compound):
                a = State(initial=True)
                b = State()
                go = a.to(b, on="read")

                def prepare_event(self):
                    return {"extra": 42}

                def read(self, extra):
                    return extra

        sm = await sm_runner.start(Journey)
        assert await sm_runner.send(sm, "go") == 42


class TestClassDiagram:
    def test_shows_the_conventions_a_body_answers(self):
        def actions(states):
            for state in states:
                yield state.id, [action.body for action in state.actions]
                yield from actions(state.children)

        by_class = dict(actions(extract(War).states))
        assert by_class["end"] == ["on_enter_state"]
        assert by_class["won"] == ["on_enter_state"]
        assert by_class["peace"] == []
        assert by_class == dict(actions(extract(War()).states))


def test_bodies_add_no_attribute_or_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error")

        class Quest(War):
            pass

    assert not [name for name in dir(Quest) if ":" in name]
    assert not hasattr(War, "on_enter_state")
