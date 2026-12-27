"""Explicit initial transitions of compound states and on_init_<state> (refs #587, #711)."""

import re

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.io import create_machine_class_from_definition
from statemachine.io import load

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine


class DeepInitial(StateChart):
    class d(State.Compound):
        class d1(State.Compound):
            d11 = State(initial=True)

        class d2(State.Compound):
            class d21(State.Compound):
                d211 = State(initial=True)
                d212 = State()
                x = d211.to(d212)

        to_d2 = d1.to(d2)
        to_d1 = d2.to(d1)

    d.to(d.d2.d21.d212, initial=True, on="init_action")
    out = State()
    leave = d.to(out)
    back = out.to(d)

    def __init__(self, *args, **kwargs):
        self.log = []
        super().__init__(*args, **kwargs)

    def init_action(self):
        self.log.append("init_action")

    def on_enter_state(self, state):
        self.log.append(f"enter:{state.id}")


class TestExplicitInitialTransition:
    def test_is_the_only_initial_transition_of_the_compound(self):
        initials = [t for t in DeepInitial.d.transitions if t.initial]

        assert [t.target.id for t in initials] == ["d212"]

    def test_no_child_is_marked_initial_by_document_order(self):
        assert not DeepInitial.d.d1.initial

    async def test_effect_runs_between_parent_entry_and_child_entries(self, sm_runner):
        sm = await sm_runner.start(DeepInitial)

        assert set(sm.configuration_values) == {"d", "d2", "d21", "d212"}
        assert sm.log == ["enter:d", "init_action", "enter:d2", "enter:d21", "enter:d212"]

    async def test_effect_runs_again_on_reentry(self, sm_runner):
        sm = await sm_runner.start(DeepInitial)
        await sm_runner.send(sm, "leave")
        sm.log.clear()

        await sm_runner.send(sm, "back")

        assert set(sm.configuration_values) == {"d", "d2", "d21", "d212"}
        assert sm.log == ["enter:d", "init_action", "enter:d2", "enter:d21", "enter:d212"]

    async def test_effect_receives_event_args_and_initial_transition_di(self, sm_runner):
        received = []

        class Chart(StateChart):
            class d(State.Compound):
                a = State()
                b = State()
                back = b.to(a)

            out = State(initial=True)
            enter = out.to(d)
            d.to(d.b, initial=True, on="on_d_explicit")

            def on_d_explicit(self, value, source, state, target, transition, event):
                received.append(
                    (value, source.id, state.id, target.id, transition.initial, str(event))
                )

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "enter", value=42)

        assert set(sm.configuration_values) == {"d", "b"}
        assert received == [(42, "d", "d", "b", True, "enter")]

    async def test_on_transition_does_not_fire_on_initial_transitions(self, sm_runner):
        events = []

        class Chart(StateChart):
            class d(State.Compound):
                class d1(State.Compound):
                    d11 = State()

                d2 = State()
                step = d1.to(d2)

            out = State(initial=True)
            go_d = out.to(d)

            def on_transition(self, event, source, target):
                events.append((str(event), source.id, target.id))

        sm = await sm_runner.start(Chart)
        assert events == []

        await sm_runner.send(sm, "go_d")
        assert events == [("go_d", "out", "d")]

    async def test_return_value_excludes_initial_transition_actions(self, sm_runner):
        class Chart(StateChart):
            class d(State.Compound):
                a = State()
                b = State()
                back = b.to(a)

            out = State(initial=True)
            go = out.to(d, on=lambda: "from_go")
            d.to(d.b, initial=True, on=lambda: "from_init")

            def on_init_d(self):
                return "from_on_init_d"

        sm = await sm_runner.start(Chart)
        result = await sm_runner.send(sm, "go")

        assert result == "from_go"

    def test_subclass_keeps_a_single_initial_transition(self):
        class Child(DeepInitial):
            pass

        sm = Child()

        assert [t.target.id for t in Child.d.transitions if t.initial] == ["d212"]
        assert sm.log == ["enter:d", "init_action", "enter:d2", "enter:d21", "enter:d212"]

    async def test_subclass_replaces_the_default_initial_of_an_inherited_compound(self, sm_runner):
        class Base(StateChart):
            class d(State.Compound):
                a = State()
                b = State()
                go = a.to(b) | b.to(a)

        class Child(Base):
            Base.d.to(Base.d.b, initial=True)

        sm = await sm_runner.start(Child)
        assert set(sm.configuration_values) == {"d", "b"}

        base = await sm_runner.start(Base)
        assert set(base.configuration_values) == {"d", "a"}


