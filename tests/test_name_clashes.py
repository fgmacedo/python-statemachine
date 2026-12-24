import warnings
from inspect import isawaitable
from types import FunctionType

import pytest
from statemachine.exceptions import NameClashWarning
from statemachine.factory import StateMachineMetaclass
from statemachine.io import create_machine_class_from_definition
from statemachine.states import States

from statemachine import Event
from statemachine import State
from statemachine import StateChart


def build(name=None, value=None, bases=(StateChart,)):
    a, z = State(initial=True), State(final=True)
    attrs = {"a": a, "z": z, "go": a.to(z)}
    if name:
        attrs[name] = value
    return StateMachineMetaclass("Order", bases, attrs)


BUILD_STEPS = [
    "_STATECHART_RE",
    "_check",
    "_check_disconnected_state",
    "_check_final_states",
    "_check_reachable_final_states",
    "_check_trap_states",
    "_collect_class_listeners",
    "_expand_docstring",
    "_initials_by_document_order",
    "_setup",
    "_single_initial_state",
    "_update_event_references",
    "_warn_deprecated_attributes",
    "add_event",
    "add_from_attributes",
    "add_inherited",
    "add_state",
]


@pytest.mark.filterwarnings("error::statemachine.exceptions.NameClashWarning")
@pytest.mark.parametrize("name", BUILD_STEPS)
class TestNamesOfTheStepsThatBuildAChart:
    """The steps are not looked up on the chart, so every one of these names is free."""

    async def test_state(self, sm_runner, name):
        a, target, z = State(initial=True), State(), State(final=True)
        attrs = {"a": a, name: target, "z": z, "go": a.to(target), "end": target.to(z)}
        sm = await sm_runner.start(StateMachineMetaclass("Order", (StateChart,), attrs))
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {name}
        assert getattr(sm, name).is_active

    async def test_nested_state(self, sm_runner, name):
        class Order(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                target = locals()[name] = State()
                go = a.to(target)
                del target

        sm = await sm_runner.start(Order)
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"outer", name}
        assert getattr(sm, name).is_active
        assert getattr(sm.outer, name).is_active

    async def test_event(self, sm_runner, name):
        a, z = State(initial=True), State(final=True)
        chart = StateMachineMetaclass("Order", (StateChart,), {"a": a, "z": z, name: a.to(z)})
        sm = await sm_runner.start(chart)
        result = getattr(sm, name)()
        if isawaitable(result):
            await result
        assert set(sm.configuration_values) == {"z"}

    async def test_nested_event(self, sm_runner, name):
        class Order(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                z = State(final=True)
                locals()[name] = a.to(z)

        sm = await sm_runner.start(Order)
        await sm_runner.send(sm, name)
        assert set(sm.configuration_values) == {"outer", "z"}

    async def test_method(self, sm_runner, name):
        def method(self, one, two="b"):
            return one + two

        class Base(StateChart): ...

        setattr(Base, name, method)
        for chart in (build(name, method), build(bases=(Base,))):
            sm = await sm_runner.start(chart)
            assert getattr(sm, name)("a") == "ab"

    async def test_helper_of_a_nested_body(self, sm_runner, name):
        class Order(StateChart):
            catch_errors_as_events = False

            class outer(State.Compound):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b, on="call_helper")
                locals()[name] = lambda self: "helper"

                def call_helper(self):
                    return getattr(self, name)()

            z = State(final=True)
            end = outer.to(z, on=name)

        sm = await sm_runner.start(Order)
        assert await sm_runner.send(sm, "go") == "helper"
        assert await sm_runner.send(sm, "end") == "helper"


class TestStepsCalledOnTheClass:
    def test_add_state_and_add_event(self):
        chart = build()
        extra = State()
        extra.to(chart.a, event="back")
        chart.add_state("extra", extra)
        assert chart.states["extra"] is extra
        assert chart.extra is extra
        assert chart.back.id == "back"
        chart.add_event(Event(id="more"))
        assert isinstance(chart.more, Event)

    def test_add_inherited_and_add_from_attributes(self):
        class Empty(StateChart): ...

        b, c = State(), State()
        Empty.add_inherited((build(),))
        Empty.add_from_attributes({"b": b, "c": c, "walk": b.to(c)})
        assert [state.id for state in Empty.states] == ["a", "z", "b", "c"]
        assert [event.id for event in Empty.events] == ["go", "walk"]


