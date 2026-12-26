import copy
import pickle
import re
import sys
import warnings
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from inspect import getattr_static
from inspect import isawaitable
from threading import Barrier
from types import FunctionType

import pytest
from statemachine.contrib.diagram import DotGraphMachine
from statemachine.exceptions import NameClashWarning
from statemachine.exceptions import StateMachineError
from statemachine.io import create_machine_class_from_definition
from statemachine.library_names import CLASS_ONLY_NAMES
from statemachine.library_names import LIBRARY_NAMES
from statemachine.library_names import REPLACEABLE_BY_EVENT
from statemachine.library_names import REPLACEABLE_BY_STATE
from statemachine.mixins import MachineMixin
from statemachine.states import States

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine
from statemachine import registry


@pytest.fixture(autouse=True)
def _no_django_discovery(monkeypatch):
    monkeypatch.setattr(registry, "_initialized", True)


AVAILABLE_BY_ID = LIBRARY_NAMES - {"__statechart__"}
"""``__statechart__`` is reserved: see ``TestReservedName`` in ``test_root_state.py``."""


def _build_steps():
    """Free names: the library looks the steps up on the metaclass, never on the class."""
    return {
        name
        for name, value in vars(type(StateChart)).items()
        if isinstance(value, (FunctionType, staticmethod, re.Pattern))
        and name not in LIBRARY_NAMES
    }


def _is_written_in_the_library(name, value):
    code = getattr(getattr(value, "__wrapped__", value), "__code__", None)
    return code is not None and code.co_name == name and "statemachine" in code.co_filename


def _defined_by_the_library(owner):
    """Dunders are Python's, except the ones the library itself writes."""
    return {
        name
        for name, value in vars(owner).items()
        if not (name.startswith("__") and name.endswith("__"))
        or _is_written_in_the_library(name, value)
        or name == "__statechart__"
    }


def statechart_with_state(name, base=StateChart):
    with pytest.warns(NameClashWarning) as caught:
        statechart = type(base)(
            "Order",
            (base,),
            {
                "aa": (aa := State(initial=True)),
                name: (state := State()),
                "zz": (zz := State(final=True)),
                "go": aa.to(state),
                "finish": state.to(zz),
            },
        )
    return statechart, [str(w.message) for w in caught if w.category is NameClashWarning]


def statechart_with_event(name, base=StateChart, **attrs):
    aa, zz = State(initial=True), State(final=True)
    with pytest.warns(NameClashWarning) as caught:
        statechart = type(base)("Order", (base,), {"aa": aa, "zz": zz, name: aa.to(zz), **attrs})
    return statechart, [str(w.message) for w in caught if w.category is NameClashWarning]


def subclass_with_transition(base, source, name, spelling):
    """Declare a transition from a state of ``base``, with an event called ``name``."""

    class Order(base):
        x = State(final=True)
        if spelling == "event":
            source.to(x, event=name)
        elif spelling == "event and name":
            other = source.to(x, event=name)
        else:
            locals()[name] = source.to(x)

    return Order


class Recorder:
    def __init__(self):
        self.targets = []

    def after_transition(self, target):
        self.targets.append(target.id)


async def resolved(value):
    return await value if isawaitable(value) else value


def read_from(sm, name):
    """Read a library attribute that the statechart may have replaced, as its user has to do."""
    value = getattr_static(StateChart, name)
    return value.fget(sm) if isinstance(value, property) else value.__get__(sm)


async def assert_works(sm_runner, statechart, path):
    """Walk ``path``, pairs of event and state id, and use the whole public API at each step."""

    def read(name):
        return read_from(sm, name)

    sm = await sm_runner.start(statechart)
    for event, target in [*path, (None, None)]:
        active = {state.id for state in sm.states if state.is_active}
        assert (
            active == {state.id for state in sm.configuration} == set(read("configuration_values"))
        )
        for state in statechart.states:
            assert sm.states[state.id].is_active is (state.id in active)
            shortcut = vars(sm).get(state.id)
            assert not isinstance(shortcut, State) or shortcut.is_active is (state.id in active)
        assert DotGraphMachine(sm)().get_name() == statechart.__name__
        assert format(sm, "mermaid")
        if event is None:
            break
        assert event in [e.id for e in read("allowed_events")]
        assert event in [e.id for e in await resolved(read("enabled_events")())]
        await resolved(read("send")(event))
        assert {state.id for state in sm.configuration} == {target}
    assert read("is_terminated")

    await assert_delay_works(sm_runner, statechart, *path[0])
    for duplicate in (copy.deepcopy, lambda sm: pickle.loads(pickle.dumps(sm))):
        await assert_copy_works(sm_runner, statechart, path, duplicate)
    for bind_events in (False, True):
        await assert_mixin_works(statechart, *path[0], bind_events)


async def assert_delay_works(sm_runner, statechart, event, target):
    sm = await sm_runner.start(statechart)
    await resolved(read_from(sm, "send")(event, delay=1))
    assert values(sm) == {target}