class TestInitialTransitionValidations:
    def test_two_explicit_initial_transitions_are_rejected(self):
        with pytest.raises(InvalidDefinition, match="d.*more than one initial transition"):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State()

                d.to(d.a, initial=True)
                d.to(d.b, initial=True)

    def test_contradictory_initial_child_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="cannot have both an explicit initial"):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State(initial=True)
                    back = b.to(a)

                d.to(d.a, initial=True)

    def test_same_target_initial_child_with_explicit_initial_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="cannot have both an explicit initial"):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State(initial=True)
                    back = b.to(a)

                d.to(d.b, initial=True, on="effect")

                def effect(self):
                    pass

    def test_target_outside_compound_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="proper descendant of 'd', got 'z'"):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State()
                    g = a.to(b)

                z = State()
                w = State(initial=True)
                d.to(z, initial=True)
                toz = w.to(z)
                h = z.to(d)
                k = w.to(d.a)

    def test_target_outside_compound_in_yaml_is_rejected(self):
        doc = """
        states:
          d:
            transitions:
              - target: outside
                initial: true
            states:
              a: {}
          outside: {}
        """
        with pytest.raises(InvalidDefinition, match="proper descendant of 'd', got 'outside'"):
            load(doc, format="yaml", validate=True)

    def test_self_target_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="proper descendant of 'd', got 'd'"):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State()
                    g = a.to(b)

                d.to(d, initial=True)

    def test_targetless_initial_transition_is_rejected(self):
        with pytest.raises(
            InvalidDefinition, match="Initial transition of 'd' must specify a target"
        ):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State()
                    g = a.to(b)

                d.to(None, initial=True)

    def test_parallel_state_initial_transition_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="Parallel state 'p' cannot have an initial"):

            class Chart(StateChart):
                class p(State.Parallel):
                    class r1(State.Compound):
                        a = State()

                    class r2(State.Compound):
                        b = State()

                p.to(p.r1, initial=True)

    def test_atomic_state_initial_transition_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="Only compound states can have an initial"):

            class Chart(StateChart):
                a = State(initial=True)
                b = State()
                a.to(b, initial=True)
                go = a.to(b)

    def test_bound_to_event_attribute_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="Initial transitions should not have"):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State()
                    step = a.to(b)

                i1 = d.to(d.b, initial=True)

    def test_wrapped_in_event_is_rejected(self):
        with pytest.raises(InvalidDefinition, match="Initial transitions should not have"):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State()
                    step = a.to(b)

                i1 = Event(d.to(d.b, initial=True))

    @pytest.mark.parametrize("kwarg", ["cond", "unless", "validators"])
    def test_guards_and_validators_rejected_in_python(self, kwarg):
        with pytest.raises(InvalidDefinition, match="Initial transitions should not have"):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State()

                d.to(d.b, initial=True, **{kwarg: lambda: True})

    @pytest.mark.parametrize("kwarg", ["before", "after"])
    def test_before_and_after_rejected_in_python(self, kwarg):
        with pytest.raises(InvalidDefinition, match="do not support 'before' or 'after'"):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State()

                d.to(d.b, initial=True, **{kwarg: lambda: None})

    def test_internal_flag_rejected_in_python(self):
        with pytest.raises(InvalidDefinition, match="cannot be marked internal"):

            class Chart(StateChart):
                class d(State.Compound):
                    a = State()
                    b = State()

                d.to(d.b, initial=True, internal=True)

    @pytest.mark.parametrize(
        ("extra", "match"),
        [
            ({"before": lambda: None}, "do not support 'before' or 'after'"),
            ({"after": lambda: None}, "do not support 'before' or 'after'"),
            ({"internal": True}, "cannot be marked internal"),
            ({"cond": lambda: True}, "should not have conditions or events"),
        ],
    )
    def test_compiler_rejects_invalid_initial_options_from_dict(self, extra, match):
        with pytest.raises(InvalidDefinition, match=match):
            create_machine_class_from_definition(
                "BadInitial",
                {
                    "d": {
                        "transitions": [{"target": "a", "initial": True, **extra}],
                        "states": {"a": {}},
                    }
                },
            )

    def test_scxml_both_initial_attr_and_initial_element_is_rejected(self):
        scxml = """
        <scxml xmlns="http://www.w3.org/2005/07/scxml" initial="d" version="1.0">
          <state id="d" initial="a">
            <initial><transition target="b"/></initial>
            <state id="a"/>
            <state id="b"/>
          </state>
        </scxml>
        """
        with pytest.raises(
            InvalidDefinition, match="both an 'initial' attribute and an <initial>"
        ):
            load(scxml, format="scxml")

    def test_initial_to_child_history_without_default_is_rejected(self):
        with pytest.raises(
            InvalidDefinition, match="without a default transition to a descendant"
        ):

            class Chart(StateChart):
                class d(State.Compound):
                    h = HistoryState()
                    a = State()
                    b = State()
                    step = a.to(b)

                out = State(initial=True)
                d.to(d.h, initial=True)
                go = out.to(d)
                to_a = out.to(d.a)

    def test_initial_to_child_history_defaulting_to_parent_is_rejected(self):
        with pytest.raises(
            InvalidDefinition, match="without a default transition to a descendant"
        ):

            class Chart(StateChart):
                class d(State.Compound):
                    h = HistoryState()
                    a = State()
                    b = State()
                    step = a.to(b)

                d.h.to(d)
                d.to(d.h, initial=True)


