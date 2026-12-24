"""A name bound twice in one class body, and a method discarded in favor of an event."""

import re
import warnings
from functools import partial
from functools import wraps

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import NameClashWarning
from statemachine.invoke import invoke_group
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


def _job(body):
    class Job(StateChart):
        a = State(initial=True)
        z = State(final=True)
        body(locals(), a, z)

    return Job


def _nested_job(body):
    class Job(StateChart):
        class step(State.Compound):
            a = State(initial=True)
            z = State(final=True)
            body(locals(), a, z)

    return Job


class TestReboundCallback:
    """The machine is the first parameter of a callback only while it has the name."""

    hint = (
        "To run it when the event fires, name it on_go. For any other use, give it another name."
    )

    @pytest.mark.parametrize(("build", "owner"), [(_job, "Job"), (_nested_job, "step")])
    @pytest.mark.parametrize("has_self", [True, False])
    def test_event_that_runs_the_function(self, build, owner, has_self):
        def body(ns, a, z):
            if has_self:

                def go(self): ...
            else:

                def go(): ...  # type: ignore[misc]

            go.__qualname__ = f"{ns['__qualname__']}.go"
            ns["go"] = go
            ns["go"] = a.to(z, on=go)

        with pytest.raises(InvalidDefinition) as exc_info:
            build(body)
        assert str(exc_info.value) == (
            f"'go' is bound twice in the body of {owner}: first to a function that is used as a "
            f"callback, then to an event. {self.hint}"
        )

    @pytest.mark.parametrize(
        "group", ["cond", "unless", "validators", "before", "on", "after", "enter", "exit"]
    )
    @pytest.mark.parametrize("decorated", [True, False])
    @pytest.mark.parametrize("build", [_job, _nested_job])
    def test_callback_of_another_event_or_state(self, build, decorated, group):
        def body(ns, a, z):
            def go(self): ...

            go.__qualname__ = f"{ns['__qualname__']}.go"
            ns["go"] = go
            is_state_group = group in ("enter", "exit")
            if decorated:
                owner = a if is_state_group else a.to(z, event="other")
                getattr(owner, group)(go)
            elif is_state_group:
                ns["other"] = other = State(**{group: go})
                a.to(other, event="wait")
                other.to(z, event="resume")
            else:
                ns["other"] = a.to(z, **{group: go})
            ns["go"] = a.to(z)

        with pytest.raises(InvalidDefinition, match="'go' is bound twice.*then to an event"):
            build(body)

    def test_callback_of_invoke(self):
        with pytest.raises(InvalidDefinition, match="'load' is bound twice.*name it on_load"):

            class Job(StateChart):
                z = State(final=True)

                def load(self): ...

                a = State(initial=True, invoke=load)
                load = a.to(z)

    def test_state_takes_the_name(self):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Job(StateChart):
                def busy(self): ...

                busy = State(initial=True, enter=busy)
                stay = busy.to(busy)

        assert str(exc_info.value) == (
            "'busy' is bound twice in the body of Job: first to a function that is used as a "
            "callback, then to a state. To run it when the state is entered, name it "
            "on_enter_busy. For any other use, give it another name."
        )

    def test_function_that_declares_an_event_with_another_id(self):
        with pytest.raises(InvalidDefinition, match="first to a function.*then to an event"):

            class Job(StateChart):
                a = State(initial=True)
                z = State(final=True)

                @a.to(z, event="finish")
                def end(self): ...

                end = a.to(a)  # noqa: F811

    def test_event_with_another_id(self):
        with pytest.raises(InvalidDefinition, match="'go' is bound twice.*name it on_start"):

            class Job(StateChart):
                a = State(initial=True)
                z = State(final=True)

                def go(self): ...

                go = Event(a.to(z, on=go), id="start")

    def test_callback_of_an_inherited_state(self):
        class Base(StateChart):
            a = State(initial=True)
            z = State(final=True)
            stop = a.to(z)

        with pytest.raises(InvalidDefinition, match="'go' is bound twice in the body of Child"):

            class Child(Base):
                def go(self): ...

                go = Base.a.to(Base.z, on=go)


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

    async def test_partial_of_a_function_with_the_name_of_the_event(self, sm_runner):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)

            def go(result):
                return result

            go = a.to(z, on=partial(go, result="ran"))

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "go") == "ran"

    async def test_lambda_used_as_a_callback(self, sm_runner):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)
            value = lambda: "ran"  # noqa: E731
            go = a.to(z, on=value)
            value = a.to(a)

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "go") == "ran"

    @pytest.mark.parametrize("then", ["deleted", "plain value"])
    async def test_callback_without_its_name_is_a_bare_function(self, sm_runner, then):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)

            def log(source, target):
                return source.id, target.id

            go = a.to(z, on=log)
            log = None
            if then == "deleted":
                del log

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "go") == ("a", "z")

    async def test_plain_value_between_the_callback_and_the_event(self, sm_runner):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)

            def go(source):
                return source.id

            a.to(z, event="finish", on=go)
            go = None
            go = a.to(a)

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "finish") == "a"

    @pytest.mark.filterwarnings("error")
    async def test_bound_method(self, sm_runner):
        class Service:
            def go(self):
                return type(self).__name__

        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = Service().go
            go = a.to(z, on=go)

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "go") == "Service"

    @pytest.mark.filterwarnings("error")
    @pytest.mark.parametrize("owner", ["model", "listener"])
    async def test_method_of_a_model_or_a_listener(self, sm_runner, owner):
        class Helper:
            state = None

            def go(self):
                return type(self).__name__

        class Job(StateChart):
            listeners = [Helper] if owner == "listener" else []
            a = State(initial=True)
            z = State(final=True)
            go = Helper.go
            go = a.to(z, on=go)

        model = {"model": Helper()} if owner == "model" else {}
        sm = await sm_runner.start(Job, **model)
        assert await sm_runner.send(sm, "go") == "Helper"

    @pytest.mark.filterwarnings("error")
    async def test_function_behind_a_property(self, sm_runner):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)

            def busy(self):
                return True

            is_busy = property(busy)
            busy = a.to(z, cond="is_busy")

        sm = await sm_runner.start(Job)
        await sm_runner.send(sm, "busy")
        assert sm.configuration_values == {"z"}

    @pytest.mark.filterwarnings("error")
    async def test_function_that_a_wrapper_calls(self, sm_runner):
        def log(function):
            @wraps(function)
            def wrapper(self):
                return "logged", function(self)

            return wrapper

        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)

            def go(self):
                return "ran"

            on_go = log(go)
            go = a.to(z)

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "go") == ("logged", "ran")

    @pytest.mark.filterwarnings("error")
    @pytest.mark.parametrize("keep", ["closure", "default", "list"])
    async def test_function_that_another_object_keeps(self, sm_runner, keep):
        def negate(function):
            return lambda: not function()

        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)

            def go():
                return False

            if keep == "closure":
                go = a.to(z, cond=negate(go))
            elif keep == "default":
                go = a.to(z, cond=lambda function=go: not function())
            else:
                hooks = [go]
                go = a.to(z)

        sm = await sm_runner.start(Job)
        await sm_runner.send(sm, "go")
        assert sm.configuration_values == {"z"}

    @pytest.mark.filterwarnings("error")
    def test_function_in_an_invoke_group(self):
        class Job(StateChart):
            a = State(initial=True)

            def go():
                return "ran"

            z = State(invoke=invoke_group(go))
            go = a.to(z)
            back = z.to(a)

        assert "go" in Job._events

    async def test_function_that_only_another_body_has_as_a_callback(self, sm_runner):
        def go(source):
            return source.id

        helper = go

        class Job(StateChart):
            class work(State.Parallel):
                class left(State.Compound):
                    a = State(initial=True)
                    b = State(final=True)
                    a.to(b, event="finish", on=helper)

                class right(State.Compound):
                    c = State(initial=True)
                    d = State(final=True)
                    go = helper
                    go = c.to(d)

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "finish") == "a"

    async def test_function_then_a_decorated_one(self, sm_runner):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)

            def go(self): ...

            @a.to(z)
            def go(self):  # noqa: F811
                return "ran"

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "go") == "ran"

    async def test_function_held_by_another_name(self, sm_runner):
        class Job(StateChart):
            a = State(initial=True)
            z = State(final=True)

            def go(self):
                return "ran"

            on_go = go
            go = a.to(z)

        sm = await sm_runner.start(Job)
        assert await sm_runner.send(sm, "go") == "ran"

    def test_function_whose_name_ends_with_neither_an_event_nor_a_state(self):
        class Job(StateChart):
            class step(State.Compound):
                a = State(initial=True)
                z = State(final=True)

                def move(self): ...

                move = a.to(z)[0]  # noqa: F811

            done = State(final=True)
            go = step.to(done)

            def helper(self): ...

            helper = 1  # noqa: F811
            helper = done.from_(step, event="skip")
            helper = None

        assert Job.helper is None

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

    @pytest.mark.parametrize(("build", "owner"), [(_job, "Job"), (_nested_job, "step")])
    async def test_method_then_an_event(self, sm_runner, build, owner):
        calls = []

        def body(ns, a, z):
            def go(self):
                calls.append("go")

            ns["go"] = go
            ns["go"] = a.to(z)

        with pytest.warns(NameClashWarning) as caught:
            job = build(body)
        assert [str(w.message) for w in caught] == [
            f"The method 'go' of {owner} is discarded because 'go' is an event. "
            "To run it when the event fires, name it on_go."
        ]
        assert caught[0].filename == __file__

        sm = await sm_runner.start(job)
        await sm_runner.send(sm, "go")
        assert "z" in sm.configuration_values
        assert calls == []

    def test_method_then_a_state(self):
        with pytest.warns(NameClashWarning) as caught:

            class Job(StateChart):
                a = State(initial=True)

                def z(self): ...

                z = State(final=True)  # noqa: F811
                go = a.to(z)

        assert [str(w.message) for w in caught] == [
            "The method 'z' of Job is discarded because 'z' is a state. "
            "To run it when the state is entered, name it on_enter_z."
        ]

    def test_method_then_a_state_then_an_event(self):
        with pytest.warns(NameClashWarning) as caught:

            class Job(StateChart):
                a = State(initial=True)
                b = State(final=True)

                def z(self): ...

                z = State()  # noqa: F811
                z = a.to(b)

        assert [str(w.message) for w in caught] == [
            "The method 'z' of Job is discarded because 'z' is an event. "
            "To run it when the event fires, name it on_z."
        ]

    def test_only_the_last_of_two_methods(self):
        with pytest.warns(NameClashWarning) as caught:

            class Job(StateChart):
                a = State(initial=True)
                b = State(final=True)

                def go(self): ...

                def go(self): ...  # noqa: F811

                go = a.to(b)  # noqa: F811

        assert len(caught) == 1
