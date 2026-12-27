"""Regression tests covering every finding from the adversarial review (C1-C7, H1-H11, M1-M4)."""

import pytest
from statemachine.contrib.diagram.extract import extract
from statemachine.exceptions import InvalidDefinition
from statemachine.io import create_machine_class_from_definition

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


class TestCriticalFixes:
    """Regressions for C1 through C7."""

    async def test_c1_body_scope_does_not_leak_when_exception_caught_in_class_body(
        self, sm_runner
    ):
        class Base(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        caught = []

        class Outer(Base):
            c = State(final=True)
            try:

                class bad(State.Compound):
                    x = State(initial=True)
                    raise ValueError("oops")
            except ValueError as err:
                # Retain traceback alive on purpose — BodyScope must still resolve to Outer!
                caught.append(err)
                c.from_.any(event="abort")

        assert len(caught) == 1
        sm = await sm_runner.start(Outer)
        await sm_runner.send(sm, "abort")
        assert set(sm.configuration_values) == {"c"}

    async def test_c2_protected_metaclass_attr_as_event_or_state_does_not_delete_metadata(
        self, sm_runner
    ):
        class EventNamedStatesMap(StateChart):
            a = State(initial=True)
            b = State(final=True)
            states_map = a.to(b)

        assert set(EventNamedStatesMap.states_map) == {"a", "b"}
        sm = await sm_runner.start(EventNamedStatesMap)
        await sm_runner.send(sm, "states_map")
        assert set(sm.configuration_values) == {"b"}

        class StateNamedStates(StateChart):
            states = State(initial=True)
            done = State(final=True)
            go = states.to(done)

        assert len(StateNamedStates.states) == 2
        sm2 = await sm_runner.start(StateNamedStates)
        await sm_runner.send(sm2, "go")
        assert set(sm2.configuration_values) == {"done"}

    async def test_c3_diamond_inheritance_does_not_duplicate_transitions_or_crash_history(
        self, sm_runner
    ):
        class HA(StateChart):
            s1 = State(initial=True)
            s2 = State()
            h = HistoryState()
            default = h.to(s1)
            go = s1.to(s2)
            back = s2.to(h)

        class HB(HA):
            pass

        class HC(HA):
            pass

        class HD(HB, HC):
            pass

        assert len(HD.s1.transitions) == 1
        assert len(HD.s2.transitions) == 1
        sm = await sm_runner.start(HD)
        await sm_runner.send(sm, "go")
        await sm_runner.send(sm, "back")
        assert set(sm.configuration_values) == {"s1"}

    def test_c4_redeclaring_inherited_state_or_history_raises_explicit_error(self):
        class Base(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            h = HistoryState()
            default = h.to(s1)
            go = s1.to(s2)

        with pytest.raises(InvalidDefinition, match="already inherited from 'Base'"):

            class ChildState(Base):
                s2 = State("Finished", value="finished", final=True)

        with pytest.raises(InvalidDefinition, match="already inherited from 'Base'"):

            class ChildHistory(Base):
                h = HistoryState()

    async def test_c5_duplicate_history_value_rejected_and_distinct_values_work(self, sm_runner):
        with pytest.raises(InvalidDefinition, match="Duplicate history state value"):

            class HistCollide(StateChart):
                class left(State.Compound, initial=True):
                    a = State(initial=True)
                    b = State()
                    h = HistoryState()
                    step = a.to(b)

                class right(State.Compound):
                    x = State(initial=True)
                    y = State()
                    h = HistoryState()
                    step_r = x.to(y)

                to_right = left.to(right)
                back_left = right.to(left.h)

        # Giving distinct values lets both compounds use attribute name `h` cleanly!
        class HistDistinct(StateChart):
            class left(State.Compound, initial=True):
                a = State(initial=True)
                b = State()
                h = HistoryState(value="left.h")
                step = a.to(b)

            class right(State.Compound):
                x = State(initial=True)
                y = State()
                h = HistoryState(value="right.h")
                step_r = x.to(y)

            to_right = left.to(right)
            back_left = right.to(left.h)

        sm = await sm_runner.start(HistDistinct)
        await sm_runner.send(sm, "step")
        await sm_runner.send(sm, "to_right")
        await sm_runner.send(sm, "step_r")
        await sm_runner.send(sm, "back_left")
        assert set(sm.configuration_values) == {"left", "b"}

    async def test_c6_compound_named_dunder_root_runs_history_default_once(self, sm_runner):
        calls: list[str] = []
        cls = create_machine_class_from_definition(
            "RootCollision",
            states={
                "start": {"initial": True, "on": {"go": [{"target": "h"}]}},
                "__root__": {
                    "states": {"a": {"initial": True}, "b": {}},
                    "history": {
                        "h": {"transitions": [{"target": "b", "on": lambda: calls.append("x")}]}
                    },
                    "on": {"back": [{"target": "start"}]},
                },
            },
            validate_disconnected_states=False,
            validate_trap_states=False,
        )
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "go")
        assert calls == ["x"]

    def test_c7_history_only_chart_or_compound_raises_invalid_definition(self):
        with pytest.raises(InvalidDefinition, match="at least one state"):

            class OnlyHist(StateChart):
                h = HistoryState()

        with pytest.raises(InvalidDefinition, match="at least one child"):

            class CompoundOnlyHist(StateChart):
                class empty(State.Compound):
                    h = HistoryState()


class TestHighFixes:
    """Regressions for H1 through H11."""

    async def test_h1_root_state_does_not_leak_in_public_parent_or_ancestors(self, sm_runner):
        class Simple(StateChart):
            s1 = State(initial=True)

            class outer(State.Compound):
                inner = State(initial=True)

            go = s1.to(outer) | outer.to(s1)

        assert Simple.s1.parent is None
        assert list(Simple.s1.ancestors()) == []
        assert Simple.outer.inner.parent is Simple.outer
        assert list(Simple.outer.inner.ancestors()) == [Simple.outer]

        sm = await sm_runner.start(Simple)
        assert sm.s1.parent is None
        assert list(sm.s1.ancestors()) == []
        assert sm.outer.inner.parent is sm.outer
        assert list(sm.outer.inner.ancestors()) == [sm.outer]

    async def test_h2_decorator_on_inherited_event_in_subclass_without_mutating_base(
        self, sm_runner
    ):
        log: list[str] = []

        class Base(StateChart):
            pending = State(initial=True)
            done = State(final=True)
            finish = pending.to(done)
            empty_ev = Event()

        class Sub(Base):
            @Base.finish.on
            def extra(self):
                log.append("sub.extra")

        sm_base = await sm_runner.start(Base)
        await sm_runner.send(sm_base, "finish")
        assert log == []

        sm_sub = await sm_runner.start(Sub)
        await sm_runner.send(sm_sub, "finish")
        assert log == ["sub.extra"]

        with pytest.raises(InvalidDefinition, match="with no transitions"):

            class BadSub(Base):
                @Base.empty_ev.on
                def unused(self):
                    pass

    def test_h3_event_with_space_separated_id_splits_and_preserves_metadata(self):
        class SpaceEv(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = Event(a.to(b), id="ev1 ev2", delay=50, name="Go")

        assert [(e.id, e.name, e.delay) for e in SpaceEv.events] == [
            ("ev1", "Go", 50),
            ("ev2", "Go", 50),
        ]

    async def test_h4_non_callable_model_attr_does_not_hijack_after_event(self, sm_runner):
        class ModelWithField:
            walk = False

        class AfterEvent(StateChart):
            a = State(initial=True)
            b = State()
            c = State(final=True)
            go = a.to(b, after="walk")
            walk = b.to(c)

        sm = await sm_runner.start(AfterEvent, model=ModelWithField())
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"c"}

    def test_h5_nested_event_alias_clashing_with_top_level_method_or_state_rejected(self):
        with pytest.raises(InvalidDefinition, match="clashes with 'my_action'"):

            class ChartMethodClash(StateChart):
                a = State(initial=True)
                b = State(final=True)

                def my_action(self):
                    return "top"

                class c(State.Compound):
                    x = State(initial=True)
                    y = State(final=True)
                    my_action = Event(x.to(y), id="real_go")

                enter_c = a.to(c)
                exit_c = c.to(b)

        with pytest.raises(InvalidDefinition, match="clashes with 'a'"):

            class ChartStateClash(StateChart):
                a = State(initial=True)
                b = State(final=True)

                class c(State.Compound):
                    x = State(initial=True)
                    y = State(final=True)
                    a = Event(x.to(y), id="real_go")

                enter_c = a.to(c)
                exit_c = c.to(b)

    async def test_h6_protected_name_id_and_top_level_protected_history(self, sm_runner):
        class ProtectedNames(StateChart):
            name = State(initial=True)
            id = State(final=True)
            model = HistoryState()
            default = model.to(name)
            go = name.to(id)

        assert ProtectedNames.name == "ProtectedNames"
        assert ProtectedNames.id == "protectednames"
        assert not hasattr(ProtectedNames, "model")
        sm = await sm_runner.start(ProtectedNames)
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"id"}

    def test_h7_subclass_nested_compound_method_collision_detected(self):
        class Base(StateChart):
            class s1(State.Compound, initial=True):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b, on="helper")

                def helper(self):
                    return "base_s1"

        with pytest.raises(InvalidDefinition, match="Callback 'helper' is declared in both"):

            class Child(Base):
                class s2(State.Compound):
                    c = State(initial=True)
                    d = State(final=True)
                    go2 = c.to(d, on="helper")

                    def helper(self):
                        return "child_s2"

                switch = Base.s1.to(s2)

        # Decorated object-bound callbacks in subclass compound stay isolated cleanly.
        class BaseDec(StateChart):
            class s1(State.Compound, initial=True):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b)

                @go.on
                def tick(self):
                    return "base"

        class ChildDec(BaseDec):
            class s2(State.Compound):
                c = State(initial=True)
                d = State(final=True)
                go2 = c.to(d)

                @go2.on
                def tick(self):
                    return "child"

            switch = BaseDec.s1.to(s2)

        sm = ChildDec()
        assert sm.send("go") == "base"

    async def test_h8_plain_python_mixin_with_states_and_transitions(self, sm_runner):
        class CancelMixin:
            cancelled = State(final=True)
            cancel = cancelled.from_.any()

        class Order(CancelMixin, StateChart):
            draft = State(initial=True)
            paid = State(final=True)
            pay = draft.to(paid)

        sm = await sm_runner.start(Order)
        await sm_runner.send(sm, "cancel")
        assert set(sm.configuration_values) == {"cancelled"}

    def test_h9_send_with_alias_name_does_not_inherit_target_event_delay(self):
        class Door(StateChart):
            opened = State(initial=True)
            closed = State(final=True)
            shut = Event(opened.to(closed), id="door.shut", delay=5000)

        sm = Door()
        # Sending the alias name "shut" (not the canonical id "door.shut") must be an
        # instant no-op (not sleeping 5000ms).
        sm.send("shut")
        assert set(sm.configuration_values) == {"opened"}

    def test_h10_graph_validation_multi_target_and_undefaulted_top_level_history(self):
        # Multi-target transition reaches both targets under validate_disconnected_states=True.
        cls = create_machine_class_from_definition(
            "MultiTargetReachable",
            states={
                "start": {"initial": True, "on": {"go": [{"target": "a2 b2"}]}},
                "p": {
                    "parallel": True,
                    "states": {
                        "r1": {"states": {"a1": {"initial": True}, "a2": {"final": True}}},
                        "r2": {"states": {"b1": {"initial": True}, "b2": {"final": True}}},
                    },
                    "on": {"reset": [{"target": "start"}]},
                },
            },
            validate_disconnected_states=True,
            validate_trap_states=False,
            validate_final_reachability=False,
        )
        assert {"a2", "b2"} <= set(cls.states_map)

        # Un-defaulted top-level history provides a path back to initial -> final.
        class TopHistReachable(StateChart):
            validate_trap_states = False
            off = State(initial=True)
            on = State()
            done = State(final=True)
            h = HistoryState()

            press = off.to(on)
            finish = off.to(done)
            reset = on.to(h)

        assert TopHistReachable.initial_state.id == "off"

    def test_h11_diagram_extract_includes_top_level_history_state_and_default(self):
        class Lamp(StateChart):
            off = State(initial=True)
            on = State()
            h = HistoryState()
            default = h.to(off)
            press = off.to(on)
            reset = on.to(h)

        graph = extract(Lamp)
        state_ids = {s.id for s in graph.states}
        assert {"off", "on", "h"} == state_ids
        assert any(t.source == "h" and t.targets == ["off"] for t in graph.transitions)