class TestInitialTransitionEffectErrors:
    async def test_error_in_effect_becomes_error_execution_and_entry_completes(self, sm_runner):
        class Chart(StateChart):
            class d(State.Compound):
                a = State()
                b = State()
                back = b.to(a)

            out = State(initial=True)
            go = out.to(d)
            d.to(d.b, initial=True, on="effect")

            def effect(self):
                raise ValueError("effect failed")

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "go")

        assert set(sm.configuration_values) == {"d", "b"}

    async def test_error_execution_handler_sees_the_effect_error(self, sm_runner):
        class Chart(StateChart):
            class d(State.Compound):
                a = State()
                b = State()
                back = b.to(a)

            out = State(initial=True)
            go = out.to(d)
            d.to(d.b, initial=True, on="effect")
            error_execution = d.to(out, on="handle")

            def __init__(self, *args, **kwargs):
                self.errors = []
                super().__init__(*args, **kwargs)

            def effect(self):
                raise ValueError("effect failed")

            def handle(self, error):
                self.errors.append(str(error))

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "go")

        assert sm.errors == ["effect failed"]
        assert set(sm.configuration_values) == {"out"}

    async def test_error_propagates_on_statemachine(self, sm_runner):
        class Machine(StateMachine):
            class d(State.Compound):
                a = State()
                b = State()
                back = b.to(a)

            out = State(initial=True)
            go = out.to(d)
            d.to(d.b, initial=True, on="effect")

            def effect(self):
                raise ValueError("boom")

        sm = await sm_runner.start(Machine)
        with pytest.raises(ValueError, match="boom"):
            await sm_runner.send(sm, "go")

    async def test_error_in_initial_during_error_execution_completes_entry(self, sm_runner):
        trace = []

        class Chart(StateChart):
            s1 = State(initial=True)

            class err_compound(State.Compound):
                e1 = State()

            go_boom = s1.to(s1, on="boom")
            error_execution = s1.to(err_compound, after="after_err")

            def boom(self):
                raise RuntimeError("trigger error")

            def on_enter_state(self, state):
                trace.append(f"enter:{state.id}")

            def on_exit_state(self, state):
                trace.append(f"exit:{state.id}")

            def on_init_err_compound(self):
                trace.append("init:err_compound")
                raise RuntimeError("init failed during error handling")

            def after_err(self):
                trace.append("after:error_execution")

        sm = await sm_runner.start(Chart)
        trace.clear()
        await sm_runner.send(sm, "go_boom")

        assert set(sm.configuration_values) == {"err_compound", "e1"}
        assert trace == [
            "exit:s1",
            "enter:s1",
            "exit:s1",
            "enter:err_compound",
            "init:err_compound",
            "enter:e1",
            "after:error_execution",
        ]

    async def test_invalid_definition_in_initial_during_error_execution_propagates(
        self, sm_runner
    ):
        class Chart(StateChart):
            s1 = State(initial=True)

            class err_compound(State.Compound):
                e1 = State()

            go_boom = s1.to(s1, on="boom")
            error_execution = s1.to(err_compound)

            def boom(self):
                raise RuntimeError("trigger error")

            def on_init_err_compound(self):
                raise InvalidDefinition("bad definition")

        sm = await sm_runner.start(Chart)
        with pytest.raises(InvalidDefinition, match="bad definition"):
            await sm_runner.send(sm, "go_boom")


