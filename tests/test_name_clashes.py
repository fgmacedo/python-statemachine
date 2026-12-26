import gc
import linecache
import warnings
import weakref
from enum import Enum
from functools import wraps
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
from statemachine import class_body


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
class TestNamesOfTheStepsThatBuildAStatechart:
    """The steps are not looked up on the statechart, so every one of these names is free."""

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
        statechart = StateMachineMetaclass("Order", (StateChart,), {"a": a, "z": z, name: a.to(z)})
        sm = await sm_runner.start(statechart)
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
        for statechart in (build(name, method), build(bases=(Base,))):
            sm = await sm_runner.start(statechart)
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
        statechart = build()
        extra = State()
        extra.to(statechart.a, event="back")
        statechart.add_state("extra", extra)
        assert statechart.states["extra"] is extra
        assert statechart.extra is extra
        assert statechart.back.id == "back"
        statechart.add_event(Event(id="more"))
        assert isinstance(statechart.more, Event)

    def test_add_inherited_and_add_from_attributes(self):
        class Empty(StateChart): ...

        b, c = State(), State()
        Empty.add_inherited((build(),))
        Empty.add_from_attributes({"b": b, "c": c, "walk": b.to(c)})
        assert [state.id for state in Empty.states] == ["a", "z", "b", "c"]
        assert [event.id for event in Empty.events] == ["go", "walk"]

    @pytest.mark.parametrize("name", ["raise_", "name"])
    async def test_an_event_replaces_a_library_attribute(self, sm_runner, name):
        statechart = build()
        statechart.add_event(Event(statechart.a.to(statechart.z), id=name))
        assert vars(statechart)[name] is statechart._events[name]
        sm = await sm_runner.start(statechart)
        await sm_runner.send(sm, name)
        assert set(StateChart.configuration_values.fget(sm)) == {"z"}

    def test_a_kept_library_attribute_stays(self):
        statechart = build()
        statechart.add_event(Event(id="configuration"))
        assert isinstance(statechart.configuration, property)
        assert "configuration" in [event.id for event in statechart.events]

    def test_add_state_with_library_names(self):
        statechart = build()
        extra = State()
        extra.to(statechart.a, event="is_terminated")
        statechart.add_state("raise_", extra)
        assert isinstance(statechart.is_terminated, Event)
        assert statechart().raise_ == extra

    @pytest.mark.filterwarnings("ignore::statemachine.exceptions.NameClashWarning")
    def test_add_inherited_with_library_names(self):
        a, z = State(initial=True), State(final=True)
        attrs = {"a": a, "z": z, "raise_": a.to(z), "configuration": a.to(z)}
        base = StateMachineMetaclass("Base", (StateChart,), attrs)

        class Empty(StateChart): ...

        Empty.add_inherited((base,))
        assert isinstance(Empty.raise_, Event)
        assert isinstance(Empty.configuration, property)

    def test_add_from_attributes_with_library_names(self):
        statechart = build()
        go = statechart.a.to(statechart.z)
        statechart.add_from_attributes({"raise_": go, "name": Event(go, id="other")})
        assert statechart.raise_ is statechart._events["raise_"]
        assert statechart.name is statechart.other

    def test_initials_without_a_parent(self):
        statechart = build()
        extra = State()
        statechart._initials_by_document_order([extra])
        assert extra.initial


@pytest.mark.filterwarnings("error::statemachine.exceptions.NameClashWarning")
@pytest.mark.parametrize("name", BUILD_STEPS)
@pytest.mark.parametrize("source", ["states", "enum", "document"])
async def test_state_named_like_a_step_is_on_the_class(sm_runner, name, source):
    if source == "document":
        base = create_machine_class_from_definition(
            "Base",
            states={"a": {"initial": True, "on": {"go": [{"target": name}]}}, name: {}},
            validate_trap_states=False,
        )
    else:
        if source == "enum":
            steps = Enum("Steps", ["a", name])
            states = States.from_enum(steps, initial=steps["a"])
        else:
            states = States({"a": State(initial=True), name: State()})
        a, target = states
        body = {"_": states, "go": a.to(target), "validate_trap_states": False}
        base = StateMachineMetaclass("Base", (StateChart,), body)

    step = getattr(base, name)
    assert step is base.states_map[step.value]

    class Order(base):
        x = State(final=True)
        end = step.to(x)

    assert getattr(Order, name) is step
    sm = await sm_runner.start(Order)
    await sm_runner.send(sm, "go")
    assert getattr(sm, name).is_active
    await sm_runner.send(sm, "end")
    assert set(sm.configuration_values) == {"x"}


def test_method_named_like_a_step_is_not_replaced_by_a_state():
    a, target = State(initial=True), State(final=True)
    states = States({"a": a, "_check": target})

    class Order(StateChart):
        _ = states
        go = a.to(target)

        def _check(self):
            return "mine"

    assert Order._check(None) == "mine"


