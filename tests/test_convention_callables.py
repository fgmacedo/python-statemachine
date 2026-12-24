"""A naming convention binds methods; an explicit reference also reads attributes."""

from types import SimpleNamespace

import pytest
from statemachine.contrib.diagram import DotGraphMachine

from statemachine import State
from statemachine import StateChart


class Ticket:
    def __init__(self):
        self.state = None
        self.on_hold = False
        self.on_transition = "data"
        self.on_enter_held = "data"
        self.reads = 0

    @property
    def before_hold(self):
        return "from property"

    @property
    def read_twice(self):
        self.reads += 1
        return self.reads >= 2


class Desk(StateChart):
    open = State(initial=True)
    held = State(final=True)
    hold = open.to(held)


class TestConventionIgnoresData:
    async def test_on_the_model(self, sm_runner):
        sm = await sm_runner.start(Desk, model=Ticket())

        assert await sm_runner.send(sm, "hold") is None
        assert sm.configuration_values == {"held"}

    async def test_on_a_listener(self, sm_runner):
        sm = await sm_runner.start(Desk, listeners=[Ticket()])

        assert await sm_runner.send(sm, "hold") is None

    async def test_on_the_statechart(self, sm_runner):
        class DataDesk(Desk):
            on_hold = False
            prepare_event = {"ignored": True}

        sm = await sm_runner.start(DataDesk)

        assert await sm_runner.send(sm, "hold") is None

    async def test_data_does_not_hide_a_method_of_another_object(self, sm_runner):
        class MethodDesk(Desk):
            def on_hold(self):
                return "from method"

        sm = await sm_runner.start(MethodDesk, model=Ticket())

        assert await sm_runner.send(sm, "hold") == "from method"

    async def test_callable_stored_in_an_attribute_is_bound(self, sm_runner):
        ticket = Ticket()
        ticket.on_hold = lambda event: f"called for {event}"
        sm = await sm_runner.start(Desk, model=ticket)

        assert await sm_runner.send(sm, "hold") == "called for hold"

    def test_diagram_of_the_class_lists_methods_only(self):
        class DataDesk(Desk):
            on_enter_held = "data"

            def on_exit_open(self):
                """Only its name matters."""

        dot = DotGraphMachine(DataDesk)().to_string()

        assert "on_exit_open" in dot
        assert "on_enter_held" not in dot

    def test_diagram_of_the_class_shows_descriptors(self):
        class Broken:
            def __get__(self, instance, owner):
                raise ValueError("needs an instance")

        class DescriptorDesk(Desk):
            on_exit_open = Broken()

            @property
            def on_enter_held(self):
                return lambda: "ran"

        dot = DotGraphMachine(DescriptorDesk)().to_string()

        assert "on_exit_open" in dot
        assert "on_enter_held" in dot

    async def test_property_returning_a_callable_is_bound(self, sm_runner):
        class PropertyDesk(Desk):
            @property
            def on_hold(self):
                return lambda: "ran"

        sm = await sm_runner.start(PropertyDesk)

        assert await sm_runner.send(sm, "hold") == "ran"


class TestExplicitReferenceReadsData:
    async def test_cond_reads_the_attribute_on_each_event(self, sm_runner):
        class C(StateChart):
            a = State(initial=True)
            b = State(final=True)
            hold = a.to(b, cond="on_hold")

        ticket = Ticket()
        sm = await sm_runner.start(C, model=ticket)

        await sm_runner.send(sm, "hold")
        assert sm.configuration_values == {"a"}

        ticket.on_hold = True
        await sm_runner.send(sm, "hold")
        assert sm.configuration_values == {"b"}

    async def test_cond_reads_the_property_on_each_event(self, sm_runner):
        class C(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b, cond="read_twice")

        ticket = Ticket()
        sm = await sm_runner.start(C, model=ticket)
        ticket.reads = 0

        await sm_runner.send(sm, "go")
        assert sm.configuration_values == {"a"}

        await sm_runner.send(sm, "go")
        assert sm.configuration_values == {"b"}

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            pytest.param("note", "from attribute", id="free-name"),
            pytest.param("on_hold", "on hold since monday", id="convention-name"),
        ],
    )
    async def test_on_reads_the_attribute(self, sm_runner, name, expected):
        class C(StateChart):
            a = State(initial=True)
            b = State(final=True)
            hold = a.to(b, on=name)

        ticket = SimpleNamespace(state=None, note="from attribute", on_hold=False)
        sm = await sm_runner.start(C, model=ticket)
        ticket.on_hold = "on hold since monday"

        assert await sm_runner.send(sm, "hold") == expected
