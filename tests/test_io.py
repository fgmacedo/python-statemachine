"""Tests for statemachine.io module (dictionary-based state machine definitions)."""

import copy
import pickle

import pytest
from statemachine.exceptions import NameClashWarning
from statemachine.io import create_machine_class_from_definition
from statemachine.io.class_factory import _parse_history

from statemachine import Event
from statemachine import State
from statemachine import StateChart


class TestParseHistory:
    def test_history_without_transitions(self):
        """History state with no 'on' or 'transitions' keys."""
        states_instances, events_definitions = _parse_history({"h1": {"type": "shallow"}})
        assert "h1" in states_instances
        assert states_instances["h1"].type.value == "shallow"
        assert events_definitions == {}

    def test_history_with_on_only(self):
        """History state with 'on' events but no 'transitions' key."""
        states_instances, events_definitions = _parse_history(
            {"h1": {"type": "deep", "on": {"restore": [{"target": "s1"}]}}}
        )
        assert "h1" in states_instances
        assert "h1" in events_definitions
        assert "restore" in events_definitions["h1"]


class TestCreateMachineWithEventNameConcat:
    def test_transition_with_both_parent_and_own_event_name(self):
        """Transition inside 'on' dict that also has its own 'event' key concatenates names."""
        sm_cls = create_machine_class_from_definition(
            "TestMachine",
            states={
                "s1": {
                    "initial": True,
                    "on": {
                        "parent_evt": [
                            {"target": "s2", "event": "sub_evt"},
                        ],
                    },
                },
                "s2": {"final": True},
            },
        )
        sm = sm_cls()
        # The concatenated event name "parent_evt sub_evt" gets split into two events
        event_ids = sorted(e.id for e in sm.events)
        assert "parent_evt" in event_ids
        assert "sub_evt" in event_ids


class TestTransitionValidators:
    """A ``validators`` entry in a transition definition must be materialized
    onto the Transition (the explicit-rejection channel), not silently dropped.
    """

    def test_validators_from_definition_run_on_send(self):
        class Rejected(Exception):
            pass

        def reject(*args, **kwargs):
            raise Rejected("not allowed")

        sm_cls = create_machine_class_from_definition(
            "ValidatedMachine",
            states={
                "s1": {
                    "initial": True,
                    "on": {"go": [{"target": "s2", "validators": reject}]},
                },
                "s2": {"final": True},
            },
        )
        sm = sm_cls()

        # Without the validator being materialized, send() would succeed and
        # the machine would land in s2. With it, the validator aborts.
        with pytest.raises(Rejected):
            sm.send("go")
        assert "s1" in sm.configuration_values


class Priority(Event):
    __slots__ = ("level",)

    def __new__(cls, id, level=0):
        event = super().__new__(cls, id)
        event.level = level
        return event

    def __str__(self):
        return f"{self.level}:{self.id}"


def statechart_with(event, **definition):
    """A statechart whose only transition has ``event`` as the value in the definition."""
    return create_machine_class_from_definition(
        "Order",
        states={
            "a": {"initial": True, "transitions": [{"target": "b", "event": event}]},
            "b": {"final": True},
        },
        **definition,
    )


class TestEventObjectsInADefinition:
    async def test_delay(self, sm_runner):
        statechart = statechart_with(Event("timeout", delay=20))
        assert statechart.timeout.delay == 20
        sm = await sm_runner.start(statechart)
        assert sm.timeout.delay == 20
        sm.timeout.put()
        await sm_runner.processing_loop(sm)
        assert sm.configuration_values == {"b"}

    def test_name_and_internal(self):
        statechart = statechart_with(Event("go", name="Go!", internal=True))
        assert (statechart.go.name, statechart.go.internal) == ("Go!", True)

    @pytest.mark.parametrize("name", ["go", "raise_"])
    def test_subclass_of_event(self, name):
        event = Priority(name, level=5)
        statechart = statechart_with(event)
        assert statechart._events[name] is event
        (transition,) = statechart.a.transitions
        assert list(transition.events) == [event]
        assert isinstance(getattr(statechart, name), Event) is (name == "go")

    async def test_list_of_events(self, sm_runner):
        statechart = statechart_with(["go", "run"])
        assert [event.id for event in statechart.events] == ["go", "run"]
        sm = await sm_runner.start(statechart)
        await sm_runner.send(sm, "run")
        assert sm.configuration_values == {"b"}

    def test_event_without_id_that_is_also_an_attribute(self):
        event = Event(name="N")
        statechart = statechart_with(event, go=event)
        assert [(event.id, event.name) for event in statechart.events] == [("go", "N")]
        (transition,) = statechart.a.transitions
        assert [event.id for event in transition.events] == ["go"]

    async def test_empty_event_on_an_initial_transition(self, sm_runner):
        statechart = create_machine_class_from_definition(
            "Order",
            states={
                "a": {
                    "initial": True,
                    "states": {"i": {"final": True}, "j": {"final": True}},
                    "transitions": [{"target": "j", "initial": True, "event": ""}],
                }
            },
            validate_trap_states=False,
            validate_disconnected_states=False,
        )
        sm = await sm_runner.start(statechart)
        assert "j" in sm.configuration_values


@pytest.mark.parametrize("name", ["send", "name"])
async def test_event_of_a_history_state_leaves_the_library_attribute(sm_runner, name):
    statechart = create_machine_class_from_definition(
        "Order",
        states={
            "c": {
                "initial": True,
                "states": {"x": {"initial": True, "on": {"n": [{"target": "y"}]}}, "y": {}},
                "history": {"h": {"on": {name: [{"target": "y"}]}}},
                "on": {"out": [{"target": "o"}]},
            },
            "o": {"on": {"back": [{"target": "h"}]}},
        },
        validate_trap_states=False,
    )

    class Special(statechart): ...

    for cls in (statechart, Special):
        assert not isinstance(getattr(cls, name), Event)
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "out")
        assert sm.configuration_values == {"o"}


class TestEventReusedInAClassBody:
    """A class body that names an event asks for its shortcut, wherever the object comes from."""

    def declare(self, event):
        with pytest.warns(NameClashWarning, match="Event 'raise_' of Order replaces"):

            class Order(StateChart):
                a = State(initial=True)
                b = State(final=True)
                a.to(b, event=event)

        assert Order.raise_ is Order._events["raise_"]
        sm = Order()
        sm.raise_()
        assert sm.configuration_values == {"b"}

    @pytest.mark.parametrize(
        "reuse", [lambda e: e, copy.copy, copy.deepcopy, lambda e: pickle.loads(pickle.dumps(e))]
    )
    def test_event_of_a_document(self, reuse):
        document = statechart_with("raise_")
        assert not isinstance(document.raise_, Event)
        self.declare(reuse(document.events[0]))
        self.declare(reuse(document.a.transitions[0].events._items[0]))

    def test_event_that_a_subclass_added_to_an_inherited_state(self):
        class Base(StateChart):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)

        with pytest.warns(NameClashWarning):

            class Special(Base):
                Base.b.to.itself(event="raise_")

        self.declare(Special.raise_)

    def test_the_event_object_is_the_one_registered(self):
        event = Priority("raise_", level=3)
        with pytest.warns(NameClashWarning):

            class Order(StateChart):
                a = State(initial=True)
                b = State(final=True)
                a.to(b, event=event)

        assert Order.raise_ is event