class TestSubMetaclass:
    @pytest.fixture()
    def base(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NameClashWarning)

            class Base(StateChart):
                a = State(initial=True)
                z = State(final=True)
                raise_ = a.to(z)
                go = a.to(z)

        return Base

    def test_that_skips_an_inherited_event(self, base):
        class Meta(StateMachineMetaclass):
            def add_event(cls, event, old_event=None):
                if event.id != "raise_":
                    super().add_event(event, old_event)

        class Order(base, metaclass=Meta): ...

        assert [event.id for event in Order.events] == ["go"]

    def test_that_skips_a_base(self, base):
        class Meta(StateMachineMetaclass):
            def add_inherited(cls, bases):
                super().add_inherited([b for b in bases if b is not base])

        class Order(base, metaclass=Meta):
            x = State(initial=True)
            y = State(final=True)
            walk = x.to(y)

        assert [event.id for event in Order.events] == ["walk"]

    @pytest.mark.parametrize("in_place", [True, False])
    def test_that_changes_the_attributes(self, in_place):
        class Meta(StateMachineMetaclass):
            def add_from_attributes(cls, attrs):
                if "a" in attrs:
                    attrs = attrs if in_place else dict(attrs)
                    attrs["raise_"] = attrs["a"].to(attrs["z"])
                    attrs["name"] = Event(attrs["a"].to(attrs["z"]), id="other")
                    attrs["fire"] = attrs["a"].to(attrs["z"])
                super().add_from_attributes(attrs)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NameClashWarning)

            class Order(StateChart, metaclass=Meta):
                a = State(initial=True)
                z = State(final=True)
                go = a.to(z)

        assert [event.id for event in Order.events] == ["go", "raise_", "other", "fire"]
        assert Order.raise_ is Order._events["raise_"]
        assert Order.name is Order.other

    def test_that_changes_the_body_between_two_steps(self):
        class Recorder: ...

        class Meta(StateMachineMetaclass):
            def add_from_attributes(cls, attrs):
                super().add_from_attributes(attrs)
                if "a" in attrs:
                    attrs.update(extra=attrs["a"].to(attrs["z"]))
                    super().add_from_attributes(attrs)

            def _collect_class_listeners(cls, attrs, bases):
                attrs.pop("listeners", None)
                attrs.setdefault("listeners", [Recorder])
                super()._collect_class_listeners(attrs, bases)

        class Order(StateChart, metaclass=Meta):
            listeners = [dict]
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)

        assert [event.id for event in Order.events] == ["go", "extra"]
        assert Order._class_listeners == [Recorder]

    def test_that_overrides_private_steps(self):
        seen = []

        class Meta(StateMachineMetaclass):
            def _collect_class_listeners(cls, attrs, bases):
                seen.append(attrs)
                super()._collect_class_listeners(attrs, bases)

            def _unpack_builders_callbacks(cls, attrs):
                seen.append(attrs)
                super()._unpack_builders_callbacks(attrs)

        class Order(StateChart, metaclass=Meta):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)

        assert len(seen) == 2
        assert all({"a", "z", "go"} <= attrs.keys() for attrs in seen)

    async def test_event_added_to_an_inherited_state_is_registered_once(self, sm_runner):
        class Base(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)

        added = []

        class Meta(StateMachineMetaclass):
            def add_event(cls, event, old_event=None):
                added.append(event.id)
                super().add_event(event, old_event)

        with pytest.warns(NameClashWarning, match="Event 'raise_' of Order replaces"):

            class Order(Base, metaclass=Meta):
                Base.a.to(Base.z, event="raise_")

        assert added == ["go", "raise_", "go"]
        sm = await sm_runner.start(Order)
        result = sm.raise_()
        if isawaitable(result):
            await result
        assert set(sm.configuration_values) == {"z"}


