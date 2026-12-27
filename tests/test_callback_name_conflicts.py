"""A method name bound both by an event convention and by a state convention (refs #587)."""

import copy
import pickle
import warnings
from dataclasses import dataclass

import pytest
from statemachine.event import Event
from statemachine.exceptions import InvalidDefinition
from statemachine.io import create_machine_class_from_definition

from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


def build_init_collision(**attrs):
    class Chart(StateChart):
        a = State(initial=True)

        class x(State.Compound):
            x1 = State()
            done = State(final=True)
            finish = x1.to(done)

        init_x = a.to(x)
        vars().update(attrs)

    return Chart


def on_init_x(self):
    pass


class TestInitConvention:
    def test_method_on_the_class_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="on_init_x"):
            build_init_collision(on_init_x=on_init_x)

    def test_event_with_explicit_id_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="on_init_x"):

            class Chart(StateChart):
                a = State(initial=True)

                class x(State.Compound):
                    x1 = State()
                    done = State(final=True)
                    finish = x1.to(done)

                start = Event(a.to(x), id="init_x")

                def on_init_x(self):
                    pass

    def test_without_the_method_the_class_is_accepted(self):
        sm = build_init_collision()()

        sm.send("init_x")

        assert "x1" in sm.configuration_values

    def test_listener_is_rejected_on_construction(self):
        class Listener:
            def on_init_x(self):
                pass

        with pytest.raises(InvalidDefinition, match="on_init_x"):
            build_init_collision()(listeners=[Listener()])

    def test_listener_is_rejected_on_add_listener(self):
        class Listener:
            def on_init_x(self):
                pass

        sm = build_init_collision()()

        with pytest.raises(InvalidDefinition, match="on_init_x"):
            sm.add_listener(Listener())

    def test_model_is_rejected(self):
        class Model:
            state = None

            def on_init_x(self):
                pass

        with pytest.raises(InvalidDefinition, match="on_init_x"):
            build_init_collision()(model=Model())

    def test_opt_out_binds_the_method_to_both(self):
        calls = []

        Chart = build_init_collision(
            validate_callback_name_conflicts=False,
            on_init_x=lambda self, event: calls.append(str(event)),
        )
        sm = Chart()

        sm.send("init_x")

        assert calls == ["init_x", "init_x"]

    def test_opt_out_accepts_listeners(self):
        class Listener:
            def on_init_x(self):
                pass

        Chart = build_init_collision(validate_callback_name_conflicts=False)

        Chart(listeners=[Listener()]).add_listener(Listener())

    def test_opt_out_via_io_dict_factory(self):
        Chart = create_machine_class_from_definition(
            "NoConflictCheck",
            {
                "a": {"initial": True, "on": {"init_x": [{"target": "x"}]}},
                "x": {
                    "states": {
                        "x1": {"on": {"finish": [{"target": "done"}]}},
                        "done": {"final": True},
                    }
                },
            },
            validate_callback_name_conflicts=False,
        )

        class Listener:
            def on_init_x(self):
                pass

        Chart(listeners=[Listener()])

    def test_parallel_state_does_not_conflict_with_init_event(self):
        calls = []

        class Chart(StateChart):
            a = State(initial=True)

            class p(State.Parallel):
                class r1(State.Compound):
                    x = State()
                    d1 = State(final=True)
                    f1 = x.to(d1)

                class r2(State.Compound):
                    y = State()
                    d2 = State(final=True)
                    f2 = y.to(d2)

            init_p = a.to(p)

            def on_init_p(self):
                calls.append("event")

        sm = Chart()
        sm.send("init_p")

        assert calls == ["event"]

    def test_history_state_does_not_conflict_with_enter_event(self):
        calls = []

        class Chart(StateChart):
            a = State(initial=True)

            class x(State.Compound):
                h = HistoryState()
                x1 = State()
                x2 = State()
                step = x1.to(x2)

            enter_h = a.to(x.h)

            def on_enter_h(self):
                calls.append("event")

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            sm = Chart()
            sm.send("enter_h")

        assert calls == ["event"]


