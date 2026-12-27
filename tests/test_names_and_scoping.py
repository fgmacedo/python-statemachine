"""Tests for statechart names, lookup, NameClashWarning, rebinding detection,
scoped nested callbacks, non-callable convention filtering, and _PROTECTED_API_ATTRS completeness.
"""

import inspect
import warnings
from enum import Enum
from enum import auto
from functools import update_wrapper
from types import SimpleNamespace
from typing import Generic
from typing import overload

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import NameClashWarning
from statemachine.factory import _PROTECTED_API_ATTRS
from statemachine.io import create_machine_class_from_definition
from statemachine.io import load
from statemachine.state import InstanceState
from statemachine.states import States

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


class TestStateLookupById:
    """cls.states['<id>'] and sm.states['<id>'] lookup alongside sequence indexing."""

    async def test_top_level_and_nested_lookup_returns_instance_state(self, sm_runner):
        class Journey(StateChart):
            class shire(State.Compound, initial=True):
                bag_end = State(initial=True)
                pub = State()
                visit = bag_end.to(pub)

            road = State(final=True)
            depart = shire.to(road)

        assert Journey.states["shire"] is Journey.shire
        assert Journey.states["bag_end"] is Journey.shire.bag_end
        assert Journey.states["shire.bag_end"] is Journey.shire.bag_end
        assert Journey.states["road"] is Journey.road
        assert not isinstance(Journey.states["shire"], InstanceState)

        # Preserves sequence indexing, slicing, len, iteration, and attribute access.
        assert len(Journey.states) == 2
        assert Journey.states[0] is Journey.shire
        assert Journey.states[-1] is Journey.road
        assert Journey.states[0:2] == [Journey.shire, Journey.road]
        assert list(Journey.states) == [Journey.shire, Journey.road]
        assert Journey.states.shire is Journey.shire
        assert dict(Journey.states.items()) == {"shire": Journey.shire, "road": Journey.road}

        sm = await sm_runner.start(Journey)
        assert isinstance(sm.states["shire"], InstanceState)
        assert isinstance(sm.states["bag_end"], InstanceState)
        assert isinstance(sm.states["shire.bag_end"], InstanceState)
        assert isinstance(sm.states[0], InstanceState)
        assert isinstance(sm.states.shire, InstanceState)
        assert sm.states["shire"].is_active is True
        assert sm.states["bag_end"].is_active is True
        assert sm.states["pub"].is_active is False
        assert sm.states["road"].is_active is False
        assert len(sm.states) == 2
        assert list(sm.states) == [Journey.shire, Journey.road]
        assert all(isinstance(s, InstanceState) for s in sm.states)
        assert all(isinstance(s, InstanceState) for _k, s in sm.states.items())
        assert sm.states[0:2] == [Journey.shire, Journey.road]

        await sm_runner.send(sm, "visit")
        assert sm.states["bag_end"].is_active is False
        assert sm.states["pub"].is_active is True

        await sm_runner.send(sm, "depart")
        assert sm.states["shire"].is_active is False
        assert sm.states["road"].is_active is True

    async def test_protected_api_state_names_reachable_via_states_lookup(self, sm_runner):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NameClashWarning)

            class Mailer(StateChart):
                model = State(initial=True)

                class send(State.Compound):
                    states = State(initial=True)
                    configuration = State(final=True)
                    step = states.to(configuration)

                done = State(final=True)
                dispatch = model.to(send)
                finish = send.to(done)

        sm = await sm_runner.start(Mailer)
        assert sm.states["model"].is_active is True
        assert sm.states["send"].is_active is False
        assert sm.states["states"].is_active is False
        assert callable(sm.send)

        await sm_runner.send(sm, "dispatch")
        assert sm.states["model"].is_active is False
        assert sm.states["send"].is_active is True
        assert sm.states["states"].is_active is True
        assert sm.states["send.states"].is_active is True

        await sm_runner.send(sm, "step")
        assert sm.states["configuration"].is_active is True

    def test_ambiguous_nested_id_requires_qualified_path_and_unknown_raises_key_error(self):
        class Dual(StateChart):
            class left(State.Compound, initial=True):
                idle = State("Left Idle", value="left_idle", initial=True)
                done = State("Left Done", value="left_done", final=True)
                go_l = idle.to(done)

            class right(State.Compound):
                idle = State("Right Idle", value="right_idle", initial=True)
                done = State("Right Done", value="right_done", final=True)
                go_r = idle.to(done)

            switch = left.to(right) | right.to(left)

        with pytest.raises(KeyError, match="Ambiguous state id 'idle'"):
            _ = Dual.states["idle"]

        assert Dual.states["left.idle"] is Dual.left.idle
        assert Dual.states["right.idle"] is Dual.right.idle

        sm = Dual()
        assert sm.states["left.idle"].is_active is True
        assert sm.states["right.idle"].is_active is False
        with pytest.raises(KeyError, match="Ambiguous state id 'idle'"):
            _ = sm.states["idle"]

        with pytest.raises(KeyError, match="nonexistent"):
            _ = Dual.states["nonexistent"]
        with pytest.raises(KeyError, match="nonexistent"):
            _ = sm.states["nonexistent"]

    def test_top_level_id_wins_over_same_named_nested_id(self):
        class ShadowedNested(StateChart):
            idle = State("Top Idle", value="top_idle", initial=True)

            class box(State.Compound):
                idle = State("Box Idle", value="box_idle", initial=True)
                done = State(final=True)
                finish = idle.to(done)

            enter_box = idle.to(box)
            leave_box = box.to(idle)

        assert ShadowedNested.states["idle"] is ShadowedNested.idle
        assert ShadowedNested.states["box.idle"] is ShadowedNested.box.idle

    def test_standalone_states_lookup_and_descriptor_without_config(self):
        bundle = States({"a": State("A"), "b": State("B")})
        assert bundle["a"] is bundle.a
        assert bundle[1] is bundle.b
        with pytest.raises(KeyError, match="missing"):
            _ = bundle["missing"]

        class PlainHost:
            states = bundle

        assert PlainHost().states is bundle


