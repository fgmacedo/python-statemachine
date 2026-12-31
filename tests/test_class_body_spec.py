"""Normative specification for reading class bodies across top-level and nested scopes.

Every declaration form must carry the same semantics in a ``StateChart`` body, a
``State.Compound`` body, a ``State.Parallel`` region, and nested compounds, aligned with
SCXML and UML 2.5 where applicable.
"""

import dataclasses
from enum import Enum
from enum import auto
from types import SimpleNamespace

import pytest
from statemachine.blueprint import StateBlueprint
from statemachine.blueprint import StateChartBlueprint
from statemachine.blueprint import StatePathRef
from statemachine.blueprint import TransitionBlueprint
from statemachine.compiler import compile_blueprint
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import TransitionNotAllowed
from statemachine.factory import _PROTECTED_API_ATTRS
from statemachine.spec_parser import names_in_boolean_expr
from statemachine.states import States

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine


def _build_top(body: dict) -> type[StateChart]:
    return type("SpecChart", (StateChart,), body)


def _build_compound(body: dict) -> type[StateChart]:
    outer = type("outer", (State.Compound,), body)
    return type("SpecChart", (StateChart,), {"outer": outer})


def _build_parallel_region(body: dict) -> type[StateChart]:
    region = type("region", (State.Compound,), body)
    side = type("side", (State.Compound,), {"side_idle": State(initial=True)})
    outer = type("outer", (State.Parallel,), {"region": region, "side": side})
    return type("SpecChart", (StateChart,), {"outer": outer})


def _build_nested_compound(body: dict) -> type[StateChart]:
    inner = type("inner", (State.Compound,), body)
    outer = type("outer", (State.Compound,), {"inner": inner})
    return type("SpecChart", (StateChart,), {"outer": outer})


BODY_BUILDERS = [
    pytest.param(_build_top, id="top"),
    pytest.param(_build_compound, id="compound"),
    pytest.param(_build_parallel_region, id="parallel_region"),
    pytest.param(_build_nested_compound, id="nested_compound"),
]

NESTED_BUILDERS = BODY_BUILDERS[1:]
WRAPPER_IDS = {"outer", "inner", "region", "side", "side_idle"}


def _active_leaf(sm: StateChart) -> set[str]:
    return {str(v) for v in sm.configuration_values} - WRAPPER_IDS