def test_no_step_is_looked_up_on_the_class():
    def fail(*args, **kwargs):
        raise AssertionError("a method of the chart was called as a step")

    steps = {
        name
        for name, value in vars(StateMachineMetaclass).items()
        if isinstance(value, (FunctionType, staticmethod)) and not name.startswith("__")
    }
    a, z = State(initial=True), State(final=True)
    base = StateMachineMetaclass("Base", (StateChart,), dict.fromkeys(steps, fail))
    chart = StateMachineMetaclass("Order", (base,), {"a": a, "z": z, "go": a.to(z)})
    assert {"_check", "_warn_deprecated_attributes", "add_state"} <= steps
    assert [state.id for state in chart.states] == ["a", "z"]


async def test_sub_metaclass_that_overrides_steps(sm_runner):
    calls = []

    class Meta(StateMachineMetaclass):
        def add_state(cls, id, state):
            calls.append((cls.__name__, "add_state", id))
            super().add_state(id, state)

        def add_event(cls, event, old_event=None):
            calls.append((cls.__name__, "add_event", event.id))
            super().add_event(event, old_event)

        def _check(cls):
            calls.append((cls.__name__, "_check"))
            super()._check()

    class Order(StateChart, metaclass=Meta):
        class outer(State.Compound):
            a = State(initial=True)
            add_state = State(final=True)
            go = a.to(add_state)

        def _check(self):
            return "mine"

    class Special(Order): ...

    build = [
        ("add_state", "outer"),
        ("add_state", "a"),
        ("add_event", "go"),
        ("add_state", "add_state"),
        ("add_event", "go"),
        ("_check",),
    ]
    for chart in (Order, Special):
        mine = [call[1:] for call in calls if call[0] == chart.__name__]
        assert list(dict.fromkeys(mine)) == list(dict.fromkeys(build))
        sm = await sm_runner.start(chart)
        await sm_runner.send(sm, "go")
        assert sm.add_state.is_active
        assert sm._check() == "mine"


