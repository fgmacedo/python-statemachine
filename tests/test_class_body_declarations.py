"""The forms a class body may contain mean the same at the top level and in a nested body."""

from unittest.mock import Mock

import pytest
from statemachine.class_body import read_declarations
from statemachine.exceptions import InvalidDefinition
from statemachine.states import States
from statemachine.transition_list import TransitionList

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine


def declared(name, value):
    (declaration,) = read_declarations({name: value})
    return declaration


class TestDeclaredStates:
    def test_state_takes_the_attribute_name(self):
        shire = State()
        assert declared("shire", shire).states == {"shire": shire}
        assert shire.id == ""

    def test_history_state(self):
        last = HistoryState()
        assert declared("last", last).states == {"last": last}

    def test_states_collection_keeps_its_own_names(self):
        places = States({"shire": State(), "bree": State()})
        assert list(declared("places", places).states) == ["shire", "bree"]

    @pytest.mark.parametrize("value", [None, 42, "shire", len])
    def test_other_values_declare_no_state(self, value):
        assert declared("key", value).states == {}


class TestDeclaredEvents:
    @pytest.fixture()
    def transitions(self):
        return State("Shire").to(State("Bree"))

    def test_transition_list(self, transitions):
        leave = declared("leave", transitions)
        assert leave.events == ["leave"]
        assert leave.transitions is transitions

    def test_single_transition(self, transitions):
        leave = declared("leave", transitions[0])
        assert leave.events == ["leave"]
        assert list(leave.transitions) == [transitions[0]]

    def test_prefixed_name_also_declares_the_dotted_id(self, transitions):
        events = declared("done_state_quest", transitions).events
        assert events == ["done_state_quest", "done.state.quest"]

    def test_event_keeps_its_metadata(self, transitions):
        leave = declared("leave", Event(transitions, name="Leave home", delay=10))
        (event,) = leave.events
        assert (event.id, event.name, event.delay, event.internal) == (
            "leave",
            "Leave home",
            10,
            False,
        )
        assert leave.transitions is transitions

    def test_explicit_event_id_wins_over_the_attribute_name(self, transitions):
        assert declared("leave", Event(transitions, id="home.leave")).events == ["home.leave"]

    def test_event_without_transitions(self):
        knock = declared("knock", Event())
        assert knock.events == ["knock"]
        assert list(knock.transitions) == []

    def test_decorated_function(self, transitions):
        @transitions
        def leave(self): ...

        declaration = declared("leave", leave)
        assert declaration.events == ["leave"]
        assert list(declaration.transitions) == list(transitions)
        assert declaration.callback_name == "_leave_"

    def test_callback_added_to_a_group_declares_no_event(self, transitions):
        @transitions.on
        def pack(self): ...

        declaration = declared("pack", pack)
        assert declaration.events == []
        assert list(declaration.transitions) == []

    @pytest.mark.parametrize("value", [None, 42, "leave", len, State()])
    def test_other_values_declare_no_event(self, value):
        declaration = declared("key", value)
        assert declaration.events == []
        assert list(declaration.transitions) == []


class TestDeclaration:
    def test_kind(self):
        a, b = State(), State()
        kinds = [declared("key", value).kind for value in (a, a.to(b), len, 42)]
        assert kinds == ["state", "event", "function", "other"]

    def test_all_transitions(self):
        class outer(State.Compound):
            a = State(initial=True)
            b = State()
            go = a.to(b)

        leave = outer.to(State())
        inner = [t for t in outer.states[0].transitions if not t.initial]
        assert declared("outer", outer).all_transitions == [*leave, *inner]
        assert declared("leave", leave).all_transitions == [*leave]


async def test_event_from_a_single_transition(sm_runner):
    class Journey(StateChart):
        shire = State(initial=True)
        bree = State(final=True)
        leave = shire.to(bree)[0]

    sm = await sm_runner.start(Journey)
    await sm_runner.send(sm, "leave")
    assert sm.configuration_values == {"bree"}


class Flagged:
    is_event = True


class Named:
    attr_name = "nickname"
    is_event = False


@pytest.mark.parametrize("value", [Flagged(), Named(), Mock()])
class TestUnrelatedObjects:
    """Objects that only look like a decorated function are plain attributes."""

    def test_at_the_top_level(self, value):
        class Journey(StateChart):
            shire = State(initial=True)
            bree = State(final=True)
            leave = shire.to(bree)
            companion = value

        assert [event.id for event in Journey.events] == ["leave"]
        assert Journey.companion is value

    def test_in_a_nested_body(self, value):
        class Journey(StateChart):
            class shire(State.Compound):
                bag_end = State(initial=True)
                pub = State(final=True)
                walk = bag_end.to(pub)
                companion = value

        assert [event.id for event in Journey.events] == ["walk"]


