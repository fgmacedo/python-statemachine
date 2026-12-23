import warnings

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import NameClashWarning
from statemachine.factory import _BUILD_CALLS
from statemachine.factory import _REGISTERS_STATES
from statemachine.factory import StateMachineMetaclass
from statemachine.io import create_machine_class_from_definition
from statemachine.states import States

from statemachine import State
from statemachine import StateChart


def build(name=None, value=None, bases=(StateChart,)):
    a, z = State(initial=True), State(final=True)
    attrs = {"a": a, "z": z, "go": a.to(z)}
    if name:
        attrs[name] = value
    return StateMachineMetaclass("Order", bases, attrs)


class TestMethodNamedLikeABuildMethod:
    """The metaclass calls these on the class, where a method of the user hides them."""

    @pytest.mark.parametrize("name", sorted({*_BUILD_CALLS, *_REGISTERS_STATES}))
    def test_method_that_takes_an_argument_is_an_error(self, name):
        def method(self, one, two, three): ...

        with pytest.raises(InvalidDefinition, match=rf"The method '{name}' of Order .*Rename it"):
            build(name, method)

    @pytest.mark.parametrize(
        "name",
        sorted(
            {name for name, call in _BUILD_CALLS.items() if call != (1, ())} | _REGISTERS_STATES
        ),
    )
    def test_method_without_arguments_is_an_error(self, name):
        with pytest.raises(InvalidDefinition, match=f"The method '{name}' of Order"):
            build(name, lambda self: None)

    @pytest.mark.parametrize(
        "name",
        [
            "_initials_by_document_order",
            "add_inherited",
            "events",
            "_get_initial_configuration",
        ],
    )
    def test_method_that_builds_today_still_builds(self, name):
        build(name, lambda self: None)

    def test_the_metaclass_has_every_method(self):
        functions = {k for k, v in vars(StateMachineMetaclass).items() if callable(v)}
        assert {*_BUILD_CALLS, *_REGISTERS_STATES} <= functions

    def test_classmethod_is_a_deliberate_override(self):
        calls = []
        build("_check", classmethod(lambda cls: calls.append(cls.__name__)))
        assert calls == ["Order"]

    def test_engine_hook_is_a_deliberate_override(self):
        class Order(StateChart):
            a = State(initial=True, final=True)

            def _get_engine(self):
                self.asked = True
                return super()._get_engine()

        assert Order().asked

    def test_add_event_on_a_chart_without_events(self):
        class Calendar(StateChart):
            a = State(initial=True)
            b = State(final=True)
            a.to(b)

            def add_event(self, title):
                return title

        sm = Calendar()
        assert sm.add_event("standup") == "standup"
        assert sm.configuration_values == {"b"}

    @pytest.mark.parametrize("inherited", [True, False])
    def test_add_event_with_events_that_no_attribute_names(self, inherited):
        def add_event(self, title): ...

        a, z = State(initial=True), State(final=True)
        a.to(z, event="go")
        states = {"a": a, "z": z}
        bases = (StateChart,)
        if inherited:
            bases, states = (StateMachineMetaclass("Base", bases, states),), {}
        with pytest.raises(InvalidDefinition, match="The method 'add_event' of Order"):
            StateMachineMetaclass("Order", bases, {**states, "add_event": add_event})

    def test_add_from_attributes_where_the_states_are_inherited(self):
        base = build()
        sm = StateMachineMetaclass("Order", (base,), {"add_from_attributes": lambda self: None})()
        sm.send("go")
        assert sm.configuration_values == {"z"}

    def test_inherited_from_a_mixin(self):
        class Mixin:
            def _setup(self): ...

        with pytest.raises(InvalidDefinition, match="'_setup' of Order"):
            build(bases=(Mixin, StateChart))

    def test_abstract_chart_fails_only_where_it_gets_states(self):
        class Base(StateChart):
            def _check(self): ...

        with pytest.raises(InvalidDefinition, match="'_check' of Order"):
            build(bases=(Base,))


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
