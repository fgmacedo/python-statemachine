import pytest
from statemachine.event import Event
from statemachine.exceptions import InvalidDefinition

from statemachine import State
from statemachine import StateChart


def test_assign_events_on_transitions():
    class TrafficLightMachine(StateChart):
        "A traffic light machine"

        green = State(initial=True)
        yellow = State()
        red = State()

        green.to(yellow, event="cycle slowdown")
        yellow.to(red, event="cycle stop")
        red.to(green, event="cycle go")

        def on_cycle(self, event_data, event: str):
            assert event_data.event == event
            return (
                f"Running {event} from {event_data.transition.source.id} to "
                f"{event_data.transition.target.id}"
            )

    sm = TrafficLightMachine()

    assert sm.send("cycle") == "Running cycle from green to yellow"
    assert sm.send("cycle") == "Running cycle from yellow to red"
    assert sm.send("cycle") == "Running cycle from red to green"


class TestExplicitEvent:
    def test_accept_event_instance(self):
        class StartMachine(StateChart):
            created = State(initial=True)
            started = State(final=True)

            start = Event(created.to(started))

        assert [e.id for e in StartMachine.events] == ["start"]
        assert [e.name for e in StartMachine.events] == ["Start"]
        assert StartMachine.start.name == "Start"

        sm = StartMachine()
        sm.send("start")
        assert sm.started.is_active

    def test_accept_event_name(self):
        class StartMachine(StateChart):
            created = State(initial=True)
            started = State(final=True)

            start = Event(created.to(started), name="Start the machine")

        assert [e.id for e in StartMachine.events] == ["start"]
        assert [e.name for e in StartMachine.events] == ["Start the machine"]
        assert StartMachine.start.name == "Start the machine"

    @pytest.mark.parametrize(
        ("declared", "expected"),
        [
            pytest.param({"delay": 50}, (50, False), id="delay"),
            pytest.param({"internal": True}, (0, True), id="internal"),
        ],
    )
    def test_accept_delay_or_internal(self, declared, expected):
        class BeaconsOfGondor(StateChart):
            dark = State(initial=True)
            lit = State(final=True)

            light = Event(dark.to(lit), **declared)

        (registered,) = BeaconsOfGondor.events
        bound = BeaconsOfGondor().light
        assert (registered.delay, registered.internal) == expected
        assert (BeaconsOfGondor.light.delay, BeaconsOfGondor.light.internal) == expected
        assert (bound.delay, bound.internal) == expected

    def test_derive_name_from_id(self):
        class StartMachine(StateChart):
            created = State(initial=True)
            started = State(final=True)

            launch_the_machine = Event(created.to(started))

        assert list(StartMachine.events) == ["launch_the_machine"]
        assert [e.id for e in StartMachine.events] == ["launch_the_machine"]
        assert [e.name for e in StartMachine.events] == ["Launch the machine"]
        assert StartMachine.launch_the_machine.name == "Launch the machine"
        assert str(StartMachine.launch_the_machine) == "launch_the_machine"
        assert StartMachine.launch_the_machine == StartMachine.launch_the_machine.id

    def test_not_derive_name_from_id_if_not_event_class(self):
        class StartMachine(StateChart):
            created = State(initial=True)
            started = State(final=True)

            launch_the_machine = created.to(started)

        assert list(StartMachine.events) == ["launch_the_machine"]
        assert [e.id for e in StartMachine.events] == ["launch_the_machine"]
        assert [e.name for e in StartMachine.events] == ["Launch the machine"]
        assert StartMachine.launch_the_machine.name == "Launch the machine"
        assert str(StartMachine.launch_the_machine) == "launch_the_machine"
        assert StartMachine.launch_the_machine == StartMachine.launch_the_machine.id

    def test_raise_invalid_definition_if_event_name_cannot_be_derived(self):
        with pytest.raises(InvalidDefinition, match="has no id"):

            class StartMachine(StateChart):
                created = State(initial=True)
                started = State()

                launch = Event(created.to(started))

                started.to.itself(event=Event())  # event id not defined

    def test_derive_from_id(self):
        class StartMachine(StateChart):
            created = State(initial=True)
            started = State(final=True)

            created.to(started, event=Event("launch_rocket"))

        assert StartMachine.launch_rocket.name == "Launch rocket"

    def test_of_passing_event_as_parameters(self):
        class TrafficLightMachine(StateChart):
            "A traffic light machine"

            green = State(initial=True)
            yellow = State()
            red = State()

            cycle = Event(name="Loop")
            slowdown = Event(name="slow down")
            stop = Event(name="Please stop")
            go = Event(name="Go! Go! Go!")

            green.to(yellow, event=[cycle, slowdown])
            yellow.to(red, event=[cycle, stop])
            red.to(green, event=[cycle, go])

            def on_cycle(self, event_data, event: str):
                assert event_data.event == event
                return (
                    f"Running {event} from {event_data.transition.source.id} to "
                    f"{event_data.transition.target.id}"
                )

        sm = TrafficLightMachine()

        assert sm.send("cycle") == "Running cycle from green to yellow"
        assert sm.send("cycle") == "Running cycle from yellow to red"
        assert sm.send("cycle") == "Running cycle from red to green"
        assert sm.cycle.name == "Loop"
        assert sm.slowdown.name == "slow down"
        assert sm.stop.name == "Please stop"
        assert sm.go.name == "Go! Go! Go!"

    def test_mixing_event_and_parameters(self):
        class TrafficLightMachine(StateChart):
            "A traffic light machine"

            green = State(initial=True)
            yellow = State()
            red = State()

            cycle = Event(
                green.to(yellow, event=Event("slowdown", name="Slow down"))
                | yellow.to(red, event=Event("stop", name="Please stop!"))
                | red.to(green, event=Event("go", name="Go! Go! Go!")),
                name="Loop",
            )

            def on_cycle(self, event_data, event: str):
                assert event_data.event == event
                return (
                    f"Running {event} from {event_data.transition.source.id} to "
                    f"{event_data.transition.target.id}"
                )

        sm = TrafficLightMachine()

        assert sm.send("cycle") == "Running cycle from green to yellow"
        assert sm.send("cycle") == "Running cycle from yellow to red"
        assert sm.send("cycle") == "Running cycle from red to green"
        assert sm.cycle.name == "Loop"
        assert sm.slowdown.name == "Slow down"
        assert sm.stop.name == "Please stop!"
        assert sm.go.name == "Go! Go! Go!"

    def test_name_derived_from_identifier(self):
        class TrafficLightMachine(StateChart):
            "A traffic light machine"

            green = State(initial=True)
            yellow = State()
            red = State()

            cycle = Event(name="Loop")
            slow_down = Event()
            green.to(yellow, event=[cycle, slow_down])
            yellow.to(red, event=[cycle, "stop"])
            red.to(green, event=[cycle, "go"])

            def on_cycle(self, event_data, event: str):
                assert event_data.event == event
                return (
                    f"Running {event} from {event_data.transition.source.id} to "
                    f"{event_data.transition.target.id}"
                )

        sm = TrafficLightMachine()

        assert sm.send("cycle") == "Running cycle from green to yellow"
        assert sm.send("cycle") == "Running cycle from yellow to red"
        assert sm.send("cycle") == "Running cycle from red to green"
        assert sm.cycle.name == "Loop"
        assert sm.slow_down.name == "Slow down"
        assert sm.stop.name == "Stop"
        assert sm.go.name == "Go"

    def test_multiple_ids_from_the_same_event_will_be_converted_to_multiple_events(self):
        class TrafficLightMachine(StateChart):
            "A traffic light machine"

            green = State(initial=True)
            yellow = State()
            red = State()

            green.to(yellow, event=Event("cycle slowdown", name="Will be ignored"))
            yellow.to(red, event=Event("cycle stop", name="Will be ignored"))
            red.to(green, event=Event("cycle go", name="Will be ignored"))

            def on_cycle(self, event_data, event: str):
                assert event_data.event == event
                return (
                    f"Running {event} from {event_data.transition.source.id} to "
                    f"{event_data.transition.target.id}"
                )

        sm = TrafficLightMachine()

        assert sm.slowdown.name == "Slowdown"
        assert sm.stop.name == "Stop"
        assert sm.go.name == "Go"

        assert sm.send("cycle") == "Running cycle from green to yellow"
        assert sm.send("cycle") == "Running cycle from yellow to red"
        assert sm.send("cycle") == "Running cycle from red to green"

    def test_placeholder_bound_to_several_names_declares_each_as_an_id(self):
        class TrafficLightMachine(StateChart):
            green = State(initial=True)
            yellow = State(final=True)

            cycle = Event()
            slowdown = cycle
            green.to(yellow, event=cycle)

        assert [event.id for event in TrafficLightMachine.events] == ["cycle", "slowdown"]
        assert [str(t.events) for t in TrafficLightMachine.green.transitions] == ["cycle slowdown"]

    def test_wildcard_transition_coexists_with_an_event_attribute(self):
        class TrafficLightMachine(StateChart):
            green = State(initial=True)
            yellow = State()
            red = State(final=True)

            cycle = Event(green.to(yellow), name="Loop")
            yellow.to(red, event="*")

        assert [str(t.events) for t in TrafficLightMachine.yellow.transitions] == ["*"]
        assert {event.id for event in TrafficLightMachine.events} == {"cycle", "*"}

    def test_allow_registering_callbacks_using_decorator(self):
        class TrafficLightMachine(StateChart):
            "A traffic light machine"

            green = State(initial=True)
            yellow = State()
            red = State()

            cycle = Event(
                green.to(yellow, event="slow_down")
                | yellow.to(red, event=["stop"])
                | red.to(green, event=["go"]),
                name="Loop",
            )

            @cycle.on
            def do_cycle(self, event_data, event: str):
                assert event_data.event == event
                return (
                    f"Running {event} from {event_data.transition.source.id} to "
                    f"{event_data.transition.target.id}"
                )

        sm = TrafficLightMachine()

        assert sm.send("cycle") == "Running cycle from green to yellow"

    def test_raise_registering_callbacks_using_decorator_if_no_transitions(self):
        with pytest.raises(InvalidDefinition, match="event with no transitions"):

            class TrafficLightMachine(StateChart):
                "A traffic light machine"

                green = State(initial=True)
                yellow = State()
                red = State()

                cycle = Event(name="Loop")
                slow_down = Event()
                green.to(yellow, event=[cycle, slow_down])
                yellow.to(red, event=[cycle, "stop"])
                red.to(green, event=[cycle, "go"])

                @cycle.on
                def do_cycle(self, event_data, event: str):
                    assert event_data.event == event
                    return (
                        f"Running {event} from {event_data.transition.source.id} to "
                        f"{event_data.transition.target.id}"
                    )

    def test_allow_using_events_as_commands(self):
        class StartMachine(StateChart):
            created = State(initial=True)
            started = State(final=True)

            created.to(started, event=Event("launch_rocket"))

        sm = StartMachine()
        event = next(iter(sm.events))

        event()  # events on an instance machine are "bounded events"

        assert sm.started.is_active

    def test_event_commands_fail_when_unbound_to_instance(self):
        class StartMachine(StateChart):
            created = State(initial=True)
            started = State(final=True)

            created.to(started, event=Event("launch_rocket"))

        event = next(iter(StartMachine.events))
        with pytest.raises(AssertionError):
            event()