def build_state_collision(prefix, **attrs):
    class Chart(StateChart):
        a = State(initial=True)
        x = State()
        back = x.to(a)
        vars()[f"{prefix}_x"] = a.to(x)
        vars().update(attrs)

    return Chart


@pytest.mark.parametrize("prefix", ["enter", "exit", "invoke"])
class TestExistingStateConventions:
    def test_method_on_the_class_is_deprecated(self, prefix):
        with pytest.warns(DeprecationWarning, match=f"on_{prefix}_x"):
            build_state_collision(prefix, **{f"on_{prefix}_x": lambda self: None})

    def test_listener_is_deprecated(self, prefix):
        Listener = type("Listener", (), {f"on_{prefix}_x": lambda self: None})
        Chart = build_state_collision(prefix)

        with pytest.warns(DeprecationWarning, match=f"on_{prefix}_x"):
            Chart(listeners=[Listener()])

    def test_class_is_warned_once_not_per_instance(self, prefix):
        with pytest.warns(DeprecationWarning, match=f"on_{prefix}_x"):
            Chart = build_state_collision(prefix, **{f"on_{prefix}_x": lambda self: None})

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            Chart()
            Chart()

    def test_opt_out_is_silent(self, prefix):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            build_state_collision(
                prefix,
                validate_callback_name_conflicts=False,
                **{f"on_{prefix}_x": lambda self: None},
            )()


class TestNestedStateBody:
    def test_init_method_in_the_compound_body_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="on_init_x"):

            class Chart(StateChart):
                a = State(initial=True)

                class x(State.Compound):
                    x1 = State()
                    done = State(final=True)
                    finish = x1.to(done)

                    def on_init_x(self):
                        pass

                init_x = a.to(x)

    def test_enter_method_in_the_compound_body_is_deprecated(self):
        with pytest.warns(DeprecationWarning, match="on_enter_x1"):

            class Chart(StateChart):
                a = State(initial=True)

                class x(State.Compound):
                    x1 = State()
                    done = State(final=True)
                    finish = x1.to(done)

                    def on_enter_x1(self):
                        pass

                enter_x1 = a.to(x.x1)

    def test_scoped_method_colliding_with_event_in_same_scope_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="on_init_x"):

            class Chart(StateChart):
                class x(State.Compound, initial=True):
                    x1 = State()
                    x2 = State(final=True)
                    init_x = x1.to(x2)

                    def on_init_x(self):
                        pass

                class y(State.Compound):
                    y1 = State()
                    done = State(final=True)
                    finish = y1.to(done)

                    def on_init_x(self):
                        pass

                go_y = x.to(y)

    def test_scoped_method_does_not_conflict_with_event_in_outer_scope(self):
        calls = []

        class Chart(StateChart):
            a = State(initial=True)

            class x(State.Compound):
                x1 = State()
                done_x = State(final=True)
                finish_x = x1.to(done_x)

                def on_init_x(self):
                    calls.append("x_init")

            class y(State.Compound):
                y1 = State()
                done_y = State(final=True)
                finish_y = y1.to(done_y)

                def on_init_x(self):
                    calls.append("y_other")

            init_x = a.to(x)
            go_y = x.to(y)

        sm = Chart()
        sm.send("init_x")
        assert calls == ["x_init"]

    def test_scoped_collision_with_explicit_initial_transition_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="on_init_x"):

            class Chart(StateChart):
                class x(State.Compound, initial=True):
                    x1 = State()
                    x2 = State()
                    init_x = x2.to(x1)
                    step = x1.to(x2)

                    def on_init_x(self):
                        pass

                class y(State.Compound):
                    y1 = State()
                    done_y = State(final=True)
                    finish_y = y1.to(done_y)

                    def on_init_x(self):
                        pass

                x.to(x.x1, initial=True)
                go_y = x.to(y)

    def test_inherited_outer_scoped_method_collision_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="on_init_inner"):

            class Chart(StateChart):
                class outer(State.Compound, initial=True):
                    a = State(initial=True)

                    class inner(State.Compound):
                        i1 = State()
                        done_i = State(final=True)
                        finish_i = i1.to(done_i)

                        def helper(self):
                            pass

                    init_inner = a.to(inner)

                    def on_init_inner(self):
                        pass

                class other(State.Compound):
                    o1 = State()
                    done_o = State(final=True)
                    finish_o = o1.to(done_o)

                    def helper(self):
                        pass

                    def on_init_inner(self):
                        pass

                go_other = outer.to(other)


