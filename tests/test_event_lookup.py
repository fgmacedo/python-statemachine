"""Events are found by id, whatever the machine attribute of that name holds."""

from enum import Enum
from inspect import isawaitable

import pytest

from statemachine import Event
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine

SHADOWED_BY_THE_LIBRARY = ["model", "state_field", "initial_state", "final_states"]


async def settle(result):
    return await result if isawaitable(result) else result


def build_statechart(event_id):
    start = State(initial=True)
    end = State(final=True)

    def on_transition(self, event):
        return event.id, event.name

    return type(StateChart)(
        "Task",
        (StateChart,),
        {
            "start": start,
            "end": end,
            event_id: Event(start.to(end), name="Declared name"),
            "on_transition": on_transition,
        },
    )


@pytest.mark.filterwarnings("ignore::statemachine.exceptions.NameClashWarning")
@pytest.mark.parametrize("event_id", SHADOWED_BY_THE_LIBRARY)
class TestEventNamedLikeLibraryAttribute:
    async def test_send(self, sm_runner, event_id):
        sm = await sm_runner.start(build_statechart(event_id))

        assert await sm_runner.send(sm, event_id) == (event_id, "Declared name")
        assert sm.configuration_values == {"end"}

    async def test_queries(self, sm_runner, event_id):
        sm = await sm_runner.start(build_statechart(event_id))
        declared = [(event_id, "Declared name")]

        assert [(e.id, e.name) for e in sm.events] == declared
        assert [(e.id, e.name) for e in sm.allowed_events] == declared
        assert [(e.id, e.name) for e in await settle(sm.enabled_events())] == declared

    async def test_queries_return_bound_events(self, sm_runner, event_id):
        sm = await sm_runner.start(build_statechart(event_id))

        [event] = sm.allowed_events
        await settle(event())

        assert sm.configuration_values == {"end"}

    async def test_bind_events_to(self, sm_runner, event_id):
        class Target:
            pass

        sm = await sm_runner.start(build_statechart(event_id))
        target = Target()
        sm.bind_events_to(target)

        await settle(getattr(target, event_id)())

        assert sm.configuration_values == {"end"}


@pytest.mark.filterwarnings("ignore::statemachine.exceptions.NameClashWarning")
async def test_event_named_send(sm_runner):
    """The attribute is the event, so only the calls that do not go through it are checked."""
    sm = await sm_runner.start(build_statechart("send"))

    assert [e.id for e in sm.events] == ["send"]
    assert [e.id for e in sm.allowed_events] == ["send"]
    assert [e.id for e in await settle(sm.enabled_events())] == ["send"]

    assert await settle(StateChart.send(sm, "send")) == ("send", "Declared name")
    assert sm.configuration_values == {"end"}


async def test_events_ignore_an_instance_attribute_of_the_same_name(sm_runner):
    class Shop(StateChart):
        closed = State(initial=True)
        opened = State(final=True)
        unlock = closed.to(opened)

        def __init__(self, **kwargs):
            self._events = ["user data"]
            super().__init__(**kwargs)

    sm = await sm_runner.start(Shop)
    sm.unlock = "user data"

    assert [e.id for e in sm.events] == ["unlock"]
    await sm_runner.send(sm, "unlock")
    assert sm.configuration_values == {"opened"}


@pytest.mark.parametrize("name", ["configuration", "closed", "on_unlock", "model"])
@pytest.mark.parametrize("base", [StateChart, StateMachine])
async def test_attribute_that_is_not_an_event_is_an_unknown_event(sm_runner, base, name):
    class Shop(base):
        closed = State(initial=True)
        opened = State(final=True)
        unlock = closed.to(opened)

        def on_unlock(self):
            """Only its name matters."""

    sm = await sm_runner.start(Shop)

    if base is StateMachine:
        with pytest.raises(sm.TransitionNotAllowed):
            await sm_runner.send(sm, name)
    else:
        assert await sm_runner.send(sm, name) is None
    assert sm.configuration_values == {"closed"}


async def test_send_string_enum_member_uses_the_declaration(sm_runner):
    class Command(str, Enum):
        UNLOCK = "unlock"

        __str__ = str.__str__

    class Shop(StateChart):
        closed = State(initial=True)
        opened = State(final=True)
        unlock = Event(closed.to(opened), name="Unlock the door")

        def on_unlock(self, event):
            return event.name

    sm = await sm_runner.start(Shop)

    assert await sm_runner.send(sm, Command.UNLOCK) == "Unlock the door"


async def test_send_rejects_an_id_that_is_not_a_string(sm_runner):
    sm = await sm_runner.start(build_statechart("go"))

    with pytest.raises(TypeError):
        await sm_runner.send(sm, None)


async def test_event_declared_only_by_a_subclass_sharing_the_state(sm_runner):
    class Shop(StateChart):
        closed = State(initial=True)
        opened = State(final=True)
        unlock = closed.to(opened)

    class ShopWithBell(Shop):
        ring = Shop.closed.to.itself(internal=True)

    sm = await sm_runner.start(Shop)

    assert not hasattr(sm, "allowed_events")
    with pytest.raises(AttributeError, match="'Shop' object has no attribute 'ring'"):
        sm.allowed_events  # noqa: B018
    with pytest.raises(AttributeError, match="'Shop' object has no attribute 'ring'"):
        await settle(sm.enabled_events())

    sm = await sm_runner.start(ShopWithBell)

    assert [e.id for e in sm.allowed_events] == ["unlock", "ring"]
    assert [e.id for e in await settle(sm.enabled_events())] == ["unlock", "ring"]


async def test_event_declared_only_by_a_subclass_and_named_like_an_attribute(sm_runner):
    class Shop(StateChart):
        closed = State(initial=True)
        opened = State(final=True)
        unlock = closed.to(opened)

        def ring(self):
            """Only its name matters."""

    class ShopWithBell(Shop):
        ring = Shop.closed.to.itself(internal=True)

    sm = await sm_runner.start(Shop)

    assert sm.allowed_events == ["unlock", sm.ring]
    assert await settle(sm.enabled_events()) == ["unlock", sm.ring]
    assert ShopWithBell.ring.id == "ring"
