"""A name bound twice in one class body, and a method discarded in favor of an event."""

import re
import warnings

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import NameClashWarning
from statemachine.states import States

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import class_body


def _then_function(ns, a, z):
    def go(self): ...

    ns["go"] = a.to(z)
    ns["go"] = go


def _event_object_then_function(ns, a, z):
    def go(self): ...

    ns["go"] = Event(a.to(z), name="Go")
    ns["go"] = go


def _single_transition_then_function(ns, a, z):
    def go(self): ...

    ns["go"] = a.to(z)[0]
    ns["go"] = go


FUNCTION_HINT = (
    "first to an event, then to a function. To run the function when the event fires, "
    "decorate it with the transition (@source.to(target)) or name it on_go."
)


class TestReboundEvent:
    @pytest.mark.parametrize(
        "bind",
        [
            _then_function,
            _event_object_then_function,
            _single_transition_then_function,
        ],
    )
    def test_event_then_function(self, bind):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Job(StateChart):
                a = State(initial=True)
                z = State(final=True)
                bind(locals(), a, z)

        assert str(exc_info.value) == f"'go' is bound twice in the body of Job: {FUNCTION_HINT}"

    @pytest.mark.parametrize("group", ["cond", "unless", "validators", "before", "on", "after"])
    def test_event_then_function_added_to_it_as_a_callback(self, group):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Job(StateChart):
                a = State(initial=True)
                z = State(final=True)
                go = a.to(z)

                @getattr(go, group)
                def go(self): ...

        assert str(exc_info.value) == (
            "'go' is bound twice in the body of Job: first to an event, then to a function. "
            "The decorator already adds the function to the transition: rename it."
        )

    @pytest.mark.parametrize("body", [State.Compound, State.Parallel])
    def test_in_a_nested_body(self, body):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Job(StateChart):
                class step(body, name="Step"):
                    a = State(initial=True)
                    z = State(final=True)
                    go = a.to(z)

                    def go(self): ...  # noqa: F811

        assert str(exc_info.value) == f"'go' is bound twice in the body of step: {FUNCTION_HINT}"

    def test_hint_does_not_depend_on_the_translated_words(self, monkeypatch):
        labels = dict.fromkeys(class_body._KIND_LABELS, "algo")
        monkeypatch.setattr(class_body, "_KIND_LABELS", labels)
        with pytest.raises(InvalidDefinition, match="first to algo, then to algo.*combine them"):

            class Job(StateChart):
                a = State(initial=True)
                z = State(final=True)
                go = a.to(z)
                go = a.to(z)

    def test_event_then_another_event(self):
        with pytest.raises(InvalidDefinition, match="first to an event, then to an event.*'|'"):

            class Job(StateChart):
                a = State(initial=True)
                b = State()
                z = State(final=True)
                go = a.to(b)
                go = b.to(z)

    def test_decorated_function_then_another(self):
        with pytest.raises(InvalidDefinition, match="first to an event, then to an event"):

            class Job(StateChart):
                a = State(initial=True)
                b = State()
                z = State(final=True)

                @a.to(b)
                def go(self): ...

                @b.to(z)
                def go(self): ...  # noqa: F811

    def test_event_then_function_that_declares_another(self):
        with pytest.raises(InvalidDefinition, match=r"then to an event.*'\|'"):

            class Job(StateChart):
                a = State(initial=True)
                b = State()
                z = State(final=True)
                go = a.to(b)

                @b.to(z)
                def go(self): ...  # noqa: F811

    def test_event_then_property(self):
        with pytest.raises(InvalidDefinition, match="then to another value. Give each one"):

            class Job(StateChart):
                a = State(initial=True)
                z = State(final=True)
                go = a.to(z)

                @property
                def go(self): ...  # noqa: F811

    @pytest.mark.parametrize("name", ["name", "id"])
    def test_method_named_like_an_inherited_event_and_a_library_attribute(self, name):
        a, z = State(initial=True), State(final=True)
        with pytest.warns(NameClashWarning, match="replaces the library"):
            base = type(StateChart)("Base", (StateChart,), {"a": a, "z": z, name: a.to(z)})
        with pytest.warns(NameClashWarning) as caught:
            type(StateChart)("Job", (base,), {name: lambda self: None})
        assert [str(w.message) for w in caught] == [
            f"The method {name!r} of Job is discarded because {name!r} is an event. "
            f"To run it when the event fires, name it on_{name}."
        ]

    @pytest.mark.parametrize("value", [None, 1])
    def test_event_then_plain_value(self, value):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Job(StateChart):
                ok = True
                a = State(initial=True)
                z = State(final=True)
                auto = a.to(z, cond="ok")
                auto = value

        assert str(exc_info.value) == (
            "'auto' is bound twice in the body of Job: first to an event, then to another value. "
            "To leave the transition without an event, do not assign it to a name: write only "
            "source.to(target)."
        )

    def test_event_then_state(self):
        with pytest.raises(InvalidDefinition, match="to an event, then to a state. Give each one"):

            class Job(StateChart):
                a = State(initial=True)
                z = State(final=True)
                go = a.to(z)
                go = State()