@pytest.mark.parametrize("name", ["attr_name", "is_event"])
def test_states_may_be_named_after_the_marks_of_a_decorated_function(name):
    class Journey(StateChart):
        _ = States({name: State(initial=True), "bree": State()})
        leave = _.bree.from_(getattr(_, name))

        class inn(State.Compound):
            rooms = States({f"{name}_inn": State(initial=True)})

            class cellar(State.Compound):
                locals()[name] = State(value="barrel", initial=True)

            descend = rooms[0].to(cellar)

        visit = _.bree.to(inn)
        check_out = inn.to(_.bree)

    assert [state.id for state in Journey.states] == [name, "bree", "inn"]
    assert [event.id for event in Journey.events] == ["leave", "descend", "visit", "check_out"]


def test_empty_transition_list_declares_an_event_without_transitions():
    class Journey(StateChart):
        shire = State(initial=True)
        bree = State(final=True)
        leave = shire.to(bree)
        nothing = TransitionList()

    assert [event.id for event in Journey.events] == ["leave", "nothing"]
    with pytest.raises(InvalidDefinition, match="to an event with no transitions"):
        Journey.nothing.before(len)


async def test_event_wins_when_bound_to_the_unique_name_of_its_function(sm_runner):
    class Journey(StateMachine):
        shire = State(initial=True)
        bree = State(final=True)

        @shire.to(bree)
        def leave():
            return "on the road"

        _leave_ = leave
        del leave

    assert isinstance(Journey._leave_, Event)
    sm = await sm_runner.start(Journey)
    assert await sm_runner.send(sm, "_leave_") == "on the road"
    assert set(sm.configuration_values) == {"bree"}


class TestSameStateUnderTwoKeys:
    def test_both_names_reach_the_state(self):
        home = State()

        class Journey(StateChart):
            _ = States({"shire": home, "hobbiton": home})
            bree = State(initial=True)
            leave = home.to(bree) | bree.to(home)

        assert Journey.shire is home
        assert Journey.hobbiton is home

    def test_initial_state_counts_twice(self):
        home = State(initial=True)
        with pytest.raises(InvalidDefinition, match="currently have these: hobbiton, hobbiton"):

            class Journey(StateChart):
                _ = States({"shire": home, "hobbiton": home})
                bree = State()
                leave = home.to(bree) | bree.to(home)


async def test_history_inside_a_states_collection_of_a_nested_body(sm_runner):
    class Journey(StateChart):
        class shire(State.Compound):
            places = States({"bag_end": State(initial=True), "pub": State(), "h": HistoryState()})
            walk = places.bag_end.to(places.pub)

        road = State()
        leave = shire.to(road)
        back = road.to(shire.h)

    assert [state.id for state in Journey.shire.states] == ["bag_end", "pub"]
    assert [state.id for state in Journey.shire.history] == ["h"]
    assert "h" not in Journey.states_map

    sm = await sm_runner.start(Journey)
    for event in ("walk", "leave", "back"):
        await sm_runner.send(sm, event)
    assert set(sm.configuration_values) == {"shire", "pub"}


async def test_history_inside_a_states_collection_of_a_parallel_body(sm_runner):
    class War(StateChart):
        validate_disconnected_states = False

        class war(State.Parallel):
            regions = States({"gondor": State(), "rohan": State(), "h": HistoryState()})

    sm = await sm_runner.start(War)
    assert set(sm.configuration_values) == {"war", "gondor", "rohan"}


async def test_single_transition_in_a_nested_body_stays_eventless(sm_runner):
    class Journey(StateChart):
        class shire(State.Compound):
            bag_end = State(initial=True)
            pub = State()
            walk = bag_end.to(pub)[0]
            sleep = Event(pub.to(bag_end)[0], name="Go to sleep")

    assert [event.id for event in Journey.events] == ["sleep"]
    sm = await sm_runner.start(Journey)
    assert set(sm.configuration_values) == {"shire", "pub"}


async def test_every_form_works_at_both_levels(sm_runner):
    calls = []

    class Journey(StateChart):
        class shire(State.Compound):
            bag_end = State(initial=True)
            pub = State()

            walk = bag_end.to(pub)
            sleep = Event(pub.to(bag_end), name="Go to sleep")

            @bag_end.to(pub)
            def ride(self):
                calls.append("ride")

        road = State()
        bree = State()

        leave = shire.to(road)
        rest = Event(road.to(bree), name="Rest at the inn")

        @bree.to(shire)
        def return_home(self):
            calls.append("return_home")

    names = {event.id: event.name for event in Journey.events}
    assert list(names) == ["walk", "ride", "sleep", "leave", "rest", "return_home"]
    assert names["sleep"] == "Go to sleep"
    assert names["rest"] == "Rest at the inn"

    sm = await sm_runner.start(Journey)
    for event, active in [
        ("walk", "pub"),
        ("sleep", "bag_end"),
        ("ride", "pub"),
        ("leave", "road"),
        ("rest", "bree"),
        ("return_home", "bag_end"),
    ]:
        await sm_runner.send(sm, event)
        assert active in sm.configuration_values
    assert calls == ["ride", "return_home"]
