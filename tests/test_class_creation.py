"""Every way of creating a statechart class gives the class that ``type`` would."""

import pickle
import types

import pytest
from statemachine.factory import StateMachineMetaclass
from statemachine.io import create_machine_class_from_definition
from statemachine.mixins import MachineMixin
from statemachine.registry import get_machine_cls

from statemachine import State
from statemachine import StateChart
from statemachine import registry


@pytest.fixture(autouse=True)
def _no_django_discovery(monkeypatch):
    monkeypatch.setattr(registry, "_initialized", True)


class Base(StateChart):
    a = State(initial=True)
    b = State(final=True)
    go = a.to(b)


def _body():
    a, b = State(initial=True), State(final=True)
    return {"a": a, "b": b, "go": a.to(b), "model": a.to(b)}


class Statement(Base): ...


ByType = type("ByType", (Base,), {})
ByNewClass = types.new_class("ByNewClass", (Base,))
ByMetaclass = StateMachineMetaclass("ByMetaclass", (Base,), {})
with pytest.warns(UserWarning, match="no 'model' shortcut"):
    WithClash = StateMachineMetaclass("WithClash", (StateChart,), _body())

STATECHARTS = [Statement, ByType, ByMetaclass, WithClash]


@pytest.mark.parametrize("statechart", STATECHARTS, ids=lambda statechart: statechart.__name__)
class TestModule:
    def test_module_is_the_caller(self, statechart):
        assert statechart.__module__ == __name__

    def test_registry(self, statechart):
        assert get_machine_cls(f"{__name__}.{statechart.__name__}") is statechart

    def test_pickle(self, statechart):
        sm = statechart()
        sm.send("go")
        assert pickle.loads(pickle.dumps(sm)).configuration_values == {"b"}

    def test_machine_mixin(self, statechart):
        class Order(MachineMixin):
            state_machine_name = f"{__name__}.{statechart.__name__}"
            state = None

        order = Order()
        assert type(order.statemachine) is statechart


def test_module_of_a_sub_metaclass_with_its_own_new():
    scope = {"StateMachineMetaclass": StateMachineMetaclass, "__name__": "metaclasses"}
    exec(
        "class Meta(StateMachineMetaclass):\n"
        "    def __new__(mcs, name, bases, attrs):\n"
        "        return super().__new__(mcs, name, bases, attrs)\n",
        scope,
    )
    assert scope["Meta"]("Order", (Base,), {}).__module__ == "metaclasses"


def test_module_is_inherited_when_the_caller_has_no_name():
    scope = {"Base": Base}
    exec("Order = type('Order', (Base,), {})", scope)
    assert scope["Order"].__module__ == __name__


def test_new_class_has_the_module_that_python_gives_it():
    assert ByNewClass.__module__ == types.new_class("Plain", (object,)).__module__


def test_definition_has_the_module_of_the_class_factory():
    statechart = create_machine_class_from_definition(
        "Order", states={"a": {"initial": True, "final": True}}
    )
    assert statechart.__module__ == "statemachine.io.class_factory"


def test_caller_without_a_name_and_no_bases():
    statechart = eval('Meta("Order", (), {})', {"Meta": StateMachineMetaclass, "__name__": ""})
    assert statechart.__module__ == StateMachineMetaclass.__module__


class TestClassKeywords:
    @pytest.fixture()
    def base(self):
        class Meta(StateMachineMetaclass):
            def __init__(cls, name, bases, attrs, **kwargs):
                super().__init__(name, bases, attrs)

        class Configurable(StateChart, metaclass=Meta):
            def __init_subclass__(cls, foo=None, data=None, **kwargs):
                super().__init_subclass__(**kwargs)
                cls.received = (foo, data)

        return Configurable

    def test_reach_init_subclass(self, base):
        class Order(base, foo=3, data=[1]):
            a = State(initial=True, final=True)

        assert Order.received == (3, [1])
        assert Order().configuration_values == {"a"}

    def test_unknown_keyword(self, base):
        with pytest.raises(TypeError, match="__init_subclass__"):

            class Order(base, bar=3): ...

    @pytest.mark.parametrize("keyword", ["data", "foo"])
    def test_not_accepted_by_the_library_metaclass(self, keyword):
        with pytest.raises(TypeError):
            StateMachineMetaclass("Order", (StateChart,), _body(), **{keyword: ()})
