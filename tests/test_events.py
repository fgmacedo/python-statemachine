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


class TestEventBindingAndAliases:
    """Event metadata, alias collision checks, duplicate binding, and post-class decoration."""

    def test_decorating_compiled_event_outside_class_body_rejected(self):
        class Simple(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        with pytest.raises(InvalidDefinition, match="outside a class body"):

            @Simple.go.on
            def late_cb(self):
                pass

        with pytest.raises(InvalidDefinition, match="outside a class body"):

            @Event("standalone").on
            def late_standalone(self):
                pass

    def test_event_with_space_separated_id_splits_and_preserves_metadata(self):
        class SpaceEv(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = Event(a.to(b), id="ev1 ev2", delay=50, name="Go")

        assert [(e.id, e.name, e.delay) for e in SpaceEv.events] == [
            ("ev1", "Go", 50),
            ("ev2", "Go", 50),
        ]

    def test_nested_event_alias_clashing_with_top_level_method_or_state_rejected(self):
        with pytest.raises(InvalidDefinition, match="clashes with 'my_action'"):

            class ChartMethodClash(StateChart):
                a = State(initial=True)
                b = State(final=True)

                def my_action(self):
                    return "top"

                class c(State.Compound):
                    x = State(initial=True)
                    y = State(final=True)
                    my_action = Event(x.to(y), id="real_go")

                enter_c = a.to(c)
                exit_c = c.to(b)

        with pytest.raises(InvalidDefinition, match="clashes with 'a'"):

            class ChartStateClash(StateChart):
                a = State(initial=True)
                b = State(final=True)

                class c(State.Compound):
                    x = State(initial=True)
                    y = State(final=True)
                    a = Event(x.to(y), id="real_go")

                enter_c = a.to(c)
                exit_c = c.to(b)

    def test_send_with_alias_name_does_not_inherit_target_event_delay(self):
        class Door(StateChart):
            opened = State(initial=True)
            closed = State(final=True)
            shut = Event(opened.to(closed), id="door.shut", delay=5000)

        sm = Door()
        sm.send("shut")
        assert set(sm.configuration_values) == {"opened"}

    def test_duplicate_history_default_and_duplicate_event_binding_deduplicated(self):
        from statemachine import HistoryState

        class EdgeDeclarations(StateChart):
            a = State(initial=True)
            b = State()
            c = State(final=True)
            h = HistoryState()
            d1 = d2 = h.to(a)

            t = a.to(b)
            e1 = Event(t, id="go")
            e2 = Event(t, id="go")

            ev = Event()
            b.to(c, event=["finish  extra", ev])
            finish = ev
            back = b.to(h)

        assert len(EdgeDeclarations.h.transitions) == 1
        assert {e.id for e in EdgeDeclarations.events} == {
            "t",
            "go",
            "finish",
            "extra",
            "ev",
            "back",
        }

    def test_inherited_event_without_explicit_delay_does_not_conflict_in_subclass(self):
        class Base(StateChart):
            a = State(initial=True)
            b = State()
            c = State(final=True)
            go = a.to(b)
            finish = b.to(c)

        class Sub(Base):
            extra = Event(Base.b.to(Base.c), id="go", delay=10)
            also = Base.a.to(Base.c, event=Base.go)

        assert Sub._events["go"].delay == 10

    def test_empty_event_id_rejected(self):
        with pytest.raises(InvalidDefinition, match="cannot have an empty id"):

            class EmptyEventId(StateChart):
                a = State(initial=True)
                b = State(final=True)
                go = Event(a.to(b), id="   ")

    def test_event_split_preserves_delay_and_internal(self):
        parts = Event("ev1 ev2", delay=25).split()
        assert [(e.id, e.delay, e.internal) for e in parts] == [
            ("ev1", 25, False),
            ("ev2", 25, False),
        ]
        parts_internal = Event("i1 i2", internal=True).split()
        assert [(e.id, e.delay, e.internal) for e in parts_internal] == [
            ("i1", 0, True),
            ("i2", 0, True),
        ]