async def assert_copy_works(sm_runner, statechart, path, duplicate):
    original = await sm_runner.start(statechart, listeners=[Recorder()])
    # Pickle finds the class by name in its module.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            sys.modules[statechart.__module__], statechart.__name__, statechart, raising=False
        )
        sm = duplicate(original)
    await resolved(read_from(sm, "activate_initial_state")())
    for event, _target in path:
        await resolved(read_from(sm, "send")(event))
    targets = [target for _event, target in path]
    # A machine that joins a running loop, or an async one, may record its start too.
    (recorder,) = [one for one in read_from(sm, "active_listeners") if isinstance(one, Recorder)]
    assert recorder.targets[-len(path) :] == targets
    assert values(sm) == {targets[-1]}
    assert values(original) == {"aa"}


async def assert_mixin_works(statechart, event, target, bind_events):
    class Order(MachineMixin):
        state_machine_name = f"{statechart.__module__}.{statechart.__name__}"
        bind_events_as_methods = bind_events
        state = None

    order = Order()
    sm = order.statemachine
    await resolved(read_from(sm, "activate_initial_state")())
    assert values(sm) == {"aa"}
    assert hasattr(order, event) is bind_events
    await resolved(getattr(order, event)() if bind_events else read_from(sm, "send")(event))
    assert values(sm) == {target}
    assert order.state == target


def values(sm):
    return set(StateChart.configuration_values.fget(sm))


def test_the_set_of_library_names_is_frozen():
    """A name in this diff is taken from every user: add it to ``LIBRARY_NAMES`` on purpose."""

    class Probe(StateChart):
        only = State(initial=True, final=True)

    names = _defined_by_the_library(StateChart) | _defined_by_the_library(type(StateChart))
    names |= _defined_by_the_library(Probe) | set(vars(Probe()))
    names.add("listeners")  # Only read from the class body.

    assert names - {"only"} - _build_steps() == LIBRARY_NAMES
    assert REPLACEABLE_BY_STATE | REPLACEABLE_BY_EVENT <= LIBRARY_NAMES


def test_class_only_names_are_not_on_an_instance():
    class Probe(StateChart):
        only = State(initial=True, final=True)

    sm = Probe()
    assert CLASS_ONLY_NAMES == {name for name in LIBRARY_NAMES if not hasattr(sm, name)}


class TestStates:
    @pytest.mark.parametrize("name", sorted(AVAILABLE_BY_ID - REPLACEABLE_BY_STATE))
    async def test_without_shortcut_works_by_id(self, name, sm_runner):
        statechart, messages = statechart_with_state(name)
        sm = await sm_runner.start(statechart)
        await sm_runner.send(sm, "go")

        assert values(sm) == {name}
        assert not isinstance(vars(sm).get(name), State)
        assert messages == [
            f"State {name!r} of Order has the name of a library attribute, so Order gets no "
            f"{name!r} shortcut. Use sm.states[{name!r}]."
        ]

    @pytest.mark.parametrize("name", sorted(REPLACEABLE_BY_STATE))
    def test_replaceable_keeps_its_shortcut(self, name):
        statechart, messages = statechart_with_state(name)
        sm = statechart()
        StateChart.send(sm, "go")

        assert values(sm) == {name}
        assert getattr(sm, name) == statechart.states_map[name]
        assert len(messages) == 1
        assert f"State {name!r} of Order replaces the library" in messages[0]

    @pytest.mark.parametrize("base", [StateChart, StateMachine])
    @pytest.mark.parametrize("name", sorted(REPLACEABLE_BY_STATE))
    async def test_replaceable_works(self, sm_runner, name, base):
        statechart, _ = statechart_with_state(name, base=base)
        await assert_works(sm_runner, statechart, [("go", name), ("finish", "zz")])

    def test_replaced_attribute_message(self):
        _, messages = statechart_with_state("name")
        assert messages == [
            "State 'name' of Order replaces the library attribute 'name'. "
            "Rename it if you need the attribute."
        ]

    def test_replaced_setting_is_read_as_enabled(self):
        statechart, _ = statechart_with_state("allow_event_without_transition", base=StateMachine)
        assert statechart().send("unknown") is None

    def test_nested(self):
        with pytest.warns(NameClashWarning) as caught:

            class Order(StateChart):
                class outer(State.Compound):
                    model = State(initial=True)
                    is_terminated = State()
                    validate_trap_states = State()
                    raise_ = State(final=True)
                    a = model.to(is_terminated)
                    b = is_terminated.to(validate_trap_states)
                    c = validate_trap_states.to(raise_)

        sm = Order(model=(model := type("Model", (), {"state": None})()))
        messages = {str(w.message).split("'")[1]: str(w.message) for w in caught}

        assert sm.model is model
        assert sm.is_terminated is False
        assert "no 'model' shortcut" in messages["model"]
        assert "no 'is_terminated' shortcut" in messages["is_terminated"]
        assert "library attribute 'validate_trap_states'" in messages["validate_trap_states"]
        assert "library attribute 'raise_'" in messages["raise_"]
        assert sm.raise_ == Order.states_map["raise_"]

    def test_unbound_name_still_answers_a_guard(self):
        with pytest.warns(NameClashWarning):

            class Order(StateChart):
                aa = State(initial=True)
                configuration = State(final=True)
                go = aa.to(configuration, cond="configuration")

        sm = Order()
        sm.send("go")
        assert sm.configuration_values == {"configuration"}

    def test_assigning_over_a_replaced_name_is_an_error(self):
        statechart, _ = statechart_with_state("cancel_event")
        with pytest.raises(StateMachineError, match="State overriding is not allowed"):
            statechart().cancel_event = 1

    def test_assigning_over_the_value_of_a_state_is_an_error(self):
        class Order(StateChart):
            a = State(initial=True, final=True, value="first")

        with pytest.raises(StateMachineError, match="State overriding is not allowed"):
            Order().first = 1

    def test_assigning_to_an_unbound_name_reaches_the_library(self):
        statechart, _ = statechart_with_state("model")
        sm = statechart()
        sm.model = model = object()
        assert sm.model is model

    def test_pickle(self):
        sm = PickledOrder()
        sm.send("go")
        restored = pickle.loads(pickle.dumps(sm))
        assert restored.configuration_values == {"model"}
        assert restored.model.state == "model"