class TestBodyParity:
    """Every valid declaration form means the same in every class body."""

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_transition_list_and_single_transition(self, build, sm_runner):
        a, b, c = State(initial=True), State(), State(final=True)
        cls = build({"a": a, "b": b, "c": c, "go": a.to(b)[0], "finish": b.to(c)})

        assert [e.id for e in cls.events] == ["go", "finish"]
        sm = await sm_runner.start(cls)
        assert _active_leaf(sm) == {"a"}
        await sm_runner.send(sm, "go")
        assert _active_leaf(sm) == {"b"}
        await sm_runner.send(sm, "finish")
        assert _active_leaf(sm) == {"c"}

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_event_wrapping_single_and_combined_transitions(self, build, sm_runner):
        a, b, c = State(initial=True), State(), State(final=True)
        cls = build(
            {
                "a": a,
                "b": b,
                "c": c,
                "go": Event(a.to(b)[0], name="Go now", delay=1),
                "finish": Event(b.to(c), name="Finish", internal=True),
            }
        )
        events = {e.id: (e.name, e.delay, e.internal) for e in cls.events}
        assert events == {
            "go": ("Go now", 1, False),
            "finish": ("Finish", 0, True),
        }
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "go", delay=0)
        assert _active_leaf(sm) == {"b"}

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_standalone_event_referenced_by_transition(self, build, sm_runner):
        a, b = State(initial=True), State(final=True)
        go = Event(name="Go now")
        a.to(b, event=go)
        cls = build({"a": a, "b": b, "go": go})

        assert [(e.id, e.name) for e in cls.events] == [("go", "Go now")]
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "go")
        assert _active_leaf(sm) == {"b"}

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_transition_less_event_is_registered_and_accessible(self, build, sm_runner):
        a, b = State(initial=True), State(final=True)
        cls = build({"a": a, "b": b, "go": a.to(b), "knock": Event(name="Knock on the door")})

        assert [(e.id, e.name) for e in cls.events] == [
            ("go", "Go"),
            ("knock", "Knock on the door"),
        ]
        assert cls.knock.id == "knock"
        assert cls.knock.name == "Knock on the door"
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "knock")
        assert _active_leaf(sm) == {"a"}

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_explicit_event_id_exposes_attribute_alias(self, build, sm_runner):
        a, b = State(initial=True), State(final=True)
        cls = build({"a": a, "b": b, "shut": Event(a.to(b), id="door.shut")})

        assert [e.id for e in cls.events] == ["door.shut"]
        assert cls.shut.id == "door.shut"
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, sm.shut.id)
        assert _active_leaf(sm) == {"b"}

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_prefixed_event_expansion(self, build, sm_runner):
        a, b = State(initial=True), State(final=True)
        cls = build({"a": a, "b": b, "done_state_x": a.to(b)})

        assert [e.id for e in cls.events] == ["done_state_x", "done.state.x"]
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "done.state.x")
        assert _active_leaf(sm) == {"b"}

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_from_any_covers_all_non_final_non_history_siblings(self, build, sm_runner):
        a, b, c = State(initial=True), State(), State(final=True)
        h = HistoryState()
        h.to(a)
        # Declare `abort` BEFORE `b` to verify order independence too.
        cls = build(
            {
                "a": a,
                "abort": c.from_.any(),
                "b": b,
                "c": c,
                "h": h,
                "step": a.to(b),
            }
        )
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "step")
        assert _active_leaf(sm) == {"b"}
        await sm_runner.send(sm, "abort")
        assert _active_leaf(sm) == {"c"}

        # History state must NOT gain an `abort` transition.
        history_state = (
            next(s for s in cls.states_map.values() if s.id == "h")
            if "h" in cls.states_map
            else None
        )
        if history_state is not None:
            assert "abort" not in history_state.transitions.unique_events

    async def test_from_any_with_event_kwarg_and_bare_statement_top_and_nested(self, sm_runner):
        """Regression for #758: from_.any(event=...) and bare from_.any() work at every level."""

        class TopOrder(StateChart):
            draft = State(initial=True)
            paid = State()
            cancelled = State(final=True)

            pay = draft.to(paid)
            cancelled.from_.any(event="cancel")

        assert "cancel" in [e.id for e in TopOrder.events]
        sm = await sm_runner.start(TopOrder)
        await sm_runner.send(sm, "pay")
        await sm_runner.send(sm, "cancel")
        assert set(sm.configuration_values) == {"cancelled"}

        class TopOrderAssigned(StateChart):
            draft = State(initial=True)
            paid = State()
            cancelled = State(final=True)

            pay = draft.to(paid)
            stop = cancelled.from_.any(event="cancel")

        assert {e.id for e in TopOrderAssigned.events} == {"pay", "stop", "cancel"}
        sm2 = await sm_runner.start(TopOrderAssigned)
        await sm_runner.send(sm2, "cancel")
        assert set(sm2.configuration_values) == {"cancelled"}

        class NestedOrder(StateChart):
            class order(State.Compound):
                draft = State(initial=True)
                paid = State()
                cancelled = State(final=True)

                pay = draft.to(paid)
                cancelled.from_.any(event="cancel")

        assert "cancel" in [e.id for e in NestedOrder.events]
        sm3 = await sm_runner.start(NestedOrder)
        await sm_runner.send(sm3, "pay")
        await sm_runner.send(sm3, "cancel")
        assert set(sm3.configuration_values) == {"order", "cancelled"}

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_history_inside_states_collection(self, build, sm_runner):
        a, b = State(initial=True), State()
        h = HistoryState()
        h.to(b)
        cls = build(
            {
                "bundle": States({"a": a, "b": b, "h": h}),
                "go": a.to(b) | b.to(a),
                "back": a.to(h),
            }
        )
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "back")
        assert _active_leaf(sm) == {"b"}

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_states_from_enum_parity(self, build, sm_runner):
        class Step(Enum):
            ONE = auto()
            TWO = auto()

        steps = States.from_enum(Step, initial=Step.ONE, final=Step.TWO)
        cls = build({"steps": steps, "advance": steps.ONE.to(steps.TWO)})
        sm = await sm_runner.start(cls)
        assert Step.ONE in sm.configuration_values
        await sm_runner.send(sm, "advance")
        assert Step.TWO in sm.configuration_values