class TestMediumFixes:
    """Regressions for M1 through M4."""

    async def test_m1_compound_kwargs_accept_any_iterable(self, sm_runner):
        log: list[str] = []

        class IterKwargs(StateChart):
            class box(State.Compound, enter={lambda: log.append("entered")}):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b)

        await sm_runner.start(IterKwargs)
        assert log == ["entered"]

    def test_m2_pre_blueprint_does_not_leak_onto_io_class(self):
        cls = create_machine_class_from_definition(
            "CleanIO",
            states={
                "a": {"initial": True, "on": {"done_state_x": [{"target": "b"}]}},
                "b": {"final": True},
            },
        )
        assert not hasattr(cls, "_pre_blueprint")
        assert {"done_state_x", "done.state.x"} == {e.id for e in cls.events}

    def test_m4_previously_pragma_hidden_branches_are_genuinely_covered(self):
        # 1. Duplicate history default binding (`d1 = d2 = h.to(a)`),
        #    duplicate same-id Event on same transition,
        #    unnamed Event alongside same string event, double-space event string.
        class EdgeDeclarations(StateChart):
            a = State(initial=True)
            b = State()
            c = State(final=True)
            h = HistoryState()
            d1 = d2 = h.to(a)

            t = a.to(b)
            e1 = Event(t, id="go")
            e2 = Event(t, id="go")

            ev = Event()
            b.to(c, event=["finish  extra", ev])
            finish = ev
            back = b.to(h)

        assert {"t", "go", "finish", "extra", "ev", "back"} == {
            e.id for e in EdgeDeclarations.events
        }

        # 2. Inherited protected-name state and event alias (not in subclass.__dict__).
        class BaseProtected(StateChart):
            model = State(initial=True)
            done = State(final=True)
            send = Event(model.to(done), id="go")

        class SubProtected(BaseProtected):
            pass

        sm = SubProtected()
        sm.send("go")
        assert set(sm.configuration_values) == {"done"}

        # 3. Non-callable string callback passed to sealed state's enter inside a subclass body.
        class BaseCB(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        class SubStrCB(BaseCB):
            log: list[str] = []
            BaseCB.b.enter("record")

            def record(self):
                self.log.append("hit")

        sm_cb = SubStrCB()
        sm_cb.send("go")
        assert sm_cb.log == ["hit"]

        # 4. Non-callable string callback passed to compiled event inside a subclass body.
        class SubEventStrCB(BaseCB):
            log: list[str] = []
            BaseCB.go.on("record_ev")

            def record_ev(self):
                self.log.append("ev_hit")

        sm_ev = SubEventStrCB()
        sm_ev.send("go")
        assert sm_ev.log == ["ev_hit"]

        # 5. Subclassing an IO-built statechart with compound + history (token=None blueprints),
        #    and reusing an IO blueprint directly inside a Python class body.
        IOBase = create_machine_class_from_definition(
            "IOCompoundBase",
            states={
                "outer": {
                    "initial": True,
                    "states": {
                        "x": {"initial": True, "on": {"step": [{"target": "y"}]}},
                        "y": {},
                    },
                    "history": {"h": {"type": "shallow"}},
                    "on": {"leave": [{"target": "end"}]},
                },
                "end": {"final": True},
            },
            validate_trap_states=False,
        )

        class PyChildOfIO(IOBase):
            pass

        sm_io = PyChildOfIO()
        sm_io.send("leave")
        assert set(sm_io.configuration_values) == {"end"}

        # Direct token=None StateBlueprint reuse in read_body_blueprint:
        from statemachine.blueprint import _all_descendant_tokens
        from statemachine.blueprint import read_body_blueprint

        io_outer_bp = IOBase.__blueprint__.root.states[0]
        assert _all_descendant_tokens(io_outer_bp) == set()
        stub_io_outer = State()
        stub_io_outer._blueprint = io_outer_bp
        bp_reused, _ = read_body_blueprint(
            state_id="__root__", attrs={"outer": stub_io_outer}, nested=False
        )
        assert bp_reused.states[0].id == "outer"

        # Two compounds in Base sharing the exact same helper function:
        def _shared_fn(self):
            return "ok"

        class BaseSharedHelper(StateChart):
            class c1(State.Compound, initial=True):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b, on="shared_helper")
                shared_helper = _shared_fn

            class c2(State.Compound):
                x = State(initial=True)
                y = State(final=True)
                go2 = x.to(y, on="shared_helper")
                shared_helper = _shared_fn

            switch = c1.to(c2)

        class ChildSharedHelper(BaseSharedHelper):
            pass

        assert ChildSharedHelper().send("go") == "ok"

        # 6. Empty <onexit/> block in IO DefinitionBuilder.
        from statemachine.io.builder import DefinitionBuilder
        from statemachine.io.evaluators import RestrictedEvaluator
        from statemachine.io.model import ExecutableContent
        from statemachine.io.model import State as IOState
        from statemachine.io.model import StateMachineDefinition

        class _DummyHooks:
            def initial_enter_prefix(self, is_invoked):
                return []

            def definition_kwargs(self, definition):
                return {}

            def make_invoker(self, invoke_def):
                raise AssertionError

        builder = DefinitionBuilder(evaluator=RestrictedEvaluator(), hooks=_DummyHooks())
        defn = StateMachineDefinition(
            states={
                "s1": IOState(
                    id="s1",
                    initial=True,
                    onexit=[ExecutableContent(actions=[])],
                )
            }
        )
        bp, _ = builder.build_blueprint(defn, name="EmptyExit", is_invoked=False)
        assert bp.root.states[0].callbacks == ()