with warnings.catch_warnings():
    warnings.simplefilter("ignore", NameClashWarning)

    class PickledOrder(StateChart):
        aa = State(initial=True)
        model = State(final=True)
        go = aa.to(model)


class TestEvents:
    @pytest.mark.parametrize("name", sorted(AVAILABLE_BY_ID - REPLACEABLE_BY_EVENT))
    async def test_without_shortcut_works_by_id(self, name, sm_runner):
        statechart, messages = statechart_with_event(name)

        sm = await sm_runner.start(statechart)
        await sm_runner.send(sm, name)

        assert values(sm) == {"zz"}
        assert not isinstance(vars(statechart).get(name), Event)
        assert messages == [
            f"Event {name!r} of Order has the name of a library attribute, so Order gets no "
            f"{name!r} shortcut. Use sm.send({name!r})."
        ]

    @pytest.mark.parametrize("name", sorted(REPLACEABLE_BY_EVENT))
    def test_replaceable_keeps_its_shortcut(self, name):
        statechart, messages = statechart_with_event(name)
        sm = statechart()
        getattr(sm, name)()

        assert values(sm) == {"zz"}
        assert len(messages) == 1
        assert f"Event {name!r} of Order replaces the library" in messages[0]

    @pytest.mark.parametrize("base", [StateChart, StateMachine])
    @pytest.mark.parametrize("name", sorted(REPLACEABLE_BY_EVENT))
    async def test_replaceable_works(self, sm_runner, name, base):
        statechart, _ = statechart_with_event(name, base=base)
        await assert_works(sm_runner, statechart, [(name, "zz")])

    def test_replaced_attribute_message(self):
        _, messages = statechart_with_event("send")
        assert messages == [
            "Event 'send' of Order replaces the library attribute 'send'. "
            "Rename it if you need the attribute."
        ]

    def test_no_spelling_by_id_next_to_an_event_named_send(self):
        a, z = State(initial=True), State(final=True)
        with pytest.warns(NameClashWarning) as caught:
            type(StateChart)(
                "Order",
                (StateChart,),
                {"a": a, "z": z, "model": a.to(z), "name": a.to(z), "send": a.to(z)},
            )
        messages = [str(w.message) for w in caught]
        assert len(messages) == 3
        assert not [m for m in messages if "Use sm.send(" in m]
        assert "Rename the event 'send' to reach it by id." in messages[0]

    @pytest.mark.parametrize("as_event_object", [True, False])
    def test_listeners_fires_and_registers_no_listener(self, as_event_object):
        aa, zz = State(initial=True), State(final=True)
        go = aa.to(zz)
        with pytest.warns(NameClashWarning, match="Event 'listeners' of Order replaces"):
            statechart = type(StateChart)(
                "Order",
                (StateChart,),
                {"aa": aa, "zz": zz, "listeners": Event(go) if as_event_object else go},
            )
        sm = statechart()
        assert sm.active_listeners == []
        sm.listeners()
        assert sm.configuration_values == {"zz"}

    @pytest.mark.filterwarnings("ignore::statemachine.exceptions.NameClashWarning")
    @pytest.mark.parametrize("inherited", [True, False])
    def test_listeners_declared_next_to_an_event_of_that_name(self, inherited):
        class Recorder: ...

        a, b = State(initial=True), State(final=True)
        a.to(b, event="listeners")
        base, body = StateChart, {"a": a, "b": b}
        if inherited:
            base, body = type(StateChart)("Base", (StateChart,), body), {}
        statechart = type(StateChart)("Order", (base,), {**body, "listeners": (Recorder,)})
        sm = statechart()
        (listener,) = sm.active_listeners
        assert isinstance(listener, Recorder)
        sm.listeners()
        assert sm.configuration_values == {"b"}

    def test_event_named_listeners_keeps_the_inherited_listeners(self):
        class Recorder: ...

        class Base(StateChart):
            listeners = [Recorder]

        statechart, _ = statechart_with_event("listeners", base=Base)
        (listener,) = statechart().active_listeners
        assert isinstance(listener, Recorder)

    @pytest.mark.parametrize(
        ("name", "hint"),
        [
            ("configuration", r"no 'configuration' shortcut\. Use sm\.send\('dispatch'\)"),
            ("raise_", "Event 'raise_' of Order replaces"),
        ],
    )
    def test_attribute_name_of_an_event_with_its_own_id(self, name, hint):
        aa, zz = State(initial=True), State(final=True)
        with pytest.warns(NameClashWarning, match=hint):
            statechart = type(StateChart)(
                "Order", (StateChart,), {"aa": aa, "zz": zz, name: Event(aa.to(zz), id="dispatch")}
            )
        assert isinstance(vars(statechart).get(name), Event) is (name == "raise_")
        sm = statechart()
        sm.dispatch()
        assert sm.configuration_values == {"zz"}

    @pytest.mark.parametrize("name", sorted(REPLACEABLE_BY_EVENT))
    @pytest.mark.parametrize("rival", ["same body", "later state", "base", "document"])
    async def test_alias_fires_its_own_event_next_to_an_event_with_its_name(
        self, sm_runner, name, rival
    ):
        base, body = StateChart, {}
        a, b, c = State(initial=True), State(), State(final=True)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NameClashWarning)
            if rival == "document":
                base = create_machine_class_from_definition(
                    "Base",
                    states={
                        "a": {"initial": True, "on": {name: [{"target": "b"}]}},
                        "b": {"on": {"k": [{"target": "c"}]}},
                        "c": {"final": True},
                    },
                )
                a, b, c = base.states
            elif rival == "base":
                attrs = {"a": a, "b": b, "c": c, name: a.to(b), "k": b.to(c)}
                base = type(StateChart)("Base", (StateChart,), attrs)
            else:
                a.to(b, event="walk")
                b.to(c, event=name)
                body = {"a": a, "b": b, "c": c}
        body[name] = Event(a.to(c), id="go")
        if rival == "later state":
            d = body["d"] = State()
            a.to(d, event="wander")
            d.to(c, event=name)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            statechart = type(StateChart)("Order", (base,), body)
        clashes = [str(w.message) for w in caught if w.category is NameClashWarning]
        assert [message.split(" the library")[0] for message in clashes] == (
            [] if rival == "base" else [f"Event {name!r} of Order replaces"]
        )
        assert vars(statechart)[name] is statechart.go
        sm = await sm_runner.start(statechart)
        await resolved(getattr(sm, name)())
        assert values(sm) == {"c"}

    @pytest.mark.parametrize("name", ["raise_", "name", "send"])
    @pytest.mark.parametrize("added_by", ["body", "plain dict", "sibling"])
    @pytest.mark.parametrize("from_document", [True, False])
    def test_event_on_an_inherited_state_that_the_body_names_again(
        self, base, name, added_by, from_document
    ):
        if from_document:
            on = {name: [{"target": "b"}]}
            states = {"a": {"initial": True, "on": on}, "b": {"final": True}}
            base = create_machine_class_from_definition("Base", states=states)
        a, b = base.states
        body = {} if added_by == "plain dict" else type(base).__prepare__("Order", (base,))
        if added_by == "sibling":
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                subclass_with_transition(base, a, name, "event")
            body = type(base).__prepare__("Order", (base,))
        else:
            a.to(b, event=name)
        body["a"] = a
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            statechart = type(base)("Order", (base,), body)
        assert len(caught) == (0 if from_document else 1)
        assert isinstance(getattr(statechart(), name), Event) is not from_document

    def test_state_named_initial_state_in_a_subclass(self, base):
        with pytest.warns(NameClashWarning, match="gets no 'initial_state' shortcut") as caught:

            class Order(base):
                initial_state = State(final=True)
                stop = base.a.to(initial_state)

        assert len(caught) == 1
        assert Order.initial_state is base.a

    def test_diamond_over_a_state_that_a_sibling_changed(self, base):
        class Left(base): ...

        class Right(base): ...

        with pytest.warns(NameClashWarning):
            subclass_with_transition(base, base.a, "raise_", "event")

        with pytest.warns(NameClashWarning, match="Event 'raise_' of Order replaces") as caught:

            class Order(Left, Right): ...

        assert len(caught) == 1
        assert isinstance(Order.raise_, Event)

    def test_inherited_event_of_a_class_with_its_own_constructor(self):
        class Coded(Event):
            def __new__(cls, *args, code, **kwargs):
                event = super().__new__(cls, *args, **kwargs)
                event.code = code
                return event

        with pytest.warns(NameClashWarning, match="replaces"):

            class Base(StateChart):
                a = State(initial=True)
                b = State(final=True)
                a.to(b, event=Coded(id="raise_", code=7, delay=1))

        class Order(Base): ...

        assert (Order.raise_.code, Order.raise_.delay) == (7, 1)
        assert Order.raise_ == "raise_"

    def test_event_without_id_over_an_event_of_a_document(self):
        document = create_machine_class_from_definition(
            "Document",
            states={"a": {"initial": True, "on": {"raise_": [{"target": "b"}]}}, "b": {}},
            validate_trap_states=False,
        )
        with pytest.warns(NameClashWarning, match="Event 'raise_' of Order replaces"):

            class Order(document):
                x = State(final=True)
                raise_ = Event(document.states_map["b"].to(x), name="Raise")

        assert Order.raise_ is Order._events["raise_"]
        sm = Order()
        sm.raise_()
        sm.raise_()
        assert sm.configuration_values == {"x"}

    @pytest.mark.parametrize(
        "name", ["current_state", "is_terminated", "allowed_events", "active_listeners", "raise_"]
    )
    def test_nested_state_and_event_that_share_a_name(self, name):
        with pytest.warns(NameClashWarning) as caught:

            class Order(StateChart):
                a = State(initial=True)

                class outer(State.Compound):
                    i = State(initial=True)
                    target = locals()[name] = State(final=True)
                    go = i.to(target)
                    del target

                a.to(outer, event=name)

        assert [str(w.message) for w in caught] == [
            f"State {name!r} of Order has the name of a library attribute, so Order gets no "
            f"{name!r} shortcut. Use sm.states[{name!r}].",
            f"Event {name!r} of Order replaces the library attribute {name!r}. "
            "Rename it if you need the attribute.",
        ]
        sm = Order()
        assert isinstance(getattr(sm, name), Event)
        getattr(sm, name)()
        assert values(sm) == {"outer", "i"}

    def test_state_over_an_event_of_a_document(self):
        document = create_machine_class_from_definition(
            "Document",
            states={"a": {"initial": True, "on": {"raise_": [{"target": "b"}]}}, "b": {}},
            validate_trap_states=False,
        )
        with pytest.warns(NameClashWarning, match="State 'raise_' of Order replaces") as caught:

            class Order(document):
                raise_ = State(final=True)
                go = document.states_map["b"].to(raise_)

        assert len(caught) == 1
        assert Order().raise_ == Order.states["raise_"]

    def test_decorated_function(self):
        with pytest.warns(NameClashWarning, match="no 'configuration' shortcut"):

            class Order(StateChart):
                aa = State(initial=True)
                zz = State(final=True)
                ran = False

                @aa.to(zz)
                def configuration(self):
                    self.ran = True

        sm = Order()
        sm.send("configuration")
        assert sm.ran
        assert sm.configuration_values == {"zz"}

    @pytest.mark.parametrize("name", ["name", "id", "raise_", "model", "configuration"])
    @pytest.mark.parametrize("spelling", ["event", "event and name", "name"])
    @pytest.mark.parametrize("nested", [True, False])
    async def test_transition_from_an_inherited_state(self, sm_runner, name, spelling, nested):
        """The same outcome as in the class that declares the state, whatever the spelling."""

        class Base(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

            class outer(State.Compound):
                a2 = State(initial=True)

            enter = a.to(outer)
            leave = outer.to(b)

        source = Base.outer.states[0] if nested else Base.a
        with pytest.warns(NameClashWarning) as caught:
            statechart = subclass_with_transition(Base, source, name, spelling)
        assert len(caught) == 1
        replaces = name in REPLACEABLE_BY_EVENT
        outcome = "replaces the library" if replaces else f"gets no {name!r} shortcut"
        assert f"Event {name!r} of Order" in str(caught[0].message)
        assert outcome in str(caught[0].message)

        sm = await sm_runner.start(statechart)
        assert isinstance(getattr(sm, name), Event) is replaces
        if nested:
            await sm_runner.send(sm, "enter")
        await sm_runner.send(sm, name)
        assert values(sm) == {"x"}

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            derived = type(Base)("Derived", (statechart,), {})
        assert isinstance(getattr(derived(), name), Event) is replaces

    @pytest.mark.parametrize("name", ["name", "model"])
    @pytest.mark.parametrize("spelling", ["event", "event and name", "name"])
    @pytest.mark.parametrize("rejected", [True, False])
    def test_a_sibling_gets_the_event_and_the_warning(self, base, name, spelling, rejected):
        """The classes share the inherited state, so its new transition reaches both."""
        with warnings.catch_warnings():
            warnings.simplefilter("error" if rejected else "ignore")
            if rejected:
                with pytest.raises(NameClashWarning):
                    subclass_with_transition(base, base.a, name, spelling)
            else:
                subclass_with_transition(base, base.a, name, spelling)

        with pytest.warns(NameClashWarning, match=f"Event {name!r} of Two") as caught:

            class Two(base): ...

        assert len(caught) == 1
        assert name in [event.id for event in Two.events]
        assert isinstance(getattr(Two, name, None), Event) is (name == "name")

    @pytest.mark.parametrize("spelling", ["event", "event and name", "name"])
    def test_a_sibling_keeps_the_library_name_of_a_document_event(self, spelling):
        document = create_machine_class_from_definition(
            "Document",
            states={
                "a": {"initial": True, "on": {"name": [{"target": "b"}]}},
                "b": {"final": True},
            },
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            subclass_with_transition(document, document.states_map["a"], "name", spelling)
            warnings.simplefilter("error")

            class Two(document): ...

        assert Two.name == Two().name == "Two"
        assert "name" in [event.id for event in Two.events]

    @pytest.fixture()
    def base(self):
        class Base(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        return Base

    def test_event_added_to_an_inherited_transition(self, base):
        with pytest.warns(NameClashWarning, match="Event 'raise_' of Order replaces"):

            class Order(base):
                base.a.transitions.add_event("raise_")

        sm = Order()
        sm.raise_()
        assert sm.configuration_values == {"b"}

    @pytest.mark.parametrize("mixin_first", [True, False])
    def test_transition_from_an_inherited_state_with_several_bases(self, base, mixin_first):
        class Mixin: ...

        bases = (Mixin, base) if mixin_first else (base, Mixin)
        with pytest.warns(NameClashWarning, match="Event 'raise_' of Order replaces"):

            class Order(*bases):
                base.a.to(base.b, event="raise_")

        sm = Order()
        sm.raise_()
        assert sm.configuration_values == {"b"}

    @pytest.mark.parametrize("event", ["helper", "report", "raise_"])
    def test_transition_from_an_inherited_history_state_declares_no_event(self, event):
        class Base(StateChart):
            class outer(State.Compound):
                a = State(initial=True)
                b = State()
                go = a.to(b)
                h = HistoryState()

            c = State(final=True)
            leave = outer.to(c)

            def helper(self):
                return "helper"

        with warnings.catch_warnings():
            warnings.simplefilter("error")

            class Order(Base):
                Base.outer.h.to(Base.outer.b, event=event)

        assert {e.id for e in Order.events} == {e.id for e in Base.events}
        assert getattr(Order, event, None) is getattr(Base, event, None)
        assert Order().helper() == "helper"

    def test_event_of_a_history_state_does_not_warn_next_to_another_clash(self):
        with pytest.warns(NameClashWarning) as caught:

            class Order(StateChart):
                class outer(State.Compound):
                    a = State(initial=True)
                    h = HistoryState()
                    h.to(a, event="raise_")

                b = State(final=True)
                name = outer.to(b)

        assert [str(w.message).split("'")[1] for w in caught] == ["name"]
        assert [e.id for e in Order.events] == ["name"]

    def test_class_created_inside_the_body_that_adds_the_event(self, base):
        with pytest.warns(NameClashWarning) as caught:

            class Order(base):
                base.a.to(base.b, event="raise_")

                class Inner(base): ...

        assert [str(w.message).split(" replaces")[0] for w in caught] == [
            "Event 'raise_' of Inner",
            "Event 'raise_' of Order",
        ]
        assert isinstance(Order.Inner.raise_, Event)
        sm = Order()
        sm.raise_()
        assert sm.configuration_values == {"b"}

    def test_bodies_open_at_the_same_time_in_two_threads(self, base):
        opened = Barrier(2)

        def declare(_):
            class Order(base):
                opened.wait(timeout=5)
                base.a.to(base.b, event="raise_")
                opened.wait(timeout=5)

            return Order

        with pytest.warns(NameClashWarning), ThreadPoolExecutor(2) as pool:
            statecharts = list(pool.map(declare, range(2)))
        assert [isinstance(statechart.raise_, Event) for statechart in statecharts] == [True, True]

    @pytest.mark.parametrize("case", ["finished base", "direct call", "copied body", "sibling"])
    async def test_event_on_a_shared_state_replaces_the_library_attribute(self, sm_runner, case):
        class Meta(type(StateChart)):
            def __new__(mcs, name, bases, attrs):
                return super().__new__(mcs, name, bases, dict(attrs))

            def __init__(cls, name, bases, attrs):
                super().__init__(name, bases, dict(attrs))

        class Base(StateChart, metaclass=Meta if case == "copied body" else type(StateChart)):
            a = State(initial=True)
            b = State()
            go = a.to(b)
            back = b.to(a)

        if case in ("finished base", "direct call"):
            Base.a.to(Base.b, event="cancel_event")
        elif case == "sibling":
            with pytest.warns(NameClashWarning, match="Event 'cancel_event' of Sibling replaces"):

                class Sibling(Base):
                    cancel_event = Base.a.to(Base.b)

        def define():
            if case == "direct call":
                return type(Base)("Order", (Base,), {})

            class Order(Base):
                if case == "copied body":
                    Base.a.to(Base.b, event="cancel_event")

            return Order

        with pytest.warns(NameClashWarning, match="'cancel_event' of Order replaces") as caught:
            Order = define()

        assert len(caught) == 1
        sm = await sm_runner.start(Order)
        await resolved(sm.cancel_event())
        assert values(sm) == {"b"}

        with warnings.catch_warnings():
            warnings.simplefilter("error")

            class Special(Order): ...

        assert isinstance(Special.cancel_event, Event)

    def test_event_added_while_the_body_is_open(self, base):
        with pytest.warns(NameClashWarning) as caught:

            class Order(base):
                class Inner(base):
                    raise_ = base.a.to(base.b)

        assert [str(w.message).split(" replaces")[0] for w in caught] == [
            "Event 'raise_' of Inner",
            "Event 'raise_' of Order",
        ]
        sm = Order()
        sm.raise_()
        assert sm.configuration_values == {"b"}

    @pytest.mark.parametrize("name", ["name", "id", "raise_"])
    @pytest.mark.parametrize("declaring_first", [True, False])
    async def test_event_of_one_base_beside_a_document_base(
        self, sm_runner, name, declaring_first
    ):
        document = create_machine_class_from_definition(
            "Document",
            states={
                "a": {"initial": True, "on": {name: [{"target": "b"}]}},
                "b": {"on": {"back": [{"target": "a"}]}},
            },
        )
        a, b = document.states

        class Plain(document):
            def raise_(self): ...

        with pytest.warns(NameClashWarning, match=f"Event {name!r} of Declaring replaces"):
            declaring = type(document)("Declaring", (document,), {name: a.to(b)})

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            bases = (declaring, Plain) if declaring_first else (Plain, declaring)
            order = type(document)("Order", bases, {})

        sm = await sm_runner.start(order)
        await resolved(getattr(sm, name)())
        assert values(sm) == {"b"}

    @pytest.mark.filterwarnings("error::statemachine.exceptions.NameClashWarning")
    def test_nested_document_state_named_again_keeps_the_library_name(self):
        document = create_machine_class_from_definition(
            "Document",
            states={
                "p": {
                    "initial": True,
                    "states": {
                        "a": {"initial": True, "on": {"raise_": [{"target": "b"}]}},
                        "b": {"on": {"back": [{"target": "a"}]}},
                    },
                }
            },
        )

        class Order(document):
            a = document.states["a"]

        assert not isinstance(Order.raise_, Event)

    @pytest.mark.filterwarnings("error::statemachine.exceptions.NameClashWarning")
    def test_document_state_named_again_keeps_the_library_name(self):
        document = create_machine_class_from_definition(
            "Document",
            states={
                "a": {"initial": True, "on": {"cancel_event": [{"target": "b"}]}},
                "b": {"on": {"back": [{"target": "a"}]}},
            },
        )

        class Order(document):
            a = document.states_map["a"]
            foo = a.to(document.states_map["b"])

        sm = Order()
        assert not isinstance(sm.cancel_event, Event)
        sm.cancel_event("some-id")
        assert sm.configuration_values == {"a"}
        sm.send("cancel_event")
        assert sm.configuration_values == {"b"}

    def test_event_named_on_the_transition(self):
        with pytest.warns(NameClashWarning, match="Event 'model' of Order"):

            class Order(StateChart):
                aa = State(initial=True)
                zz = State(final=True)
                aa.to(zz, event="model")

        assert Order().model.state == "aa"


class TestInheritance:
    @pytest.fixture()
    def base(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NameClashWarning)

            class Base(StateChart):
                aa = State(initial=True)
                model = State()
                zz = State(final=True)
                name = aa.to(model)
                configuration = model.to(zz)

        return Base

    def test_subclass_keeps_the_bindings_and_does_not_warn_again(self, base):
        with warnings.catch_warnings():
            warnings.simplefilter("error")

            class Derived(base):
                pass

            class Again(Derived):
                pass

        for statechart in (Derived, Again):
            sm = statechart()
            sm.name()
            assert sm.configuration_values == {"model"}
            sm.send("configuration")
            assert sm.configuration_values == {"zz"}

    def test_subclass_of_a_document_statechart_gets_no_shortcut(self):
        document = create_machine_class_from_definition(
            "Document",
            states={"a": {"initial": True, "on": {"name": [{"target": "id"}]}}, "id": {}},
            validate_trap_states=False,
        )

        class Derived(document):
            pass

        sm = Derived()
        assert (Derived.name, sm.name, sm.id) == ("Derived", "Derived", "derived")
        sm.send("name")
        assert sm.configuration_values == {"id"}

    @pytest.mark.parametrize(
        ("name", "outcome"),
        [("name", "replaces the library"), ("model", "gets no 'model' shortcut")],
    )
    def test_transition_of_the_body_names_an_event_of_a_document_statechart(self, name, outcome):
        document = create_machine_class_from_definition(
            "Document",
            states={"a": {"initial": True, "on": {name: [{"target": "b"}]}}, "b": {}},
            validate_trap_states=False,
        )
        with pytest.warns(NameClashWarning, match=f"Event '{name}' of Order .*{outcome}"):

            class Order(document):
                c = State(final=True)
                d = State()
                document.states_map["b"].to(d)
                d.to(c, event=name)

    @pytest.mark.parametrize("spelling", ["event", "event and name"])
    def test_transition_from_a_document_state_names_a_document_event(self, spelling):
        document = create_machine_class_from_definition(
            "Document",
            states={"a": {"initial": True, "on": {"name": [{"target": "b"}]}}, "b": {}},
            validate_trap_states=False,
        )
        source = document.states_map["b"]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            statechart = subclass_with_transition(document, source, "name", spelling)
        is_assigned = spelling == "event and name"
        assert len(caught) == is_assigned
        assert isinstance(statechart().name, Event) is is_assigned

    @pytest.mark.parametrize("name", ["raise_", "send", "is_terminated", "name"])
    def test_body_redeclares_an_event_of_a_document_statechart(self, name):
        document = create_machine_class_from_definition(
            "Document",
            states={"a": {"initial": True, "on": {name: [{"target": "b"}]}}, "b": {}},
            validate_trap_states=False,
        )
        c = State(final=True)
        with pytest.warns(NameClashWarning, match=f"Event '{name}' of Order replaces"):
            statechart = type(document)(
                "Order", (document,), {"c": c, name: document.states_map["b"].to(c)}
            )
        sm = statechart()
        getattr(sm, name)()
        assert values(sm) == {"b"}
        getattr(sm, name)()
        assert values(sm) == {"c"}


@pytest.mark.filterwarnings("error")
class TestIdsThatArriveAsData:
    @pytest.mark.parametrize("name", sorted(AVAILABLE_BY_ID))
    async def test_state(self, name, sm_runner):
        statechart = create_machine_class_from_definition(
            "Order",
            states={"aa": {"initial": True, "on": {"go": [{"target": name}]}}, name: {}},
            validate_trap_states=False,
        )
        sm = await sm_runner.start(statechart)
        await sm_runner.send(sm, "go")
        assert sm.configuration_values == {name}
        assert not isinstance(vars(sm).get(name), State)
        assert vars(statechart).get(name) is not statechart.states_map[name]

    @pytest.mark.parametrize("name", sorted(AVAILABLE_BY_ID))
    async def test_event(self, name, sm_runner):
        statechart = create_machine_class_from_definition(
            "Order",
            states={
                "aa": {"initial": True, "on": {name: [{"target": "zz"}]}},
                "zz": {"final": True},
            },
        )
        sm = await sm_runner.start(statechart)
        await sm_runner.send(sm, name)
        assert sm.configuration_values == {"zz"}
        assert not isinstance(vars(statechart).get(name), Event)

    def test_nested_state_and_history(self):
        statechart = create_machine_class_from_definition(
            "Order",
            states={
                "outer": {
                    "initial": True,
                    "states": {"name": {"initial": True}},
                    "history": {"raise_": {}},
                    "on": {"again": [{"target": "raise_"}]},
                }
            },
            validate_trap_states=False,
        )
        sm = statechart()
        assert sm.name == "Order"
        assert callable(sm.raise_)
        sm.send("again")
        assert sm.configuration_values == {"outer", "name"}

    def test_enum(self):
        class Status(Enum):
            aa = 1
            name = 2
            model = 3

        # ``name`` cannot be read as a member attribute of the enum class on every Python.
        aa, _, model = Status

        class Order(StateChart):
            _ = States.from_enum(Status, initial=aa, final=model)
            go = _.aa.to(_._states["name"])
            finish = _._states["name"].to(_.model)

        sm = Order()
        sm.send("go")
        assert sm.name == "Order"
        sm.send("finish")
        assert sm.current_state_value is model

    def test_states_written_by_hand_are_a_class_body(self):
        with pytest.warns(NameClashWarning, match="no 'model' shortcut"):

            class Order(StateChart):
                states = States({"aa": State(initial=True), "model": State(final=True)})
                go = states.aa.to(states.model)

        assert Order().send("go") is None

    def test_a_state_and_an_event_may_share_an_id(self):
        statechart = create_machine_class_from_definition(
            "Order",
            states={"go": {"initial": True, "on": {"go": [{"target": "b"}]}}, "b": {}},
            validate_trap_states=False,
        )
        sm = statechart()
        assert sm.configuration_values == {"go"}
        sm.send("go")
        assert sm.configuration_values == {"b"}

    @pytest.mark.parametrize("value", [5, lambda self: None])
    def test_an_id_replaces_any_other_value_of_the_definition(self, value):
        statechart = create_machine_class_from_definition(
            "Order",
            states={"a": {"initial": True, "on": {"go": [{"target": "b"}]}}, "b": {"final": True}},
            b=value,
            go=value,
        )
        assert statechart.b is statechart.states["b"]
        assert isinstance(statechart.go, Event)
        sm = statechart()
        sm.go()
        assert sm.b.is_active

    def test_an_id_does_not_replace_an_option_of_the_definition(self):
        statechart = create_machine_class_from_definition(
            "Order",
            states={
                "aa": {"initial": True, "on": {"go": [{"target": "validate_trap_states"}]}},
                "validate_trap_states": {},
            },
            validate_trap_states=False,
        )
        assert statechart.validate_trap_states is False


class TestInternalCallersOfSend:
    """An event named ``send`` replaces ``sm.send``, and the library must not trigger it."""

    @pytest.fixture()
    def statechart(self):
        class Recorder(StateChart):
            def __init__(self):
                self.sent = []
                super().__init__()

            def send(self, event, *args, **kwargs):
                self.sent.append(event)
                return super().send(event, *args, **kwargs)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NameClashWarning)

            class Order(Recorder):
                aa = State(initial=True)
                bb = State()
                zz = State(final=True)
                send = aa.to(zz)
                other = aa.to(bb)
                finish = bb.to(zz)

        return Order

    def test_shortcut_is_the_event(self, statechart):
        sm = statechart()
        sm.send()
        assert sm.configuration_values == {"zz"}

    def test_raise_uses_the_overridden_method(self, statechart):
        sm = statechart()
        sm.raise_("other")
        assert sm.sent == ["other"]
        assert sm.configuration_values == {"bb"}

    @pytest.mark.parametrize("handler", ["ok", "fails"])
    async def test_invoke(self, handler, sm_runner):
        def run():
            if handler == "fails":
                raise ValueError("boom")
            return "result"

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NameClashWarning)

            class Order(StateChart):
                aa = State(initial=True, invoke=run)
                ok = State(final=True)
                fails = State(final=True)
                wrong = State(final=True)
                send = aa.to(wrong)
                aa.to(ok, event="done.invoke.*")
                aa.to(fails, event="error.execution")

        sm = await sm_runner.start(Order)
        for _ in range(100):
            if not sm.is_terminated:
                await sm_runner.sleep(0.01)
        assert sm.configuration_values == {handler}

    def test_instance_override_is_honored(self):
        class Order(StateChart):
            aa = State(initial=True)
            zz = State(final=True)
            go = aa.to(zz)

        sm = Order()
        seen = []
        sm.send = lambda event, **kwargs: seen.append(event)
        sm.raise_("go")
        assert seen == ["go"]


def test_the_warning_points_at_the_class_statement():
    with pytest.warns(NameClashWarning) as caught:

        class Order(StateChart):
            aa = State(initial=True)
            model = State(final=True)
            name = aa.to(model)

    assert {w.filename for w in caught} == {__file__}


def test_a_module_filter_silences_the_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warnings.filterwarnings("ignore", category=NameClashWarning, module=__name__)

        class Order(StateChart):
            aa = State(initial=True)
            model = State(final=True)
            go = aa.to(model)