def test_event_match_trailing_dot():
    """Event descriptor ending with '.' matches the prefix."""
    event = Event("error.")
    assert event.match("error") is True
    assert event.match("error.execution") is True


def test_event_build_trigger_with_none_machine():
    """build_trigger raises when machine is None."""
    event = Event("go")
    with pytest.raises(RuntimeError, match="cannot be called without"):
        event.build_trigger(machine=None)


def test_events_match_none_with_empty():
    """Empty Events collection matches None event."""
    from statemachine.events import Events

    events = Events()
    assert events.match(None) is True


def test_event_raises_on_non_string_id():
    """Event() should raise InvalidDefinition when id is not a string.

    This catches a common mistake where users pass multiple transitions as
    positional args (e.g. Event(t1, t2)) instead of combining them with |.
    """
    s1 = State(initial=True)
    s2 = State(final=True)
    t1 = s1.to(s2)
    t2 = s2.to(s1)

    with pytest.raises(InvalidDefinition, match="non-string 'id'.*use the \\| operator"):
        Event(t1, t2)


class TestPlaceholderInANestedBody:
    """An `Event` without an id takes the name it has in the body, as in the statechart's own."""

    @pytest.mark.parametrize("name", [None, "Foo"])
    async def test_takes_the_id_from_its_name(self, sm_runner, name):
        class Order(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                b = State(final=True)
                foo = Event(name=name)
                a.to(b, event=foo)

                def on_foo(self):
                    return "ran"

        assert [event.id for event in Order.events] == ["foo"]
        assert Order.foo.name == (name or "Foo")
        sm = await sm_runner.start(Order)
        assert await sm_runner.send(sm, "foo") == "ran"
        assert sm.configuration_values == {"outer", "b"}

    async def test_event_with_an_id_keeps_it(self, sm_runner):
        class Order(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                b = State(final=True)
                foo = Event(id="submit")
                a.to(b, event=foo)

        assert [event.id for event in Order.events] == ["submit"]
        sm = await sm_runner.start(Order)
        await sm_runner.send(sm, "submit")
        assert "b" in sm.configuration_values

    @pytest.mark.filterwarnings("error")
    async def test_event_with_the_id_of_an_outer_state(self, sm_runner):
        class Order(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                b = State()
                z = Event(name="Zed")
                a.to(b, event=z)

            z = State(final=True)
            leave = outer.to(z)

        sm = await sm_runner.start(Order)
        assert isinstance(Order.z, Event)
        await sm_runner.send(sm, "z")
        assert "b" in sm.configuration_values
        await sm_runner.send(sm, "leave")
        assert sm.states["z"].is_active

    @pytest.mark.parametrize("event", ["foo", "bar", "baz"])
    async def test_list_of_events(self, sm_runner, event):
        class Order(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                b = State(final=True)
                foo = Event(name="Foo")
                bar = Event()
                a.to(b, event=[foo, bar, "baz"])

        assert {event.id for event in Order.events} == {"foo", "bar", "baz"}
        sm = await sm_runner.start(Order)
        await sm_runner.send(sm, event)
        assert "b" in sm.configuration_values

    @pytest.mark.parametrize(
        ("second_name", "after_foo"), [("foo", {"b", "d"}), ("bar", {"b", "c"})]
    )
    async def test_one_event_in_two_bodies(self, sm_runner, second_name, after_foo):
        shared = Event(name="Shared")

        class Order(StateChart):
            class outer(State.Parallel):
                class left(State.Compound):
                    a = State(initial=True)
                    b = State(final=True)
                    foo = shared
                    a.to(b, event=shared)

                class right(State.Compound):
                    c = State(initial=True)
                    d = State(final=True)
                    locals()[second_name] = shared
                    c.to(d, event=shared)

        sm = await sm_runner.start(Order)
        await sm_runner.send(sm, "foo")
        assert sm.configuration_values == {"outer", "left", "right", *after_foo}
        await sm_runner.send(sm, second_name)
        assert sm.configuration_values == {"outer", "left", "right", "b", "d"}

    async def test_named_in_the_outer_body(self, sm_runner):
        shared = Event()

        class Order(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                b = State(final=True)
                a.to(b, event=shared)

            foo = shared

        sm = await sm_runner.start(Order)
        await sm_runner.send(sm, "foo")
        assert "b" in sm.configuration_values

    async def test_without_a_name(self, sm_runner):
        finish = Event()

        class Order(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                b = State(final=True)
                a.to(b, event=[finish, "leave"])

        for event in (finish, "leave"):
            sm = await sm_runner.start(Order)
            await sm_runner.send(sm, event)
            assert "b" in sm.configuration_values