class TestHelperOfANestedBodyNamedLikeTheLibrary:
    """It keeps to its body, and the library attribute stays."""

    @pytest.mark.parametrize(
        "name",
        ["send", "raise_", "enabled_events", "add_listener", "is_terminated", "model", "__str__"],
    )
    def test_warns(self, name):
        with pytest.warns(NameClashWarning) as caught:

            class Order(StateChart):
                class outer(State.Compound):
                    a = State(initial=True)
                    locals()[name] = lambda self: "helper"

        assert [str(w.message) for w in caught] == [
            f"The function {name!r} in the body of 'outer' has the name of a library attribute, "
            f"so Order gets no {name!r} shortcut. Only the states inside 'outer' find it by name."
        ]
        assert caught[0].filename == __file__
        assert name not in vars(Order)

    @pytest.mark.filterwarnings("error::statemachine.exceptions.NameClashWarning")
    @pytest.mark.parametrize("name", ["listeners", "validate_trap_states"])
    def test_name_that_no_machine_has_is_shared(self, name):
        class Order(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                locals()[name] = lambda self: "helper"

        assert getattr(Order(), name)() == "helper"
        assert Order().active_listeners == []


@pytest.mark.filterwarnings("error::statemachine.exceptions.NameClashWarning")
class TestDundersOfANestedBody:
    @pytest.mark.parametrize("name", ["__log__", "__call__", "__len__", "__enter__", "___"])
    async def test_are_shared_like_any_other_name(self, name, sm_runner):
        class Order(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b, on=name)
                locals()[name] = lambda self: 1

        sm = await sm_runner.start(Order)
        assert await sm_runner.send(sm, "go") == 1
        assert getattr(sm, name)() == 1

    def test_annotations_are_not_a_callback(self):
        class Order(StateChart):
            total: int = 0

            class first(State.Compound):
                note: str = ""
                a: State = State(initial=True)

            class second(State.Compound):
                note: str = ""
                b: State = State(initial=True)

            go = first.to(second)

        assert Order.first._scoped_callbacks == {}
        assert Order.__annotations__ == {"total": int}
        assert Order().configuration_values == {"first", "a"}


def test_engine_hook_is_a_deliberate_override():
    class Order(StateChart):
        a = State(initial=True, final=True)

        def _get_engine(self):
            self.asked = True
            return super()._get_engine()

    assert Order().asked


class TestOverwrittenAttribute:
    @pytest.mark.parametrize(("key", "actual"), [("name", "Order"), ("id", "order")])
    def test_plain_value(self, key, actual):
        with pytest.warns(NameClashWarning) as caught:
            chart = build(key, "mine")
        assert getattr(chart, key) == actual
        assert [str(w.message) for w in caught] == [
            f"The attribute {key!r} in the body of Order has no effect: the library sets it "
            "from the class name. Rename it."
        ]
        assert caught[0].filename == __file__

    @pytest.mark.filterwarnings("error")
    def test_states_attribute_is_exempt(self):
        class Order(StateChart):
            states = States({"a": State(initial=True), "z": State(final=True)})
            go = states.a.to(states.z)

        assert Order.states["a"].initial

    @pytest.mark.filterwarnings("error")
    def test_annotation_is_not_a_value(self):
        class Order(StateChart):
            name: str
            a = State(initial=True, final=True)

        assert Order.name == "Order"

    def test_state_and_event_have_their_own_message(self):
        with pytest.warns(NameClashWarning) as caught:

            class Order(StateChart):
                a = State(initial=True)
                name = State(final=True)  # type: ignore[assignment]
                id = a.to(name)  # type: ignore[assignment, arg-type]

        assert all("replaces the library attribute" in str(w.message) for w in caught)
        assert len(caught) == 2


class TestGuardThatIsAnEvent:
    @pytest.mark.parametrize(
        "guard", [{"cond": "ready"}, {"unless": "ready"}, {"cond": "paid and not ready"}]
    )
    def test_warns(self, guard):
        with pytest.warns(NameClashWarning) as caught:

            class Order(StateChart):
                paid = True
                a = State(initial=True)
                b = State()
                z = State(final=True)
                ready = a.to(b)
                go = a.to(z, **guard) | b.to(z)

        assert [str(w.message) for w in caught] == [
            "The guard 'ready' of Order is also an event: evaluating the guard may send the "
            "event. Rename one of them."
        ]
        assert caught[0].filename == __file__

    def test_subclass_does_not_repeat_it(self):
        with pytest.warns(NameClashWarning):

            class Base(StateChart):
                a = State(initial=True)
                z = State(final=True)
                ready = a.to(z)
                go = a.to(z, cond="ready")

        with warnings.catch_warnings():
            warnings.simplefilter("error")

            class Order(Base): ...

        assert Order().configuration_values == {"a"}

    @pytest.mark.filterwarnings("error")
    def test_a_guard_that_is_not_an_event(self):
        class Order(StateChart):
            is_ready = True
            a = State(initial=True)
            z = State(final=True)
            ready = a.to(z, cond="is_ready")

        sm = Order()
        sm.send("ready")
        assert sm.configuration_values == {"z"}

    @pytest.mark.filterwarnings("error")
    async def test_a_guard_declared_in_the_nested_body(self, sm_runner):
        class Order(StateChart):
            class review(State.Compound):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b, cond="ready")

                def ready(self):
                    return False

            z = State(final=True)
            ready = review.to(z)

        sm = await sm_runner.start(Order)
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"review", "a"}
        await sm_runner.send(sm, "ready")
        assert set(sm.configuration_values) == {"z"}

    def test_an_event_without_shortcut_does_not_answer_the_guard(self):
        with pytest.warns(NameClashWarning) as caught:

            class Order(StateChart):
                a = State(initial=True)
                z = State(final=True)
                configuration = a.to(z)  # type: ignore[assignment]
                go = a.to(z, cond="configuration")

        assert len(caught) == 1
        assert "no 'configuration' shortcut" in str(caught[0].message)

    @pytest.mark.filterwarnings("error")
    def test_definition_as_data_does_not_warn(self):
        chart = create_machine_class_from_definition(
            "Order",
            id="ignored",
            states={
                "a": {
                    "initial": True,
                    "on": {
                        "ready": [{"target": "z"}],
                        "go": [{"target": "z", "cond": "ready"}],
                    },
                },
                "z": {"final": True},
            },
        )
        assert chart.id == "order"