class TestReboundState:
    def test_state_then_event(self):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Door(StateChart):
                open = State(initial=True)
                closed = State(final=True)
                closed = open.to(closed)  # noqa: PIE794

        assert str(exc_info.value) == (
            "'closed' is bound twice in the body of Door: first to a state, then to an event. "
            "Give each one its own name."
        )

    def test_state_used_as_a_source(self):
        with pytest.raises(InvalidDefinition, match="first to a state, then to a function"):

            class Door(StateChart):
                open = State(initial=True)
                closed = State()
                shut = closed.to(open)

                def closed(self): ...

    @pytest.mark.parametrize("used", ["inside", "outside"])
    def test_compound_whose_children_have_transitions(self, used):
        with pytest.raises(InvalidDefinition, match="first to a state, then to an event"):

            class Order(StateChart):
                a = State(initial=True)
                b = State(final=True)

                class part(State.Compound):
                    x = State(initial=True)
                    y = State(final=True)
                    if used == "inside":
                        inner = x.to(y)

                if used == "outside":
                    enter = a.to(part.y)
                part = a.to(b)

    def test_state_then_another_state(self):
        with pytest.raises(InvalidDefinition, match="first to a state, then to a state"):

            class Door(StateChart):
                open = State(initial=True)
                closed = State()
                shut = open.to(closed)
                closed = State(final=True)  # noqa: PIE794

    def test_states_collection_then_another(self):
        with pytest.raises(InvalidDefinition, match="first to a state, then to a state"):

            class Door(StateChart):
                _ = States({"open": State(initial=True), "closed": State()})
                shut = _.open.to(_.closed)
                _ = States({"ajar": State(initial=True)})

    def test_unused_state_can_be_replaced(self):
        class Door(StateChart):
            open = State(initial=True)
            closed = State()
            closed = State(final=True)  # noqa: PIE794
            shut = open.to(closed)

        assert [state.id for state in Door.states] == ["open", "closed"]

    @pytest.mark.parametrize("replacement", [None, "last"])
    def test_temporary_name_for_an_inherited_state(self, replacement):
        class Base(StateChart):
            a = State(initial=True)
            b = State()
            go = a.to(b)
            back = b.to(a)

        class Child(Base):
            c = State(final=True)
            for source in (Base.a, Base.b):
                source.to(c, event="kill")
            source = replacement

        assert {event.id for event in Child.events} == {"go", "back", "kill"}

    def test_state_used_by_a_transition_of_an_inherited_state(self):
        class Base(StateChart):
            a = State(initial=True)
            b = State()
            go = a.to(b)
            back = b.to(a)

        with pytest.raises(InvalidDefinition, match="'c' is bound twice in the body of Child"):

            class Child(Base):
                c = State(final=True)
                kill = Base.a.to(c)
                c = State(final=True)  # noqa: PIE794
                other = Base.b.to(c)

    def test_state_still_held_by_another_name(self):
        class Door(StateChart):
            open = State(initial=True)
            last = State(final=True)
            closed = last
            last = None
            shut = open.to(closed)

        assert [state.id for state in Door.states] == ["open", "closed"]

    def test_temporary_names_in_a_nested_body_for_objects_the_statechart_names(self):
        road = State()
        leave = road.to(road)

        class Trip(StateChart):
            class shire(State.Compound):
                home = State(initial=True)
                place = road
                walk = home.to(place)
                place = None
                moves = leave
                moves = None

            start = road
            stay = leave

        assert [state.id for state in Trip.states] == ["shire", "start"]
        assert {event.id for event in Trip.events} == {"walk", "stay"}

    def test_alias_of_a_nested_state(self):
        class Trip(StateChart):
            class shire(State.Compound):
                home = State(initial=True)
                pub = State()
                walk = home.to(pub)

            road = State(final=True)
            place = shire.home
            leave = place.to(road)
            place = None

        assert [event.id for event in Trip.events] == ["walk", "leave"]