class TestInitialTransitionToHistory:
    async def test_effect_runs_once_per_entry(self, sm_runner):
        class Chart(StateChart):
            class d(State.Compound):
                h = HistoryState()
                a = State()
                b = State()
                step = a.to(b)
                h.to(a)

            d.to(d.h, initial=True, on="effect")
            out = State()
            leave = d.to(out)
            back = out.to(d)

            def __init__(self, *args, **kwargs):
                self.effects = 0
                super().__init__(*args, **kwargs)

            def effect(self):
                self.effects += 1

        sm = await sm_runner.start(Chart)
        assert sm.effects == 1

        await sm_runner.send(sm, "step")
        await sm_runner.send(sm, "leave")
        await sm_runner.send(sm, "back")

        assert sm.effects == 2
        assert set(sm.configuration_values) == {"d", "b"}

    async def test_entering_empty_history_runs_explicit_initial_and_on_init(self, sm_runner):
        log = []

        class Chart(StateChart):
            class d(State.Compound):
                h = HistoryState()
                a = State()
                b = State()
                step = b.to(a)

            out = State(initial=True)
            d.to(d.b, initial=True, on=lambda: log.append("explicit"))
            go_h = out.to(d.h)

            def on_init_d(self):
                log.append("on_init_d")

        sm = await sm_runner.start(Chart)
        await sm_runner.send(sm, "go_h")

        assert set(sm.configuration_values) == {"d", "b"}
        assert log == ["explicit", "on_init_d"]


class InitConvention(StateChart):
    class d(State.Compound):
        class d1(State.Compound):
            d11 = State(initial=True)

        class d2(State.Compound):
            class d21(State.Compound):
                d211 = State(initial=True)

        to_d2 = d1.to(d2)
        to_d211 = d1.to(d2.d21.d211)

    d.to(d.d1, initial=True, on="explicit_effect")

    def __init__(self, *args, **kwargs):
        self.log = []
        super().__init__(*args, **kwargs)

    def explicit_effect(self):
        self.log.append("explicit")

    def on_init_d(self):
        self.log.append("init:d")

    def on_init_d2(self):
        self.log.append("init:d2")

    def on_init_d21(self):
        self.log.append("init:d21")

    def on_enter_state(self, state):
        self.log.append(f"enter:{state.id}")