class TestNameClashWarning:
    """Filterable NameClashWarning at Python class-definition time."""

    def test_emits_warning_with_accurate_class_statement_stacklevel(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", NameClashWarning)

            expected_line = inspect.currentframe().f_lineno + 2  # type: ignore[union-attr]

            class Mailer(StateChart):
                model = State(initial=True)
                done = State(final=True)
                send = model.to(done)

        assert len(caught) == 2
        assert all(w.category is NameClashWarning for w in caught)
        assert all(w.filename == __file__ for w in caught)
        assert all(w.lineno == expected_line for w in caught)
        assert "State 'model'" in str(caught[0].message)
        assert "sm.states['model']" in str(caught[0].message)
        assert "Event 'send'" in str(caught[1].message)
        assert "sm.send('send')" in str(caught[1].message)

    def test_filterwarnings_ignore_and_error_globally_and_per_module(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.filterwarnings("ignore", category=NameClashWarning)

            class IgnoredGlobal(StateChart):
                model = State(initial=True)
                done = State(final=True)
                send = model.to(done)

        assert [w for w in caught if issubclass(w.category, NameClashWarning)] == []

        with warnings.catch_warnings(record=True) as caught:
            warnings.filterwarnings("ignore", category=NameClashWarning, module=__name__)

            class IgnoredModule(StateChart):
                model = State(initial=True)
                done = State(final=True)
                send = model.to(done)

        assert [w for w in caught if issubclass(w.category, NameClashWarning)] == []

        with warnings.catch_warnings():
            warnings.filterwarnings("error", category=NameClashWarning)
            with pytest.raises(NameClashWarning, match="State 'model'"):

                class ErrorGlobal(StateChart):
                    model = State(initial=True)
                    done = State(final=True)
                    go = model.to(done)

        with warnings.catch_warnings():
            warnings.filterwarnings("error", category=NameClashWarning, module=__name__)
            with pytest.raises(NameClashWarning, match="Event 'send'"):

                class ErrorModule(StateChart):
                    a = State(initial=True)
                    b = State(final=True)
                    send = a.to(b)

    def test_warns_for_inline_event_aliases_history_and_nested_declarations(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", NameClashWarning)

            class ComplexClashes(StateChart):
                class box(State.Compound, initial=True):
                    id = State(initial=True)
                    leaf = State()
                    done = State(final=True)
                    raise_ = Event(id.to(leaf), id="finish")
                    end_box = leaf.to(done)

                model = HistoryState()
                model.to(box)
                a = State()
                a.to(box, event="cancel_event")
                back = box.to(a)
                restore = a.to(model)
                states_map = box.leaf

        msgs = [str(w.message) for w in caught if w.category is NameClashWarning]
        assert any("State 'id'" in m for m in msgs)
        assert any("Event 'raise_'" in m for m in msgs)
        assert any("History state 'model'" in m for m in msgs)
        assert any("Event 'cancel_event'" in m for m in msgs)
        assert any("State 'states_map'" in m for m in msgs)

    def test_subclass_does_not_rewarn_for_inherited_clashes(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NameClashWarning)

            class Base(StateChart):
                model = State(initial=True)
                done = State(final=True)
                send = model.to(done)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", NameClashWarning)

            class Sub(Base):
                pass

        assert [w for w in caught if issubclass(w.category, NameClashWarning)] == []

    def test_data_driven_loaders_and_from_enum_do_not_warn(self):
        class ProtectedEnum(Enum):
            model = auto()
            send = auto()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", NameClashWarning)

            # 1. States.from_enum
            class FromEnumChart(StateChart):
                _ = States.from_enum(
                    ProtectedEnum, initial=ProtectedEnum.model, final=ProtectedEnum.send
                )
                go = _.model.to(_.send)

            # 2. create_machine_class_from_definition
            DictChart = create_machine_class_from_definition(
                "DictProtected",
                states={
                    "model": {"initial": True, "on": {"send": [{"target": "done"}]}},
                    "done": {"final": True},
                },
            )

            # 3. JSON loader
            JsonChart = load(
                '{"states": {"model": {"initial": true, '
                '"transitions": [{"event": "send", "target": "done"}]}, '
                '"done": {"final": true}}}',
                format="json",
            )

            # 4. YAML loader
            YamlChart = load(
                "states:\n  model:\n    initial: true\n"
                "    transitions:\n      - event: send\n        target: done\n"
                "  done:\n    final: true\n",
                format="yaml",
            )

            # 5. SCXML loader
            ScxmlChart = load(
                '<scxml xmlns="http://www.w3.org/2005/07/scxml" version="1.0" initial="model">'
                '<state id="model"><transition event="send" target="done"/></state>'
                '<final id="done"/>'
                "</scxml>",
                format="scxml",
            )

        assert [w for w in caught if issubclass(w.category, NameClashWarning)] == []
        assert FromEnumChart().states["model"].is_active is True
        assert DictChart().states["model"].is_active is True
        assert JsonChart().states["model"].is_active is True
        assert YamlChart().states["model"].is_active is True
        assert ScxmlChart().states["model"].is_active is True


class TestDeterministicRebindingDetection:
    """_BodyNamespace.__setitem__ detects silent conflicting overwrites deterministically."""

    def test_transition_overwritten_by_method_raises(self):
        with pytest.raises(InvalidDefinition, match="Name 'go' is already bound to a transition"):

            class Bad(StateChart):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b)

                def go(self):  # noqa: F811
                    return "oops"

    def test_method_overwritten_by_transition_referencing_it_raises(self):
        with pytest.raises(InvalidDefinition, match="Name 'go' is already bound to a callback"):

            class Bad(StateChart):
                a = State(initial=True)
                b = State(final=True)

                def go(self):
                    return "ran"

                go = a.to(b, on=go)

    def test_state_overwritten_by_state_or_method_or_value_raises(self):
        with pytest.raises(InvalidDefinition, match="Name 'a' is already bound to a state"):

            class BadState(StateChart):
                a = State(initial=True)
                a = State(final=True)

        with pytest.raises(InvalidDefinition, match="Name 'a' is already bound to a state"):

            class BadStateMethod(StateChart):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b)

                def a(self):
                    pass

    def test_event_or_states_collection_overwritten_raises(self):
        with pytest.raises(InvalidDefinition, match="Name 'go' is already bound to a event"):

            class BadEvent(StateChart):
                a = State(initial=True)
                b = State(final=True)
                go = Event(a.to(b))
                go = Event(b.to(a))

        with pytest.raises(
            InvalidDefinition, match="Name 'bundle' is already bound to a States collection"
        ):

            class BadBundle(StateChart):
                bundle = States({"a": State(initial=True)})
                bundle = States({"b": State(final=True)})

    def test_transition_overwritten_by_unrelated_transition_or_event_raises(self):
        with pytest.raises(InvalidDefinition, match="Name 'go' is already bound to a transition"):

            class BadTrans(StateChart):
                a = State(initial=True)
                b = State()
                c = State(final=True)
                go = a.to(b)
                go = b.to(c)

        with pytest.raises(InvalidDefinition, match="Name 'go' is already bound to a transition"):

            class BadEventWrap(StateChart):
                a = State(initial=True)
                b = State()
                c = State(final=True)
                go = a.to(b)
                go = Event(b.to(c))

    def test_decorated_event_and_callback_overwritten_raise(self):
        with pytest.raises(InvalidDefinition, match="Name 'go' is already bound to a event"):

            class BadDecEvent(StateChart):
                a = State(initial=True)
                b = State(final=True)

                @a.to(b)
                def go(self):
                    pass

                def go(self):  # noqa: F811
                    pass

        with pytest.raises(InvalidDefinition, match="Name 'log' is already bound to a callback"):

            class BadDecoratedCallback(StateChart):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b)

                @a.enter
                def log(self):
                    pass

                def log(self):  # noqa: F811
                    pass

        with pytest.raises(InvalidDefinition, match="Name 'check' is already bound to a callback"):

            class BadReferencedByName(StateChart):
                a = State(initial=True)
                b = State(final=True)

                def check(self):
                    return True

                go = a.to(b, cond="check and True")

                def check(self):  # noqa: F811
                    return False

    def test_state_and_sealed_attachments_overwritten_raise(self):
        with pytest.raises(InvalidDefinition, match="Name 'act' is already bound to a callback"):

            class BadStateSpecRef(StateChart):
                def act(self):
                    pass

                a = State(initial=True, enter="act")
                b = State(final=True)
                go = a.to(b)

                def act(self):  # noqa: F811
                    pass

        class Base(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        with pytest.raises(InvalidDefinition, match="Name 'hook' is already bound to a callback"):

            class BadSealedStateAttachment(Base):
                @Base.a.enter
                def hook(self):
                    pass

                def hook(self):  # noqa: F811
                    pass

        with pytest.raises(InvalidDefinition, match="Name 'ehook' is already bound to a callback"):

            class BadSealedEventAttachment(Base):
                @Base.go.on
                def ehook(self):
                    pass

                def ehook(self):  # noqa: F811
                    pass

    def test_referenced_property_and_data_attribute_overwritten_raise(self):
        with pytest.raises(InvalidDefinition, match="Name 'ready' is already bound to a property"):

            class BadProp(StateChart):
                a = State(initial=True)
                b = State(final=True)

                @property
                def ready(self):
                    return True

                ready = a.to(b, cond="ready")  # noqa: F811

        with pytest.raises(InvalidDefinition, match="Name 'ok' is already bound to a property"):

            class BadPropByObj(StateChart):
                a = State(initial=True)
                b = State(final=True)

                @property
                def ok(self):
                    return True

                go = a.to(b, cond=ok)
                ok = 1  # type: ignore[assignment]

        with pytest.raises(InvalidDefinition, match="Name 'flag' is already bound to a attribute"):

            class BadAttr(StateChart):
                a = State(initial=True)
                b = State(final=True)
                flag = True
                flag = a.to(b, cond="flag")

    def test_rebinding_checks_scan_unrelated_specs_and_ignore_dunders(self):
        class Base(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        def _noop():
            return True

        class Sub(Base):
            __doc__ = "first"
            __doc__ = "second"

            @Base.a.enter
            def other_state_cb(self):
                pass

            @Base.go.on
            def other_event_cb(self):
                pass

            c = State(final=True, enter="other_state_cb")
            alt = Base.a.to(c, cond="other_cond and True", on=_noop, after="other_after")

            def other_cond(self):
                return True

            def other_after(self):
                pass

            # Unreferenced helper method redefinition walks all scope specs cleanly.
            def helper(self):
                return 1

            def helper(self):  # type: ignore[no-redef]  # noqa: F811
                return 2

        assert Sub().helper() == 2

    def test_rebinding_detected_in_nested_compound_body(self):
        with pytest.raises(InvalidDefinition, match="Name 'go' is already bound to a transition"):

            class BadNested(StateChart):
                class box(State.Compound, initial=True):
                    a = State(initial=True)
                    b = State(final=True)
                    go = a.to(b)

                    def go(self):  # noqa: F811
                        pass

    def test_valid_patterns_are_preserved(self):
        class Valid(StateChart):
            a = State(initial=True)
            b = State()
            c = State(final=True)

            # TransitionList |= extension and Event(...) wrapping
            go = a.to(b)
            go |= b.to(c)
            step = a.to(b)[0]
            step = Event(step, name="Step")

            # Same-object rebinding
            a = a

            # Property + setter + deleter
            _count = 0

            @property
            def count(self):
                return self._count

            @count.setter
            def count(self, value):
                self._count = value

            @count.deleter
            def count(self):
                self._count = 0

            # Plain property replacement (unreferenced)
            @property
            def scratch_prop(self):
                return 1

            scratch_prop = 2  # type: ignore[assignment]  # noqa: F811

            # Local helper variables & loop variables
            for _i in range(2):
                tmp = _i
            del _i

            # Typing overloads on unreferenced helper methods
            @overload
            def fmt(self, x: int) -> str: ...

            @overload
            def fmt(self, x: str) -> str: ...

            def fmt(self, x):
                return str(x)

        sm = Valid()
        sm.count = 5
        assert sm.count == 5
        del sm.count
        assert sm.count == 0
        assert sm.fmt(7) == "7"
        sm.send("go")
        assert sm.states["b"].is_active is True
        sm.send("go")
        assert sm.states["c"].is_active is True


class TestScopedNestedCallbacks:
    """Scoped nested callbacks in State.Compound and State.Parallel bodies."""

    async def test_sibling_compounds_each_resolve_own_report_method(self, sm_runner):
        class MiddleEarth(StateChart):
            class shire(State.Compound, initial=True):
                bag_end = State(initial=True)
                pub = State()
                visit = bag_end.to(pub, on="report")

                def report(self):
                    return f"shire:{self.current_state_value}"

            class mordor(State.Compound):
                gate = State(initial=True)
                doom = State(final=True)
                march = gate.to(doom, on="report")

                def report(self):
                    return "mordor"

            travel = shire.to(mordor)

        assert not hasattr(MiddleEarth, "report")
        sm = await sm_runner.start(MiddleEarth)
        res = await sm_runner.send(sm, "visit")
        assert res.startswith("shire:")
        await sm_runner.send(sm, "travel")
        assert await sm_runner.send(sm, "march") == "mordor"

    async def test_nested_method_colliding_with_top_level_and_protected_api_and_state(
        self, sm_runner
    ):
        class Journey(StateChart):
            class shire(State.Compound, initial=True):
                bag_end = State(initial=True)
                pub = State()
                visit = bag_end.to(pub, on="send")
                check = pub.to(bag_end, cond="road and top_flag", on="report")

                def send(self):
                    return "shire_send"

                def report(self):
                    return "shire_report"

                def road(self):
                    return True

            road = State(final=True)
            top_flag = True
            depart = shire.to(road, on="report")
            quick_escape = shire.bag_end.to(road, on="report")

            def report(self):
                return "top_report"

        assert Journey.report(None) == "top_report"
        assert Journey.road.id == "road"

        sm = await sm_runner.start(Journey)
        assert await sm_runner.send(sm, "visit") == "shire_send"
        assert await sm_runner.send(sm, "check") == "shire_report"
        # Top-level transition from a nested state uses top-level scope, not shire's scope.
        assert await sm_runner.send(sm, "quick_escape") == "top_report"

        sm2 = await sm_runner.start(Journey)
        assert await sm_runner.send(sm2, "depart") == "top_report"

    async def test_nested_method_colliding_with_nested_sibling_state_id(self, sm_runner):
        class SiblingStateVsMethod(StateChart):
            class left(State.Compound, initial=True):
                beacon = State(initial=True)
                lit = State()
                light = beacon.to(lit)

            class right(State.Compound):
                dark = State(initial=True)
                done = State(final=True)
                act = dark.to(done, on="beacon")

                def beacon(self):
                    return "right_beacon_method"

            switch = left.to(right)

        sm = await sm_runner.start(SiblingStateVsMethod)
        assert sm.beacon.is_active is True
        await sm_runner.send(sm, "switch")
        assert await sm_runner.send(sm, "act") == "right_beacon_method"

    async def test_non_colliding_nested_method_unpacked_for_compat_and_override(self, sm_runner):
        class Base(StateChart):
            class shire(State.Compound, initial=True):
                bag_end = State(initial=True)
                pub = State(final=True)
                visit = bag_end.to(pub, on="toast")

                def toast(self):
                    return "base_toast"

        class Child(Base):
            def toast(self):
                return "child_toast"

        sm_base = await sm_runner.start(Base)
        assert sm_base.toast() == "base_toast"
        assert await sm_runner.send(sm_base, "visit") == "base_toast"

        sm_child = await sm_runner.start(Child)
        assert sm_child.toast() == "child_toast"
        assert await sm_runner.send(sm_child, "visit") == "child_toast"

    async def test_deep_lexical_scoping_and_subclass_preservation(self, sm_runner):
        class Base(StateChart):
            class outer(State.Compound, initial=True):
                class inner(State.Compound, initial=True):
                    a = State(initial=True)
                    b = State(final=True)
                    go = a.to(b, on="describe")

                def describe(self):
                    return "outer_describe"

            class sibling(State.Compound):
                x = State(initial=True)
                y = State(final=True)
                step = x.to(y, on="describe")

                def describe(self):
                    return "sibling_describe"

            switch = outer.to(sibling)

        class Sub(Base):
            pass

        sm = await sm_runner.start(Sub)
        assert await sm_runner.send(sm, "go") == "outer_describe"
        await sm_runner.send(sm, "switch")
        assert await sm_runner.send(sm, "step") == "sibling_describe"

    async def test_scoped_non_descriptor_callable_override(self, sm_runner):
        class PlainCallable:
            def __init__(self, func):
                update_wrapper(self, func)
                self.__code__ = func.__code__

            def __call__(self):
                return self.__wrapped__()

        assert not hasattr(PlainCallable, "__get__")

        class WithCallables(StateChart):
            class left(State.Compound, initial=True):
                a = State(initial=True)
                b = State()
                go_l = a.to(b, on="act")
                act = PlainCallable(lambda: "left")

            class right(State.Compound):
                c = State(initial=True)
                d = State(final=True)
                go_r = c.to(d, on="act")
                act = PlainCallable(lambda: "right")

            switch = left.to(right)

        sm = await sm_runner.start(WithCallables)
        assert await sm_runner.send(sm, "go_l") == "left"
        await sm_runner.send(sm, "switch")
        assert await sm_runner.send(sm, "go_r") == "right"

    async def test_explicit_outer_callable_not_hijacked_by_same_named_scoped_method(
        self, sm_runner
    ):
        def report():
            return "outer_fn"

        outer_report = report

        class OuterRefVsScoped(StateChart):
            class box(State.Compound, initial=True):
                a = State(initial=True)
                b = State()
                c = State(final=True)
                go_outer = a.to(b, on=outer_report)
                go_local = b.to(c, on="report")

                def report(self):
                    return "box_method"

            def report(self):
                return "top_method"

        sm = await sm_runner.start(OuterRefVsScoped)
        assert await sm_runner.send(sm, "go_outer") == "outer_fn"
        assert await sm_runner.send(sm, "go_local") == "box_method"


class TestNonCallableConventionFiltering:
    """Convention callbacks bind only to callables; explicit refs still read data fields."""

    async def test_plain_data_fields_ignored_by_conventions_but_readable_in_cond(self, sm_runner):
        class Order(StateChart):
            active = State(initial=True)
            paused = State()
            done = State(final=True)

            hold = active.to(paused, cond="on_hold")
            finish = paused.to(done)

            # Plain data attributes matching convention names must NOT be called as actions.
            on_hold = True
            on_enter_paused = "not_a_callback"
            prepare_event = 123

        sm = await sm_runner.start(Order)
        # If `on_hold = True` had been bound as `on_hold` convention action, send("hold")
        # would return True instead of None!
        assert await sm_runner.send(sm, "hold") is None
        assert sm.states["paused"].is_active is True

    async def test_model_non_callable_field_ignored_by_conventions_while_cond_reads_it(
        self, sm_runner
    ):
        model = SimpleNamespace(
            state=None,
            on_hold=False,
            on_enter_paused="flag",
            before_hold=0,
            after_hold="done",
            prepare_event=None,
        )

        class Order(StateChart):
            active = State(initial=True)
            paused = State(final=True)
            hold = active.to(paused, unless="on_hold")

        sm = await sm_runner.start(Order, model=model)
        assert await sm_runner.send(sm, "hold") is None
        assert sm.states["paused"].is_active is True

        # Flipping model.on_hold blocks the `unless="on_hold"` guard.
        model2 = SimpleNamespace(state=None, on_hold=True)
        sm2 = await sm_runner.start(Order, model=model2)
        await sm_runner.send(sm2, "hold")
        assert sm2.states["active"].is_active is True


class TestProtectedApiAttrsCompleteness:
    """Every StateChart class and instance attribute must be explicitly classified."""

    _UNPROTECTED_CLASS_OPTIONS: frozenset[str] = frozenset(
        {
            "allow_event_without_transition",
            "atomic_configuration_update",
            "catch_errors_as_events",
            "enable_self_transition_entries",
        }
    )

    _KNOWN_INTERNAL_ATTRS: frozenset[str] = frozenset(
        {
            "_add_listener",
            "_bind_event",
            "_build_configuration",
            "_callbacks",
            "_config",
            "_engine",
            "_get_engine",
            "_get_initial_configuration",
            "_graph",
            "_listeners",
            "_loop_sleep_in_ms",
            "_processing_loop",
            "_put_nonblocking",
            "_register_callbacks",
            "_repr_html_",
            "_repr_svg_",
            "_resolve_class_listeners",
            "_resolve_with_scoped_methods",
        }
    )

    # Accepted as __init__ parameter (and skipped for callback lookup) without being an attr.
    _INIT_ONLY_PROTECTED: frozenset[str] = frozenset({"start_value"})

    def test_all_statechart_class_and_instance_attributes_are_classified(self):
        class Sample(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        sm = Sample()
        user_declared = {"a", "b", "go"}
        observed = set(dir(StateChart)) | set(dir(Sample)) | set(dir(sm))
        observed -= user_declared | set(dir(Generic))

        public_observed = {a for a in observed if not a.startswith("_")}
        private_observed = {
            a
            for a in observed
            if a.startswith("_") and not (a.startswith("__") and a.endswith("__"))
        }

        unclassified_public = (
            public_observed - _PROTECTED_API_ATTRS - self._UNPROTECTED_CLASS_OPTIONS
        )
        assert not unclassified_public, (
            f"Unclassified public StateChart attribute(s): {sorted(unclassified_public)}. "
            "Add them to _PROTECTED_API_ATTRS or _UNPROTECTED_CLASS_OPTIONS."
        )

        unclassified_private = private_observed - _PROTECTED_API_ATTRS - self._KNOWN_INTERNAL_ATTRS
        assert not unclassified_private, (
            f"Unclassified private StateChart attribute(s): {sorted(unclassified_private)}. "
            "Add them to _INTERNAL_METADATA_ATTRS or _KNOWN_INTERNAL_ATTRS."
        )

        public_protected = {a for a in _PROTECTED_API_ATTRS if not a.startswith("_")}
        stale_protected = public_protected - public_observed - self._INIT_ONLY_PROTECTED
        assert not stale_protected, (
            f"Stale entries in _PROTECTED_API_ATTRS not present on StateChart: "
            f"{sorted(stale_protected)}."
        )