class TestOrderIndependence:
    """Metadata and event binding must not depend on declaration order."""

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    def test_string_event_before_explicit_event_preserves_metadata(self, build):
        a, b, c = State(initial=True), State(), State(final=True)
        b.to(c, event="go")
        cls = build(
            {
                "a": a,
                "b": b,
                "c": c,
                "go": Event(a.to(b), name="Go now!", delay=50),
            }
        )
        (event,) = cls.events
        assert (event.id, event.name, event.delay, event.internal) == ("go", "Go now!", 50, False)

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_standalone_event_declared_after_transition_still_binds(self, build, sm_runner):
        a, b = State(initial=True), State(final=True)
        ev = Event(name="Launch")
        a.to(b, event=ev)
        cls = build({"a": a, "b": b, "launch": ev})
        assert [(e.id, e.name) for e in cls.events] == [("launch", "Launch")]
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "launch")
        assert _active_leaf(sm) == {"b"}


class TestStrictStructuralValidation:
    """Contradictory or invalid declarations raise InvalidDefinition at every level."""

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    def test_transition_from_final_state_rejected_everywhere(self, build):
        a, b = State(initial=True), State(final=True)
        with pytest.raises(InvalidDefinition, match="final state"):
            build({"a": a, "b": b, "go": a.to(b), "back": b.to(a)})

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    def test_multiple_initial_states_rejected_everywhere(self, build):
        a, b = State(initial=True), State(initial=True)
        with pytest.raises(InvalidDefinition, match="one and only one initial state"):
            build({"a": a, "b": b, "go": a.to(b) | b.to(a)})

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    def test_same_state_bound_to_two_names_rejected(self, build):
        shared = State(initial=True)
        other = State(final=True)
        with pytest.raises(InvalidDefinition, match="more than one name|duplicate|already"):
            build({"first": shared, "second": shared, "other": other, "go": shared.to(other)})

    def test_duplicate_state_value_across_tree_rejected(self):
        with pytest.raises(InvalidDefinition, match="Duplicate state value"):

            class DuplicateValues(StateChart):
                class left(State.Compound):
                    idle = State(initial=True)
                    done = State(final=True)
                    go = idle.to(done)

                class right(State.Compound):
                    idle = State(initial=True)
                    done = State(final=True)
                    go = idle.to(done)

                switch = left.to(right) | right.to(left)

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    def test_unnamed_event_without_binding_rejected_everywhere(self, build):
        a, b = State(initial=True), State(final=True)
        a.to(b, event=Event(name="Nameless"))
        with pytest.raises(InvalidDefinition, match="no id"):
            build({"a": a, "b": b})

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    async def test_event_with_transitions_reused_as_event_parameter(self, build, sm_runner):
        a, b, c = State(initial=True), State(), State(final=True)
        slow = Event(a.to(b))
        b.to(c, event=slow)
        cls = build({"a": a, "b": b, "c": c, "slow": slow})
        assert [e.id for e in cls.events] == ["slow"]
        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "slow")
        assert _active_leaf(sm) == {"b"}
        await sm_runner.send(sm, "slow")
        assert _active_leaf(sm) == {"c"}

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    def test_conflicting_explicit_event_metadata_rejected(self, build):
        a, b, c = State(initial=True), State(), State(final=True)
        with pytest.raises(InvalidDefinition, match="conflicting delays"):
            build(
                {
                    "a": a,
                    "b": b,
                    "c": c,
                    "e1": Event(a.to(b), id="go", delay=50),
                    "e2": Event(b.to(c), id="go", delay=10),
                }
            )

        a2, b2, c2 = State(initial=True), State(), State(final=True)
        with pytest.raises(InvalidDefinition, match="conflicting names"):
            build(
                {
                    "a": a2,
                    "b": b2,
                    "c": c2,
                    "e1": Event(a2.to(b2), id="go", name="First"),
                    "e2": Event(b2.to(c2), id="go", name="Second"),
                }
            )

        a3, b3, c3 = State(initial=True), State(), State(final=True)
        with pytest.raises(InvalidDefinition, match="conflicting 'internal'"):
            build(
                {
                    "a": a3,
                    "b": b3,
                    "c": c3,
                    "e1": Event(a3.to(b3), id="go", internal=True),
                    "e2": Event(b3.to(c3), id="go", internal=False),
                }
            )

    def test_history_default_wrapped_in_event_rejected(self):
        with pytest.raises(InvalidDefinition, match="History state default transition"):

            class BadHistoryEvent(StateChart):
                a = State(initial=True)
                h = HistoryState()
                default = Event(h.to(a))
                go = a.to(h)

    def test_undeclared_target_state_rejected(self):
        orphan = State("Orphan")
        with pytest.raises(InvalidDefinition, match="not declared"):

            class BadTarget(StateChart):
                a = State(initial=True)
                go = a.to(orphan)

    def test_unknown_state_path_ref_rejected_by_compiler(self):
        root = StateBlueprint(
            id="__root__",
            name="BadPath",
            states=(StateBlueprint(id="a", initial=True),),
            transitions=(
                TransitionBlueprint(
                    source=StatePathRef(("a",)),
                    targets=(StatePathRef(("missing",)),),
                    events=("go",),
                ),
            ),
        )
        bp = StateChartBlueprint(name="BadPath", root=root)
        with pytest.raises(InvalidDefinition, match="unknown state path"):
            compile_blueprint(bp)

    def test_compound_donedata_on_non_final_rejected(self):
        with pytest.raises(InvalidDefinition, match="donedata"):

            class BadCompound(StateChart):
                class outer(State.Compound, donedata=lambda: 1):
                    a = State(initial=True)
                    b = State(final=True)
                    go = a.to(b)

    def test_sealed_state_decorator_outside_class_body_rejected(self):
        class Base(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        with pytest.raises(InvalidDefinition, match="sealed state outside a class body"):

            @Base.b.enter
            def late_cb(self):
                pass

    async def test_history_state_directly_in_parallel_restores_regions(self, sm_runner):
        class ParallelHistory(StateChart):
            class work(State.Parallel, initial=True):
                h = HistoryState(type="deep")

                class r1(State.Compound):
                    a1 = State(initial=True)
                    a2 = State()
                    step1 = a1.to(a2)

                class r2(State.Compound):
                    b1 = State(initial=True)
                    b2 = State()
                    step2 = b1.to(b2)

            paused = State()
            pause = work.to(paused)
            resume = paused.to(work.h)

        sm = await sm_runner.start(ParallelHistory)
        await sm_runner.send(sm, "step1")
        await sm_runner.send(sm, "step2")
        assert {"a2", "b2"} <= set(sm.configuration_values)
        await sm_runner.send(sm, "pause")
        assert set(sm.configuration_values) == {"paused"}
        await sm_runner.send(sm, "resume")
        assert {"a2", "b2"} <= set(sm.configuration_values)

    @pytest.mark.parametrize("build", BODY_BUILDERS)
    def test_history_default_transition_cannot_have_event_or_guard_or_multiple(self, build):
        a, b = State(initial=True), State()
        h = HistoryState()
        h.to(a, cond="is_ok")
        with pytest.raises(InvalidDefinition, match="[Hh]istory"):
            build({"a": a, "b": b, "h": h, "go": a.to(b), "back": b.to(h)})

        a2, b2 = State(initial=True), State()
        h2 = HistoryState()
        h2.to(a2, event="never")
        with pytest.raises(InvalidDefinition, match="[Hh]istory"):
            build({"a": a2, "b": b2, "h": h2, "go": a2.to(b2), "back": b2.to(h2)})

        a3, b3 = State(initial=True), State()
        h3 = HistoryState()
        h3.to(a3)
        h3.to(b3)
        with pytest.raises(InvalidDefinition, match="[Hh]istory"):
            build({"a": a3, "b": b3, "h": h3, "go": a3.to(b3), "back": b3.to(h3)})

    @pytest.mark.parametrize("build", NESTED_BUILDERS)
    def test_non_callable_attribute_in_nested_state_rejected(self, build):
        a, b = State(initial=True), State(final=True)
        with pytest.raises(InvalidDefinition, match="has_map"):
            build({"has_map": True, "a": a, "b": b, "go": a.to(b)})

        a2, b2 = State(initial=True), State(final=True)
        with pytest.raises(InvalidDefinition, match="flag"):
            build({"flag": property(lambda self: True), "a": a2, "b": b2, "go": a2.to(b2)})


class TestTopLevelHistoryState:
    """UML 2.5 allows HistoryState in the top-level region (root compound state)."""

    async def test_top_level_history_takes_default_before_record_and_restores_after(
        self, sm_runner
    ):
        log: list[str] = []

        class Lamp(StateChart):
            h = HistoryState()
            off = State(initial=True)
            dim = State(final=True)
            on = State()

            @h.to(dim)
            def default(self):
                log.append("default")

            jump_h = off.to(h)
            press = off.to(on)
            reset = on.to(h)

        # `default` on a history state declares no event.
        assert [e.id for e in Lamp.events] == ["jump_h", "press", "reset"]
        assert not hasattr(Lamp, "default")

        # Transitioning to h before any top-level exit takes the default transition.
        sm1 = await sm_runner.start(Lamp)
        assert set(sm1.configuration_values) == {"off"}
        await sm_runner.send(sm1, "jump_h")
        assert set(sm1.configuration_values) == {"dim"}
        assert log == ["default"]

        # Exiting off -> on records root history [off], so on -> h restores off (not dim).
        log.clear()
        sm2 = await sm_runner.start(Lamp)
        await sm_runner.send(sm2, "press")
        assert set(sm2.configuration_values) == {"on"}
        await sm_runner.send(sm2, "reset")
        assert set(sm2.configuration_values) == {"off"}
        assert log == []

    async def test_top_level_history_first_is_not_picked_as_implicit_initial(self, sm_runner):
        class Lamp(StateChart):
            h = HistoryState()
            off = State()
            on = State()

            default = h.to(off)
            press = off.to(on)
            reset = on.to(h)

        assert Lamp.initial_state.id == "off"
        sm = await sm_runner.start(Lamp)
        assert set(sm.configuration_values) == {"off"}

    async def test_top_level_history_without_default_enters_chart_initial(self, sm_runner):
        class Lamp(StateChart):
            validate_trap_states = False
            validate_final_reachability = False

            off = State(initial=True)
            on = State()
            h = HistoryState()

            press = off.to(on)
            reset = on.to(h)

        sm = await sm_runner.start(Lamp)
        await sm_runner.send(sm, "press")
        await sm_runner.send(sm, "reset")
        assert set(sm.configuration_values) == {"off"}


class TestNamespaceAndCallbacks:
    """Clean separation between event registry, class API, and callback lookup."""

    async def test_event_does_not_hijack_model_callback_by_name(self, sm_runner):
        log: list[str] = []

        class Hobbit:
            def walk(self):
                log.append("hobbit.walk")

        class Stroll(StateMachine):
            class shire(State.Compound):
                bag_end = State(initial=True)
                pub = State(final=True)
                walk = Event(bag_end.to(pub, on="walk"), id="stroll")

        sm = await sm_runner.start(Stroll, model=Hobbit())
        await sm_runner.send(sm, "stroll")
        assert log == ["hobbit.walk"]
        assert "pub" in sm.configuration_values

    async def test_protected_library_api_not_overwritten_by_event_or_state(self, sm_runner):
        class Mail(StateChart):
            draft = State(initial=True)
            sent = State(final=True)
            send = draft.to(sent)

        assert "send" in [e.id for e in Mail.events]
        sm = await sm_runner.start(Mail)
        # `sm.send` stays the library method, and sending `"send"` fires the event!
        await sm_runner.send(sm, "send")
        assert set(sm.configuration_values) == {"sent"}

    async def test_decorated_callback_coexists_with_same_named_event(self, sm_runner):
        log: list[str] = []

        class Journey(StateChart):
            a = State(initial=True)
            b = State()
            c = State(final=True)

            go = a.to(b)

            @go.on
            def walk(self):
                log.append("on_go_walk")

            finish = Event(b.to(c), id="walk")

        sm = await sm_runner.start(Journey)
        await sm_runner.send(sm, "go")
        assert log == ["on_go_walk"]
        await sm_runner.send(sm, "walk")
        assert set(sm.configuration_values) == {"c"}

    async def test_dataclass_slots_rebuild_from_dict(self, sm_runner):
        @dataclasses.dataclass(slots=True, init=False, eq=False, repr=False)
        class Base(StateChart):
            def log(self):
                return "logged"

        class Siege(Base):
            gate = State(initial=True)
            hall = State(final=True)
            storm = gate.to(hall, on="log")

        sm = await sm_runner.start(Siege)
        assert await sm_runner.send(sm, "storm") == "logged"
        assert set(sm.configuration_values) == {"hall"}

    def test_send_with_non_event_attribute_name_treated_as_unknown_event(self):
        class Simple(StateMachine):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        sm = Simple()
        with pytest.raises(TransitionNotAllowed):
            sm.send("model")

    async def test_listener_callback_not_hijacked_by_event_descriptor(self, sm_runner):
        log: list[str] = []
        listener = SimpleNamespace(walk=lambda: log.append("listener.walk"))

        class Stroll(StateChart):
            a = State(initial=True)
            b = State(final=True)
            walk = Event(a.to(b, on="walk"), id="stroll")

        sm = await sm_runner.start(Stroll, listeners=[listener])
        await sm_runner.send(sm, "stroll")
        assert log == ["listener.walk"]

    async def test_event_named_as_convention_does_not_fire_on_state_entry(self, sm_runner):
        class ConventionName(StateChart):
            a = State(initial=True)
            b = State()
            c = State(final=True)

            go = a.to(b)
            on_enter_b = b.to(c)

        sm = await sm_runner.start(ConventionName)
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"b"}
        await sm_runner.send(sm, "on_enter_b")
        assert set(sm.configuration_values) == {"c"}

    async def test_protected_state_name_and_event_alias_do_not_clobber_api(self, sm_runner):
        class ClashingNames(StateChart):
            model = State(initial=True)
            done = State(final=True)
            send = Event(model.to(done), id="finish")

        sm = await sm_runner.start(ClashingNames)
        assert sm.model is not ClashingNames.states_map["model"]
        await sm_runner.send(sm, "finish")
        assert set(sm.configuration_values) == {"done"}

        class NestedProtectedEvent(StateChart):
            class box(State.Compound):
                a = State(initial=True)
                b = State(final=True)
                send = a.to(b)

        sm2 = await sm_runner.start(NestedProtectedEvent)
        await sm_runner.send(sm2, "send")
        assert set(sm2.configuration_values) == {"box", "b"}

    async def test_compound_inline_kwargs_and_state_constructor_with_children(self, sm_runner):
        log: list[str] = []
        sub_a = State(initial=True)._set_id("sub_a")
        sub_b = State(final=True)._set_id("sub_b")
        sub_h = HistoryState()._set_id("sub_h")
        manual_compound = State(states=[sub_a, sub_b], history=[sub_h], initial=True)

        class Hybrid(StateChart):
            first = manual_compound
            step = sub_a.to(sub_b, event="step step")

            class second(
                State.Compound,
                enter=lambda: log.append("enter_second"),
                exit=lambda: log.append("exit_second"),
            ):
                leaf = State(initial=True)

            class finished(State.Compound, final=True, donedata=lambda: {"ok": True}):
                pass

            home = second.leaf
            move = first.to(second)
            complete = second.to(finished)

        assert [s.id for s in Hybrid.states] == ["first", "second", "finished"]
        sm = await sm_runner.start(Hybrid)
        await sm_runner.send(sm, "step")
        await sm_runner.send(sm, "move")
        await sm_runner.send(sm, "complete")
        assert log == ["enter_second", "exit_second"]

    def test_top_level_history_missing_callback_raises_invalid_definition(self):
        class BrokenHistory(StateChart):
            off = State(initial=True)
            on = State()
            h = HistoryState()
            default = h.to(off, on="nonexistent_callback")
            press = off.to(on)
            reset = on.to(h)

        with pytest.raises(InvalidDefinition, match="nonexistent_callback"):
            BrokenHistory()

    def test_names_in_boolean_expr_handles_syntax_error(self):
        assert names_in_boolean_expr("invalid +") == set()

    def test_lazy_nested_shell_access_and_caching(self):
        class box(State.Compound):
            a = State(initial=True)
            b = State(final=True)
            h = HistoryState()
            step = a.to(b)

        # Accessing a child/history stub first, then .states/.history reuses cached stubs
        a_stub = box.a
        h_stub = box.h
        assert box.states[0] is a_stub
        assert box.history[0] is h_stub
        # Accessing an unknown attribute raises AttributeError (also traverses history loop)
        with pytest.raises(AttributeError):
            _ = box.does_not_exist
        with pytest.raises(AttributeError):
            _ = a_stub.does_not_exist

    def test_from_sealed_state_does_not_mutate_sealed_source(self):
        class Base(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            go = s1.to(s2)

        class Sub(Base):
            s3 = State(final=True)
            alt = s3.from_(Base.s1)

        assert len(Base.s1.transitions) == 1
        assert len(Sub.s1.transitions) == 2

    def test_compound_inline_invoke_and_event_spec_merge(self):
        from statemachine.invoke import normalize_invoke_callbacks

        assert normalize_invoke_callbacks(None) is None

        invoked: list[str] = []

        class WithInvokeAndMergedEvent(StateChart):
            class active(State.Compound, initial=True, invoke=lambda: invoked.append("ran")):
                a = State(initial=True)
                b = State()
                go = Event(a.to(b), id="go", name="Go Now")

            done = State(final=True)
            finish = Event(active.to(done), id="go", delay=0)

        sm = WithInvokeAndMergedEvent()
        assert invoked == ["ran"]
        assert WithInvokeAndMergedEvent._events["go"].name == "Go Now"
        assert sm.active.is_active

    def test_initial_transition_blueprint_with_event_rejected_by_compiler(self):
        bp = StateChartBlueprint(
            name="BadInitial",
            root=StateBlueprint(
                id="__root__",
                states=(StateBlueprint(id="s1", initial=True),),
                transitions=(
                    TransitionBlueprint(
                        source=StatePathRef(("s1",)),
                        targets=(StatePathRef(("s1",)),),
                        events=("go",),
                        initial=True,
                    ),
                ),
            ),
        )
        with pytest.raises(InvalidDefinition, match="Initial transitions"):
            compile_blueprint(bp)

    def test_io_dict_multi_target_unknown_and_space_separated_event_key(self):
        from statemachine.io import create_machine_class_from_definition

        with pytest.raises(InvalidDefinition, match="Unknown target state 'missing'"):
            create_machine_class_from_definition(
                "BadMultiTarget",
                {
                    "a": {"initial": True, "on": {"go": [{"target": "b missing"}]}},
                    "b": {"final": True},
                },
            )

        cls = create_machine_class_from_definition(
            "SpaceKeyEvent",
            {
                "a": {"initial": True, "on": {"go run": [{"target": "b"}]}},
                "b": {"final": True},
            },
        )
        assert {"go", "run"} <= set(cls._events)

    def test_direct_low_level_add_apis(self):
        from statemachine.callbacks import CallbackGroup
        from statemachine.callbacks import CallbackSpecList
        from statemachine.events import Events
        from statemachine.transition import Transition
        from statemachine.transition_list import TransitionList

        specs = CallbackSpecList()
        assert specs.add(None, group=CallbackGroup.ON) is specs
        specs.add("on_custom", group=CallbackGroup.ON, is_convention=True)
        specs.add("on_custom", group=CallbackGroup.ON, is_convention=True)
        assert "on_custom" in specs.conventional_specs

        ev = Events()
        assert ev.add(None) is ev

        s1 = State(initial=True, exit="on_leave")
        assert len(s1._specs.items) == 1
        s2 = State()
        t1 = Transition(s1, s2)
        t2 = Transition(s2, s1)
        tl1 = TransitionList([t1])
        tl2 = TransitionList([t2])
        combined = tl1 | [t2]
        assert len(combined) == 2
        tl1.add_transitions(tl2)
        assert len(tl1) == 2

    async def test_guards_can_read_runtime_machine_properties(self, sm_runner):
        class GuardProps(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b, cond="current_state_value and configuration_values and allowed_events")

        sm = await sm_runner.start(GuardProps)
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"b"}

    @pytest.mark.parametrize(
        "name",
        sorted(n for n in _PROTECTED_API_ATTRS if not (n.startswith("__") and n.endswith("__"))),
    )
    async def test_every_protected_api_name_works_as_state_and_event(self, name, sm_runner):
        ns_state = {
            name: State(initial=True),
            "other": State(final=True),
        }
        ns_state["advance"] = ns_state[name].to(ns_state["other"])
        cls_state = type(f"State_{name}", (StateChart,), ns_state)
        sm_s = await sm_runner.start(cls_state)
        assert name in sm_s.configuration_values
        await sm_runner.send(sm_s, "advance")
        assert set(sm_s.configuration_values) == {"other"}

        s1 = State(initial=True)
        s2 = State(final=True)
        cls_event = type(f"Event_{name}", (StateChart,), {"s1": s1, "s2": s2, name: s1.to(s2)})
        sm_e = await sm_runner.start(cls_event)
        await sm_runner.send(sm_e, name)
        assert set(sm_e.configuration_values) == {"s2"}

    async def test_protected_metaclass_attrs_and_top_level_protected_history(self, sm_runner):
        class EventNamedStatesMap(StateChart):
            a = State(initial=True)
            b = State(final=True)
            states_map = a.to(b)

        assert set(EventNamedStatesMap.states_map) == {"a", "b"}
        sm = await sm_runner.start(EventNamedStatesMap)
        await sm_runner.send(sm, "states_map")
        assert set(sm.configuration_values) == {"b"}

        class ProtectedNames(StateChart):
            name = State(initial=True)
            id = State(final=True)
            model = HistoryState()
            send = model.to(name)
            go = name.to(id)

        assert ProtectedNames.name == "ProtectedNames"
        assert ProtectedNames.id == "protectednames"
        assert not hasattr(ProtectedNames, "model")
        assert callable(ProtectedNames.send)
        sm2 = await sm_runner.start(ProtectedNames)
        await sm_runner.send(sm2, "go")
        assert set(sm2.configuration_values) == {"id"}

    def test_graph_validation_multi_target_and_undefaulted_top_level_history(self):
        from statemachine.io import create_machine_class_from_definition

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

    def test_read_body_blueprint_reuses_tokenless_io_state_blueprint(self):
        from statemachine.blueprint import _collect_bp_descendant_tokens
        from statemachine.blueprint import read_body_blueprint
        from statemachine.io import create_machine_class_from_definition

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
        io_outer_bp = IOBase.__blueprint__.root.states[0]
        tokens: set[int] = set()
        _collect_bp_descendant_tokens(io_outer_bp, tokens)
        assert tokens == set()
        stub_io_outer = State()
        stub_io_outer._blueprint = io_outer_bp
        bp_reused, _ = read_body_blueprint(
            state_id="__root__", attrs={"outer": stub_io_outer}, nested=False
        )
        assert bp_reused.states[0].id == "outer"

    def test_nested_shell_transitions_mutation_does_not_leak_across_classes(self):
        class FirstChart(StateChart):
            class comp(State.Compound, initial=True):
                a = State(initial=True)
                b = State()
                step = a.to(b)

            done = State(final=True)
            comp.transitions.add_transitions(comp.to(done))
            finish = comp.to(done)

        class SecondChart(StateChart):
            class comp(State.Compound, initial=True):
                x = State(initial=True)
                y = State(final=True)
                go = x.to(y)

        sm1 = FirstChart()
        sm1.finish()
        assert sm1.done.is_active

        sm2 = SecondChart()
        sm2.go()
        assert "y" in sm2.configuration_values

    def test_state_parallel_accepts_explicit_parallel_kwarg(self):
        class ExplicitParallelChart(StateChart):
            class par(State.Parallel, parallel=True, initial=True):
                class r1(State.Compound):
                    a = State(initial=True)

                class r2(State.Compound):
                    b = State(initial=True)

        sm = ExplicitParallelChart()
        assert {"par", "r1", "a", "r2", "b"} == set(sm.configuration_values)

    def test_to_single_list_target_and_reused_compiled_transition_order(self):
        class SingleListTargetChart(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to([b])

        sm_list = SingleListTargetChart()
        sm_list.go()
        assert list(sm_list.configuration_values) == ["b"]

        from statemachine.transition_list import TransitionList

        class ParentOrderChart(StateChart):
            validate_trap_states = False
            a = State(initial=True)
            b = State()
            c = State()
            go = a.to(b) | a.to(c)

        class ChildOrderChart(ParentOrderChart):
            jump = TransitionList([ParentOrderChart.a.transitions[1]])

        sm_order = ChildOrderChart()
        sm_order.go()
        assert list(sm_order.configuration_values) == ["b"]

    async def test_states_collection_named_like_protected_api_does_not_overwrite_method(
        self, sm_runner
    ):
        class E(Enum):
            a = 1
            b = 2

        class ProtectedBundle(StateChart):
            send = States.from_enum(E, initial=E.a, final=E.b)
            go = send.a.to(send.b)

        sm = await sm_runner.start(ProtectedBundle)
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {E.b}

    def test_initial_transition_with_cond_and_targetless_history_default_rejected(self):
        from statemachine.io import create_machine_class_from_definition

        with pytest.raises(InvalidDefinition, match="Initial transitions"):
            create_machine_class_from_definition(
                "BadInitialCond",
                {
                    "box": {
                        "initial": True,
                        "states": {"a": {"initial": True}, "b": {"final": True}},
                        "transitions": [{"target": "b", "initial": True, "cond": "flag"}],
                    }
                },
            )

        with pytest.raises(InvalidDefinition, match="must specify a target"):

            class TargetlessHistory(StateChart):
                a = State(initial=True)
                b = State()
                h = HistoryState()
                h.to(None)
                go = a.to(b)
                back = b.to(h)

    async def test_root_history_default_callback_resolves_top_level_scope(self, sm_runner):
        log: list[str] = []

        class RootHistoryScoped(StateChart):
            h = HistoryState()

            class work(State.Compound, initial=True):
                s1 = State(initial=True)
                s2 = State(final=True)
                step = s1.to(s2)

                @s1.enter
                def setup(self):
                    log.append("work_s1")

            other = State()
            h.to(work, on="setup")
            leave = work.to(other)
            resume = other.to(h)

            @other.enter
            def setup(self):
                log.append("top_setup")

        sm = await sm_runner.start(RootHistoryScoped)
        assert log == ["work_s1"]
        await sm_runner.send(sm, "leave")
        assert log == ["work_s1", "top_setup"]