class TestOnInitNamingConvention:
    async def test_runs_after_explicit_effect_and_before_children(self, sm_runner):
        sm = await sm_runner.start(InitConvention)

        assert sm.log == ["enter:d", "explicit", "init:d", "enter:d1", "enter:d11"]

    async def test_runs_on_the_default_initial_transition(self, sm_runner):
        sm = await sm_runner.start(InitConvention)
        sm.log.clear()

        await sm_runner.send(sm, "to_d2")

        assert sm.log == ["enter:d2", "init:d2", "enter:d21", "init:d21", "enter:d211"]

    async def test_skipped_when_a_transition_targets_a_substate(self, sm_runner):
        sm = await sm_runner.start(InitConvention)
        sm.log.clear()

        await sm_runner.send(sm, "to_d211")

        assert sm.log == ["enter:d2", "enter:d21", "enter:d211"]

    async def test_resolved_on_listeners_with_initial_transition_di(self, sm_runner):
        class Listener:
            def __init__(self):
                self.inits = []

            def on_init_d2(self, state, source, target, transition):
                self.inits.append((state.id, source.id, target.id, transition.initial))

        listener = Listener()
        sm = await sm_runner.start(InitConvention, listeners=[listener])

        await sm_runner.send(sm, "to_d2")

        assert listener.inits == [("d2", "d2", "d21", True)]

    async def test_parallel_state_runs_it_per_region(self, sm_runner):
        class Chart(StateChart):
            class p(State.Parallel):
                class r1(State.Compound):
                    a = State()

                class r2(State.Compound):
                    b = State()

            def __init__(self, *args, **kwargs):
                self.inits = []
                super().__init__(*args, **kwargs)

            def on_init_p(self):
                self.inits.append("p")

            def on_init_r1(self):
                self.inits.append("r1")

            def on_init_r2(self):
                self.inits.append("r2")

        sm = await sm_runner.start(Chart)

        assert sm.inits == ["r1", "r2"]

    async def test_psicc2_trace(self, sm_runner):
        class PSiCC2(StateChart):
            class d(State.Compound):
                class d1(State.Compound):
                    d11 = State()

                class d2(State.Compound):
                    class d21(State.Compound):
                        d211 = State()

                C = d1.to(d2) | d2.to(d1)

            H = d.d2.d21.d211.to(d)
            d.to(d.d2, initial=True)
            d.d2.to(d.d2.d21.d211, initial=True)

            def __init__(self, *args, **kwargs):
                self.trace = []
                super().__init__(*args, **kwargs)

            def on_enter_state(self, state):
                self.trace.append(f"{state.id}-ENTRY")

            def on_init_d(self):
                self.trace.append("d-INIT")

            def on_init_d1(self):
                self.trace.append("d1-INIT")

            def on_init_d2(self):
                self.trace.append("d2-INIT")

        sm = await sm_runner.start(PSiCC2)
        assert sm.trace == ["d-ENTRY", "d-INIT", "d2-ENTRY", "d2-INIT", "d21-ENTRY", "d211-ENTRY"]

        sm.trace.clear()
        await sm_runner.send(sm, "C")
        assert sm.trace == ["d1-ENTRY", "d1-INIT", "d11-ENTRY"]

    async def test_scoped_on_init_in_nested_compound(self, sm_runner):
        log = []

        class Chart(StateChart):
            class a(State.Compound, initial=True):
                a1 = State()

                def on_init_a(self):
                    log.append("scoped_a")

            class b(State.Compound):
                b1 = State()

                def on_init_a(self):
                    log.append("other_b")

            go = a.to(b)

        sm = await sm_runner.start(Chart)
        assert log == ["scoped_a"]
        assert sm.states["a1"].is_active

    async def test_scoped_on_init_and_helper_on_explicit_initial_transition(self, sm_runner):
        log = []

        class Chart(StateChart):
            class a(State.Compound, initial=True):
                a1 = State()
                a2 = State()
                step = a2.to(a1)

                def helper(self):
                    log.append("a_helper")

                def on_init_a(self):
                    log.append("scoped_a")

            class b(State.Compound):
                b1 = State()

                def helper(self):
                    log.append("b_helper")

                def on_init_a(self):
                    log.append("other_b")

            a.to(a.a2, initial=True, on="helper")
            go = a.to(b)

        sm = await sm_runner.start(Chart)
        assert set(sm.configuration_values) == {"a", "a2"}
        assert log == ["a_helper", "scoped_a"]

    async def test_non_callable_on_init_attr_is_not_invoked(self, sm_runner):
        class Chart(StateChart):
            class d(State.Compound):
                a = State()
                b = State()
                step = a.to(b)

            on_init_d = True

        sm = await sm_runner.start(Chart)
        assert sm.states["a"].is_active