class TestEventAddedByAStep:
    """The outcome does not depend on a sibling that added the event to a shared state."""

    @pytest.fixture(params=[True, False], ids=["after a sibling", "alone"])
    def base(self, request):
        class Base(StateChart):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)

        if request.param:
            with pytest.warns(NameClashWarning, match="Event 'raise_' of Sibling replaces"):

                class Sibling(Base):
                    Base.a.to(Base.b, event="raise_")

        return Base

    @pytest.mark.parametrize("how", ["attrs", "add_event", "add_state"])
    def test_in_the_class_creation(self, base, how):
        class Meta(StateMachineMetaclass):
            def add_from_attributes(cls, attrs):
                if how == "attrs":
                    attrs["raise_"] = base.b.to(base.a)
                elif how == "add_event":
                    cls.add_event(Event(base.b.to(base.a), id="raise_"))
                else:
                    extra = State()
                    base.b.to(extra)
                    extra.to(base.a, event="raise_")
                    cls.add_state("extra", extra)
                super().add_from_attributes(attrs)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NameClashWarning)

            class Order(base, metaclass=Meta): ...

        assert Order.raise_ is Order._events["raise_"]

    def test_after_the_inherited_ones(self, base):
        class Meta(StateMachineMetaclass):
            def add_inherited(cls, bases):
                super().add_inherited(bases)
                state = cls.states[0]
                state.to(state, event="cancel_event")
                cls.add_event(Event("cancel_event"))

        for _ in range(2):
            with pytest.warns(NameClashWarning, match="Event 'cancel_event' of Order replaces"):

                class Order(base, metaclass=Meta): ...

            assert Order.cancel_event is Order._events["cancel_event"]

    @pytest.mark.filterwarnings("ignore::statemachine.exceptions.NameClashWarning")
    def test_after_the_class_creation(self, base):
        class Order(base): ...

        Order.add_event(Event(base.b.to(base.a), id="raise_"))
        assert Order.raise_ is Order._events["raise_"]


class TestWhereTheWarningIsReported:
    """At the first line outside the library."""

    def lines(self, metaclass=StateMachineMetaclass):
        def declare():
            class Order(StateChart, metaclass=metaclass):
                class outer(State.Compound):
                    a = State(initial=True)

                    def send(self): ...

                raise_ = State(final=True)
                go = outer.to(raise_)

        with pytest.warns(NameClashWarning) as caught:
            declare()
        assert {w.filename for w in caught} == {__file__}
        return [linecache.getline(w.filename, w.lineno).strip() for w in caught]

    def test_class_statement(self):
        assert self.lines() == ["class Order(StateChart, metaclass=metaclass):"] * 2

    def test_metaclass_that_overrides_init(self):
        class Meta(StateMachineMetaclass):
            @wraps(StateMachineMetaclass.__init__)
            def __init__(*args):
                StateMachineMetaclass.__init__(*args)

        assert self.lines(Meta) == ["StateMachineMetaclass.__init__(*args)"] * 2

    def test_metaclass_that_overrides_a_step(self):
        class Meta(StateMachineMetaclass):
            def _unpack_builders_callbacks(cls, attrs):
                super()._unpack_builders_callbacks(attrs)

        assert self.lines(Meta) == [
            "class Order(StateChart, metaclass=metaclass):",
            "super()._unpack_builders_callbacks(attrs)",
        ]

    def test_the_locals_of_the_callers_are_not_kept(self):
        class Resource: ...

        def declare(_argument):
            resource = Resource()
            alive = weakref.ref(resource)
            self.lines()
            del resource
            gc.collect()
            return alive()

        assert declare(None) is None


def test_a_document_is_read_in_one_call(monkeypatch):
    calls = []

    def add_from_attributes(cls, attrs):
        calls.append(cls.__name__)
        original(cls, attrs)

    original = StateMachineMetaclass.add_from_attributes
    monkeypatch.setattr(StateMachineMetaclass, "add_from_attributes", add_from_attributes)
    states = {"a": {"initial": True, "on": {"go": [{"target": "z"}]}}, "z": {"final": True}}
    statechart = create_machine_class_from_definition("Order", states=states)
    assert calls == ["Order"]
    assert [event.id for event in statechart.events] == ["go"]


def test_a_class_body_is_read_once(monkeypatch):
    reads = []

    def read_events(name, *args):
        reads.append(name)
        return original(name, *args)

    original = class_body._read_events
    monkeypatch.setattr(class_body, "_read_events", read_events)

    class Order(StateChart):
        a = State(initial=True)
        z = State(final=True)
        go = a.to(z)

    assert [name for name in reads if not name.startswith("__")] == ["a", "z", "go"]


def test_no_step_is_looked_up_on_the_class():
    def fail(*args, **kwargs):
        raise AssertionError("a method of the statechart was called as a step")

    steps = {
        name
        for name, value in vars(StateMachineMetaclass).items()
        if isinstance(value, (FunctionType, staticmethod)) and not name.startswith("__")
    }
    a, z = State(initial=True), State(final=True)
    base = StateMachineMetaclass("Base", (StateChart,), dict.fromkeys(steps, fail))
    statechart = StateMachineMetaclass("Order", (base,), {"a": a, "z": z, "go": a.to(z)})
    assert {"_check", "_warn_deprecated_attributes", "add_state"} <= steps
    assert [state.id for state in statechart.states] == ["a", "z"]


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
    for statechart in (Order, Special):
        mine = [call[1:] for call in calls if call[0] == statechart.__name__]
        assert list(dict.fromkeys(mine)) == list(dict.fromkeys(build))
        sm = await sm_runner.start(statechart)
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
            statechart = build(key, "mine")
        assert getattr(statechart, key) == actual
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
        statechart = create_machine_class_from_definition(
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
        assert statechart.id == "order"