@pytest.mark.timeout(5)
class TestLegalRebinding:
    async def test_transitions_collected_in_place_and_in_a_loop(self, sm_runner):
        class Job(StateChart):
            a = State(initial=True)
            b = State()
            z = State(final=True)
            go = a.to(b)
            go |= b.to(z)

            step = None
            for transitions in (a.to(z, cond="skip"), b.to(a, cond="skip")):
                step = step | transitions if step else transitions
            transitions = None

            skip = True

        assert [event.id for event in Job.events] == ["go", "step"]
        sm = await sm_runner.start(Job)
        await sm_runner.send(sm, "go")
        await sm_runner.send(sm, "go")
        assert list(sm.configuration_values) == ["z"]

    def test_event_built_from_the_transitions_it_replaces(self):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)
            go = Event(go, name="Go now")

        assert [(event.id, event.name) for event in Job.events] == [("go", "Go now")]

    async def test_transitions_decorating_a_function_of_the_same_name(self, sm_runner):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)

            @go
            def go(self):
                return "ran"

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "go") == "ran"

    async def test_function_then_event_that_runs_it(self, sm_runner):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)

            def go():
                return "ran"

            go = a.to(z, on=go)

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "go") == "ran"

    def test_throwaway_name_for_transitions_with_their_own_event(self):
        class Job(StateChart):
            a = State(initial=True)
            b = State()
            z = State(final=True)
            _ = a.to(b, event="start")
            _ = b.to(z, event="finish")

        assert {"start", "finish"} <= {event.id for event in Job.events}

    def test_throwaway_name_for_history_defaults(self):
        class Job(StateChart):
            class left(State.Compound):
                a = State(initial=True)
                b = State()
                move = a.to(b)
                h1 = HistoryState()
                h2 = HistoryState(type="deep")
                _ = h1.to(a)
                _ = h2.to(b)

        assert "move" in [event.id for event in Job.events]

    async def test_single_transitions_of_a_nested_body(self, sm_runner):
        class Order(StateChart):
            class review(State.Compound):
                a = State(initial=True)
                b = State()
                c = State(final=True)
                step = a.to(b)[0]
                step = b.to(c)[0]

        sm = await sm_runner.start(Order)
        assert set(sm.configuration_values) == {"review", "c"}

    def test_event_without_transitions_replaced_by_one_that_has_them(self):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = Event()
            go = a.to(z)

        assert [event.id for event in Job.events] == ["go"]

    async def test_plain_values_and_methods(self, sm_runner):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)
            retries = 1
            retries = retries + 1

            def on_go(self):
                return "first"

            def on_go(self):  # noqa: F811
                return "second"

        sm = await sm_runner.start(Job)
        assert Job.retries == 2
        assert await sm_runner.send(sm, "go") == "second"

    def test_states_collection_replaced(self):
        class Job(StateChart):
            places = States({"a": State(initial=True), "z": State(final=True)})
            go = places.a.to(places.z)
            places = None
            a = go[0].source
            z = go[0].target

        assert [state.id for state in Job.states] == ["a", "z"]


class TestDiscardedMethod:
    def test_method_named_like_an_inherited_event(self):
        class Base(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)

        message = (
            "The method 'go' of Child is discarded because 'go' is an event. "
            "To run it when the event fires, name it on_go."
        )
        with pytest.warns(NameClashWarning, match=re.escape(message)) as record:

            class Child(Base):
                def go(self): ...

        assert record[0].filename == __file__
        assert isinstance(Child.go, Event)

    def test_method_named_like_an_event_given_by_parameter(self):
        with pytest.warns(NameClashWarning, match="The method 'go' of Job is discarded"):

            class Job(StateChart):
                a = State(initial=True)
                z = State(final=True)
                a.to(z, event="go")

                def go(self): ...

    @pytest.mark.timeout(5)
    async def test_no_warning_for_a_decorated_callback_that_runs(self, sm_runner):
        class Base(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)

        with warnings.catch_warnings():
            warnings.simplefilter("error", NameClashWarning)

            class Child(Base):
                stop = Base.a.to(Base.z)

                @stop.on
                def go(self):
                    return "stopped"

        sm = await sm_runner.start(Child)
        assert await sm_runner.send(sm, "stop") == "stopped"

    def test_no_warning_for_names_that_do_not_clash(self):
        class Base(StateChart):
            a = State(initial=True)
            b = State()
            z = State(final=True)
            go = a.to(b)
            end = b.to(z)

        with warnings.catch_warnings():
            warnings.simplefilter("error")

            class Child(Base):
                go = Base.b.to(Base.a)

                def on_go(self): ...

        assert [event.id for event in Child.events] == ["go", "end"]