class TestInitialTransitionDiagrams:
    def test_deep_initial_transition_in_mermaid_and_dot(self):
        mermaid = format(DeepInitial, "mermaid")
        assert "[*] --> d212 : / init_action" in mermaid
        assert "[*] --> d1\n" not in mermaid

        dot = format(DeepInitial, "dot")
        assert re.search(r"__initial_\d+ -> d212\b", dot)
        assert "/ init_action" in dot
        assert not re.search(r"__initial_\d+ -> d1(?:_anchor|\b)", dot)

    def test_on_init_convention_appears_in_diagrams(self):
        mermaid_cls = format(InitConvention, "mermaid")
        assert "[*] --> d1 : / explicit_effect, on_init_d" in mermaid_cls
        assert "[*] --> d21 : / on_init_d2" in mermaid_cls

        sm = InitConvention()
        mermaid_inst = format(sm, "mermaid")
        assert "[*] --> d1 : / explicit_effect, on_init_d" in mermaid_inst
        assert "[*] --> d21 : / on_init_d2" in mermaid_inst

        dot = format(InitConvention, "dot")
        assert "/ explicit_effect, on_init_d" in dot
        assert 'lhead="cluster_d1"' in dot

    def test_initial_transition_to_history_in_diagrams(self):
        class Chart(StateChart):
            class d(State.Compound):
                h = HistoryState()
                a = State()
                b = State()
                step = a.to(b)
                h.to(a)

            d.to(d.h, initial=True, on="restore")

            def restore(self):
                pass

        mermaid = format(Chart, "mermaid")
        assert "[*] --> h : / restore" in mermaid
        assert "[*] --> a" not in mermaid

        dot = format(Chart, "dot")
        assert "-> h" in dot
        assert "/ restore" in dot

    def test_multi_target_initial_transition_in_diagrams(self):
        scxml = """
        <scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1" version="1.0">
          <state id="s1" initial="r1b r2b">
            <parallel id="p">
              <state id="r1" initial="r1a">
                <state id="r1a"/>
                <state id="r1b"/>
              </state>
              <state id="r2" initial="r2a">
                <state id="r2a"/>
                <state id="r2b"/>
              </state>
            </parallel>
          </state>
        </scxml>
        """
        chart = load(scxml, format="scxml")

        mermaid = format(chart, "mermaid")
        assert "[*] --> r1b" in mermaid
        assert "[*] --> r2b" in mermaid

        dot = format(chart, "dot")
        assert "-> r1b" in dot
        assert "-> r2b" in dot

    def test_class_and_instance_diagrams_match_for_scoped_noncallable_event_and_state(self):
        class ScopedChart(StateChart):
            class a(State.Compound, initial=True):
                a1 = State()

                def on_init_a(self):
                    pass

            class b(State.Compound):
                b1 = State()

                def on_init_a(self):
                    pass

            go = a.to(b)

        assert "[*] --> a1 : / on_init_a" in format(ScopedChart, "mermaid")
        assert "[*] --> a1 : / on_init_a" in format(ScopedChart(), "mermaid")

        class NonCallableAndEventChart(StateChart):
            class d(State.Compound, initial=True):
                a = State()
                b = State()
                step = a.to(b)

            class e(State.Compound):
                e1 = State()

            class f(State.Compound):
                f1 = State()

            on_init_d = True
            on_init_e = d.to(e)
            on_init_f = State()
            to_f = e.to(f) | f.to(on_init_f) | on_init_f.to(d)

        cls_mmd = format(NonCallableAndEventChart, "mermaid")
        inst_mmd = format(NonCallableAndEventChart(), "mermaid")
        for label in ("/ on_init_d", "/ on_init_e", "/ on_init_f"):
            assert label not in cls_mmd
            assert label not in inst_mmd

    def test_mermaid_parallel_compound_initial_resolves_multi_hop_to_leaf(self):
        class ParallelCompoundInit(StateChart):
            class p(State.Parallel):
                class r1(State.Compound):
                    class c1(State.Compound):
                        class c2(State.Compound):
                            leaf = State()

                        other = State()
                        step = c2.to(other)

                    c1.to(c1.c2, initial=True, on="init_c1")
                    r1_end = State()
                    go1 = c1.to(r1_end)
                    back1 = r1_end.to(c1)

                class r2(State.Compound):
                    x = State()

            def init_c1(self):
                pass

        mermaid = format(ParallelCompoundInit, "mermaid")
        assert "leaf --> r1_end : Go1" in mermaid
        assert "r1_end --> leaf : Back1" in mermaid
        assert "c2 --> r1_end" not in mermaid