class TestNonCallableAndEventAttributes:
    def test_non_callable_class_attr_is_not_a_conflict(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            Chart = build_init_collision(on_init_x=False)
            sm = Chart()
            sm.send("init_x")
            assert sm.states["x1"].is_active

    def test_non_callable_listener_and_model_attrs_are_not_conflicts(self):
        class Model:
            state = None
            on_init_x = False

        class Listener:
            on_init_x = 123

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            sm = build_init_collision()(model=Model(), listeners=[Listener()])
            sm.add_listener(Listener())
            sm.send("init_x")
            assert sm.states["x1"].is_active

    def test_event_named_on_init_or_on_enter_is_not_a_conflict(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error")

            class InitEventChart(StateChart):
                a = State(initial=True)

                class x(State.Compound):
                    x1 = State()

                init_x = a.to(x)
                on_init_x = x.to(a)

            class EnterEventChart(StateChart):
                a = State(initial=True)
                x = State()
                enter_x = a.to(x)
                on_enter_x = x.to(a)

            sm1 = InitEventChart()
            sm1.send("init_x")
            assert sm1.states["x1"].is_active

            sm2 = EnterEventChart()
            sm2.send("enter_x")
            assert sm2.states["x"].is_active

    def test_other_statemachine_listener_with_bound_event_is_not_a_conflict(self):
        class OtherChart(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            on_init_x = s1.to(s2)

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            sm = build_init_collision()(listeners=[OtherChart()])
            sm.send("init_x")
            assert sm.states["x1"].is_active


class TestDynamicInstanceCallbacksAndDataclass:
    def test_property_returning_callable_is_rejected(self):
        class Chart(StateChart):
            a = State(initial=True)

            class x(State.Compound):
                x1 = State()
                done = State(final=True)
                finish = x1.to(done)

            init_x = a.to(x)

            @property
            def on_init_x(self):
                return lambda: None

        with pytest.raises(InvalidDefinition, match="on_init_x"):
            Chart()

    def test_instance_attribute_set_before_super_init_is_rejected(self):
        class Chart(StateChart):
            a = State(initial=True)

            class x(State.Compound):
                x1 = State()
                done = State(final=True)
                finish = x1.to(done)

            init_x = a.to(x)

            def __init__(self):
                self.on_init_x = lambda: None
                super().__init__()

        with pytest.raises(InvalidDefinition, match="on_init_x"):
            Chart()

    def test_dataclass_slots_emits_single_deprecation_warning(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)

            @dataclass(slots=True)
            class Chart(StateChart):
                a = State(initial=True)
                x = State()
                back = x.to(a)
                enter_x = a.to(x)

                def on_enter_x(self):
                    pass

        deprecations = [w for w in caught if issubclass(w.category, DeprecationWarning)]
        assert len(deprecations) == 1


class EnterListener:
    def on_enter_x(self):
        pass


class RestorableChart(StateChart):
    a = State(initial=True)
    x = State()
    back = x.to(a)
    enter_x = a.to(x)


class TestRestoredMachine:
    @pytest.mark.parametrize("restore", [copy.deepcopy, lambda sm: pickle.loads(pickle.dumps(sm))])
    def test_is_not_warned_again(self, restore):
        with pytest.warns(DeprecationWarning, match="on_enter_x"):
            sm = RestorableChart(listeners=[EnterListener()])

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            restored = restore(sm)

        assert [type(listener) for listener in restored.active_listeners] == [EnterListener]


class TestRejectedListener:
    def test_is_not_attached(self):
        class Listener:
            def on_init_x(self):
                pass

        sm = build_init_collision()()

        with pytest.raises(InvalidDefinition):
            sm.add_listener(Listener())

        assert sm.active_listeners == []
