import gc
import pickle
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from statemachine._body_scope import _active_scopes
from statemachine._body_scope import current_body_scope
from statemachine._body_scope import pop_body_scope
from statemachine._body_scope import push_body_scope
from statemachine.blueprint import HistoryBlueprint
from statemachine.blueprint import StateBlueprint
from statemachine.blueprint import StateBodyOptions
from statemachine.blueprint import StateChartBlueprint
from statemachine.blueprint import StatePathRef
from statemachine.blueprint import TransitionBlueprint
from statemachine.blueprint import _state_to_blueprint
from statemachine.callback_names import ambiguous_callback_names
from statemachine.callback_names import check_callback_names
from statemachine.callback_names import scoped_ambiguous_callback_names
from statemachine.callbacks import _GENERIC_AFTER_TRANSITION
from statemachine.callbacks import _GENERIC_BEFORE_TRANSITION
from statemachine.callbacks import _GENERIC_ENTER_STATE
from statemachine.callbacks import _GENERIC_EXIT_STATE
from statemachine.callbacks import _GENERIC_INVOKE_STATE
from statemachine.callbacks import _GENERIC_ON_TRANSITION
from statemachine.callbacks import CallbackGroup
from statemachine.callbacks import CallbackSpecList
from statemachine.compiler import compile_blueprint
from statemachine.exceptions import InvalidDefinition
from statemachine.graph import visit_connected_states
from statemachine.model import Model
from statemachine.transition import Transition

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine


class _PicklableCompiledSC(StateChart):
    class comp(State.Compound, initial=True):
        a = State(initial=True)
        b = State()
        step = a.to(b, on="act") | b.to(a, on="act")

    out = State()
    leave = comp.to(out)
    back = out.to(comp)

    def act(self):
        return "ok"


class TestConventionSingletonsAndLazyGroupers:
    def test_generic_singletons_shared_across_states_and_transitions(self):
        class SM(StateChart):
            a = State(initial=True)
            b = State(final=True)

            go = a.to(b)

        assert SM.a._specs._groupers is None
        assert SM.b._specs._groupers is None

        a_items = SM.a._specs.items
        b_items = SM.b._specs.items
        assert _GENERIC_ENTER_STATE in a_items
        assert _GENERIC_EXIT_STATE in a_items
        assert _GENERIC_INVOKE_STATE in a_items
        assert a_items[0] is b_items[0] is _GENERIC_ENTER_STATE
        assert a_items[2] is b_items[2] is _GENERIC_EXIT_STATE
        assert a_items[4] is b_items[4] is _GENERIC_INVOKE_STATE

        t = SM.a.transitions.transitions[0]
        assert t._specs._groupers is None
        assert t._specs.items[0] is _GENERIC_BEFORE_TRANSITION
        assert t._specs.items[1] is _GENERIC_ON_TRANSITION
        assert t._specs.items[5] is _GENERIC_AFTER_TRANSITION

        enter_grouper = SM.a._specs.grouper(CallbackGroup.ENTER)
        assert SM.a._specs._groupers is not None
        assert SM.a._specs.grouper(CallbackGroup.ENTER) is enter_grouper
        exit_grouper = SM.a._specs.grouper(CallbackGroup.EXIT)
        assert exit_grouper is not enter_grouper

    def test_deduplication_for_state_id_state_and_event_transition(self):
        class SM(StateChart):
            state = State(initial=True)
            done = State(final=True)

            transition = state.to(done)

        enter_specs = [s for s in SM.state._specs.items if s.group == CallbackGroup.ENTER]
        assert len(enter_specs) == 1
        assert enter_specs[0] is _GENERIC_ENTER_STATE

        t = SM.state.transitions.transitions[0]
        before_specs = [s for s in t._specs.items if s.group == CallbackGroup.BEFORE]
        on_specs = [s for s in t._specs.items if s.group == CallbackGroup.ON]
        after_specs = [s for s in t._specs.items if s.group == CallbackGroup.AFTER]
        assert len(before_specs) == 1
        assert len(on_specs) == 1
        assert len(after_specs) == 1

    def test_deduplication_when_inline_callback_matches_generic_convention(self):
        class SM(StateChart):
            a = State(initial=True, enter="on_enter_state")
            b = State(final=True)

            go = a.to(b, before="before_transition", after="after_transition")

            def on_enter_state(self):
                pass

            def before_transition(self):
                pass

            def after_transition(self):
                pass

        enter_specs = [s for s in SM.a._specs.items if s.func == "on_enter_state"]
        assert len(enter_specs) == 1

        t = SM.a.transitions.transitions[0]
        assert len([s for s in t._specs.items if s.func == "before_transition"]) == 1
        assert len([s for s in t._specs.items if s.func == "after_transition"]) == 1

    def test_eventless_transition_fast_path_reuses_generic_singletons(self):
        class SM(StateChart):
            a = State(initial=True)
            b = State(final=True)

            a.to(b)

        t = SM.a.transitions.transitions[0]
        assert tuple(t._specs.items) == (
            _GENERIC_BEFORE_TRANSITION,
            _GENERIC_ON_TRANSITION,
            _GENERIC_AFTER_TRANSITION,
        )

    def test_callback_spec_list_clear(self):
        specs = CallbackSpecList()
        specs._add_convention_spec(_GENERIC_ENTER_STATE)
        assert len(specs.items) == 1
        specs.clear()
        assert specs.items == []


class TestBodyScopeFastPath:
    def test_outside_class_body_short_circuits_and_handles_lingering_scope(self):
        assert not _active_scopes
        assert current_body_scope() is None
        assert pop_body_scope({}) is None

        ns = push_body_scope()
        try:
            assert len(_active_scopes) == 1
            assert current_body_scope() is None
        finally:
            pop_body_scope(ns)
        assert not _active_scopes


class TestBlueprintAndMroFastPaths:
    def test_raw_transition_instance_and_targetless_in_class_body(self):
        class SM(StateChart):
            a = State(initial=True)
            b = State(final=True)

            ping = a.to(None)
            finish = Transition(a, b)

        sm = SM()
        sm.send("ping")
        assert list(sm.configuration_values) == ["a"]
        sm.send("finish")
        assert list(sm.configuration_values) == ["b"]

    def test_state_to_blueprint_default_origin_scopes_and_history_only_validation(self):
        st = State("Solo", initial=True)
        bp = _state_to_blueprint(
            "solo",
            st,
            scope_id=42,
            machine_owned_funcs=set(),
            known_tokens=(),
            bound_transition_index={},
        )
        assert bp.origin_scopes == frozenset({42})
        assert bp.scope_id is None

        with pytest.raises(InvalidDefinition, match="must declare at least one child"):

            class BadHistoryOnly(StateChart):
                broken = State("Broken", initial=True, history=[HistoryState()])
                done = State(final=True)
                go = broken.to(done)

    def test_mro_merge_skips_state_blueprint_cloning_without_from_any(self):
        class Base(StateChart):
            a = State(initial=True)
            b = State(final=True)

            go = a.to(b)

        class Sub(Base):
            pass

        base_root = Base.__own_blueprint__
        merged_root = Sub.__blueprint__.root
        assert merged_root.states[0] is base_root.states[0]
        assert merged_root.states[1] is base_root.states[1]
        assert merged_root.transitions is base_root.transitions
        assert merged_root.events is base_root.events

        with pytest.raises(AttributeError):
            Sub.__blueprint__.name = "Mutated"  # type: ignore[misc]
        with pytest.raises(AttributeError):
            merged_root.id = "mutated"  # type: ignore[misc]
        with pytest.raises(AttributeError):
            merged_root.transitions[0].order = 99  # type: ignore[misc]
        with pytest.raises(AttributeError):
            StateBodyOptions().initial = True  # type: ignore[misc]

    def test_expanded_prefix_transition_lowering_and_history_immutability(self):
        class ErrSM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            h = HistoryState()
            default_h = h.to(a)
            error_boom = a.to(b)

        with pytest.raises(AttributeError):
            ErrSM.__own_blueprint__.history[0].id = "mutated"  # type: ignore[misc]

        sm = ErrSM()
        sm.send("error.boom")
        assert sm.b.is_active


class TestAmbiguousCallbackNamesFastPath:
    def test_prefix_fast_path_and_history_traversal(self):
        class SafeSM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        assert SafeSM._ambiguous_callback_names == frozenset()
        assert ambiguous_callback_names(SafeSM._root_state) == frozenset()

        class WithHistoryAndEnterEvent(StateChart):
            class p(State.Compound, initial=True):
                s1 = State(initial=True)
                s2 = State()
                h = HistoryState()
                default_h = h.to(s1)
                step = s1.to(s2)

            done = State(final=True)
            enter_s1 = p.to(done)

        assert WithHistoryAndEnterEvent._ambiguous_callback_names == frozenset({"on_enter_s1"})

    def test_scoped_ambiguous_and_check_callback_names(self):
        with pytest.warns(DeprecationWarning, match="on_enter_a"):
            check_callback_names("Demo", ["on_enter_a"], stacklevel=1)

        with pytest.raises(InvalidDefinition, match="on_init_p"):
            check_callback_names("Demo", ["on_init_p"], stacklevel=1)

        check_callback_names("Demo", [], stacklevel=1)

        with pytest.warns(DeprecationWarning, match="on_enter_inner"):

            class ScopedClash(StateChart):
                class c1(State.Compound, initial=True):
                    inner = State(initial=True)
                    enter_inner = inner.to.itself()

                    def on_enter_inner(self):
                        pass

                class c2(State.Compound):
                    other = State(initial=True)

                    def on_enter_inner(self):
                        pass

                done = State(final=True)
                step_c2 = c1.to(c2)
                finish = c2.to(done)

        found = scoped_ambiguous_callback_names(ScopedClash._root_state, ScopedClash._scoped_specs)
        assert found == {"on_enter_inner"}

    def test_compiled_statechart_pickle_roundtrip_drops_transient_id_caches_and_has_no_locks(self):
        sm = _PicklableCompiledSC()
        assert sm.step() == "ok"
        assert len(_PicklableCompiledSC._compiled._event_match_cache) > 0
        assert len(_PicklableCompiledSC._compiled._default_plan_cache) > 0

        restored_compiled = pickle.loads(pickle.dumps(_PicklableCompiledSC._compiled))
        assert restored_compiled._event_match_cache == {}
        assert restored_compiled._default_plan_cache == {}
        assert restored_compiled._named_chain_cache == {}
        assert restored_compiled.events.keys() == _PicklableCompiledSC._compiled.events.keys()

        restored_comp = restored_compiled.states["comp"]
        restored_a = restored_compiled.states["a"]
        nested_transition = restored_a.transitions.transitions[0]
        assert restored_compiled.transition_owners[nested_transition._specs._uid] is restored_comp
        init_t = restored_compiled.initial_transition_for(restored_comp)
        assert init_t._specs._uid == 0
        assert init_t.on.key == "ON@0"

    def test_dataclass_slots_rebuild_after_first_instantiation_preserves_callbacks(self):
        import dataclasses

        calls: list[str] = []

        class SlotCandidateSM(StateMachine):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)

            def on_enter_b(self):
                calls.append("entered_b")

        first = SlotCandidateSM()
        first.go()
        assert calls == ["entered_b"]

        RebuiltSM = dataclasses.dataclass(slots=True)(SlotCandidateSM)
        rebuilt_inst = RebuiltSM.__new__(RebuiltSM)
        StateMachine.__init__(rebuilt_inst)
        rebuilt_inst.go()
        assert calls == ["entered_b", "entered_b"]


class TestFinalTransitionValidationAndGraphHelpers:
    def test_nested_final_with_outgoing_transition_rejected(self):
        with pytest.raises(InvalidDefinition, match="Cannot declare transitions from final state"):

            class BadNestedFinal(StateChart):
                class p(State.Compound, initial=True):
                    a = State(initial=True)
                    f = State(final=True)
                    to_f = a.to(f)
                    illegal = f.to(a)

                done = State(final=True)
                finish = p.to(done)

    def test_visit_connected_states(self):
        class SM(StateChart):
            a = State(initial=True)
            b = State()
            c = State(final=True)
            go = a.to(b)
            loop = b.to(a)
            done = b.to(c)

        visited = {s.id for s in visit_connected_states(SM.initial_state)}
        assert visited == {"a", "b", "c"}


class TestCompiledInitialAndBlueprintPaths:
    def test_default_initial_entry_states_all_topologies_and_caching(self):
        class Atomic(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        first = Atomic._compiled.default_initial_entry_states()
        assert first == (Atomic.a,)
        assert Atomic._compiled.default_initial_entry_states() is first
        assert Atomic._compiled.has_inline_callbacks is False

        class CompoundWithHistory(StateChart):
            class p(State.Compound, initial=True):
                s1 = State(initial=True)
                s2 = State()
                h = HistoryState()
                h.to(s1)
                step = s1.to(s2)

            done = State(final=True)
            finish = p.to(done)

        assert CompoundWithHistory._compiled.default_initial_entry_states() == (
            CompoundWithHistory.p,
            CompoundWithHistory.p.s1,
        )

        class ParallelInit(StateChart):
            class par(State.Parallel, initial=True):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    a2 = State(final=True)
                    go1 = a1.to(a2)

                class r2(State.Compound):
                    b1 = State(initial=True)
                    b2 = State(final=True)
                    go2 = b1.to(b2)

            end = State(final=True)
            finish = par.to(end)

        entries = ParallelInit._compiled.default_initial_entry_states()
        assert entries is not None
        assert [s.id for s in entries] == ["par", "r1", "a1", "r2", "b1"]

        class AbstractSM(StateChart):
            pass

        assert AbstractSM._compiled.default_initial_entry_states() is None

        class FinalInit(StateChart):
            done = State(initial=True, final=True)

        assert FinalInit._compiled.default_initial_entry_states() is None

        class EmptyRegionInit(StateChart):
            allow_empty_regions = True
            validate_disconnected_states = False

            class comp(State.Compound, initial=True):
                a = State()
                b = State()
                step = a.to(b)

            end = State(final=True)
            finish = comp.to(end)

        assert EmptyRegionInit._compiled.default_initial_entry_states() == (EmptyRegionInit.comp,)

        class DeepInitialTarget(StateChart):
            class outer(State.Compound, initial=True):
                class inner(State.Compound):
                    a = State(initial=True)
                    b = State()
                    step = a.to(b)

            outer.to(outer.inner.a, initial=True)
            end = State(final=True)
            finish = outer.to(end)

        assert DeepInitialTarget._compiled.default_initial_entry_states() == (
            DeepInitialTarget.outer,
            DeepInitialTarget.outer.inner,
            DeepInitialTarget.outer.inner.a,
        )

        hist_comp = StateBlueprint(
            id="comp",
            value="comp",
            initial=True,
            states=(StateBlueprint(id="s1", value="s1"),),
            history=(
                HistoryBlueprint(
                    id="h",
                    value="h",
                    transitions=(
                        TransitionBlueprint(
                            source=StatePathRef(("comp", "h")),
                            targets=(StatePathRef(("comp", "s1")),),
                        ),
                    ),
                ),
            ),
            transitions=(
                TransitionBlueprint(
                    source=StatePathRef(("comp",)),
                    targets=(StatePathRef(("comp", "h")),),
                    initial=True,
                ),
            ),
        )
        hist_init_compiled = compile_blueprint(
            StateChartBlueprint(
                name="HistInit",
                root=StateBlueprint(id="__root__", states=(hist_comp,)),
                validate_disconnected_states=False,
            )
        )
        assert hist_init_compiled.default_initial_entry_states() is None

        class ParallelWithFinalInitChild(StateChart):
            class par(State.Parallel, initial=True):
                class r1(State.Compound):
                    f = State(initial=True, final=True)

                class r2(State.Compound):
                    b1 = State(initial=True)
                    b2 = State(final=True)
                    go2 = b1.to(b2)

            end = State(final=True)
            finish = par.to(end)

        assert ParallelWithFinalInitChild._compiled.default_initial_entry_states() is None

    def test_has_inline_callbacks_and_no_grouper_allocation_in_callback_index(self):
        class NoInline(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        NoInline()
        assert NoInline._compiled.has_inline_callbacks is False
        assert NoInline.a._specs._groupers is None
        assert NoInline.a.transitions.transitions[0]._specs._groupers is None

        class WithInline(StateChart):
            a = State(initial=True, enter="mark")
            b = State(final=True)
            go = a.to(b)

            def mark(self):
                pass

        assert WithInline._compiled.has_inline_callbacks is True

    def test_nested_state_factory_option_variants_and_lazy_shell_specs(self):
        entered = []

        class CustomBase(State.Compound):
            pass

        class SM(StateChart):
            class c_extra(State.Compound, initial=True, value="custom_c"):
                x = State(initial=True)
                y = State()
                step = x.to(y)

            class p_extra(State.Parallel, enter=lambda: entered.append("p")):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    a2 = State(final=True)
                    go1 = a1.to(a2)

                class r2(State.Compound):
                    b1 = State(initial=True)
                    b2 = State(final=True)
                    go2 = b1.to(b2)

            @c_extra.enter
            def on_c(self):
                entered.append("c")

            to_p = c_extra.to(p_extra)
            back = p_extra.to(c_extra)

        sm = SM()
        assert entered == ["c"]
        sm.to_p()
        assert entered == ["c", "p"]
        assert CustomBase._blueprint is not None

        class _ExtraBase:
            pass

        class MultiBase(State.Compound, _ExtraBase):
            s = State(initial=True)

        assert MultiBase._blueprint is not None

    def test_transition_compiled_and_internal_validation(self):
        a = State(initial=True)._set_id("a")
        b = State()._set_id("b")
        assert Transition(a, [a, b]).targets == [a, b]
        t_none = Transition._compiled(a, None)
        assert t_none.targets == []
        t_list = Transition._compiled(a, [a, b])
        assert t_list.targets == [a, b]
        with pytest.raises(InvalidDefinition, match="Not a valid internal transition"):
            Transition._compiled(a, b, internal=True)

    def test_graph_disconnected_multi_target_and_targetless(self):
        class MultiTarget(StateChart):
            class par(State.Parallel):
                class r1(State.Compound):
                    a1 = State(initial=True)
                    a2 = State()
                    go1 = a1.to(a2)

                class r2(State.Compound):
                    b1 = State(initial=True)
                    b2 = State()
                    go2 = b1.to(b2)

            idle = State(initial=True)
            ping = idle.to(None)
            enter_both = idle.to(par.r1.a2) | par.to(idle)

        sm = MultiTarget()
        sm.ping()
        assert sm.idle.is_active

    def test_io_dict_fast_paths_and_edge_cases(self):
        from statemachine.io import create_machine_class_from_definition

        cls = create_machine_class_from_definition(
            "IOCompoundHistory",
            states={
                "p": {
                    "initial": True,
                    "states": {
                        "a": {"initial": True, "on": {"error_boom": [{"target": "b"}]}},
                        "b": {"on": {"back": [{"target": "a"}]}},
                    },
                    "history": {"h": {"type": "shallow"}},
                },
                "done": {"final": True},
            },
            validate_final_reachability=False,
            validate_disconnected_states=False,
            validate_trap_states=False,
        )
        assert cls.__blueprint__.root.states[1].scope_id is None
        assert cls.__blueprint__.root.states[0].scope_id is not None
        sm = cls()
        sm.send("error.boom")
        assert "b" in sm.configuration_values

        with pytest.raises(InvalidDefinition, match="Unknown key"):
            create_machine_class_from_definition(
                "BadIO",
                states={"a": {"initial": True, "bogus": 1}},
            )


class _PicklableBoundEventSM(StateChart):
    a = State(initial=True)
    b = State(final=True)
    go = a.to(b)


class TestLazyCallbackIndexAndSpecMaterialization:
    def test_lazy_callback_index_skipped_on_callback_free_machine_and_materialized_on_demand(self):
        class CleanSM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        sm = CleanSM()
        assert "_all_conventional_names" not in CleanSM.__dict__
        assert CleanSM.a._specs._pending_setup is not None

        seen: list[str] = []

        class Listener:
            def on_enter_b(self):
                seen.append("listener_b")

        sm.add_listener(Listener())
        assert "_all_conventional_names" in CleanSM.__dict__
        assert CleanSM.a._specs._pending_setup is None
        sm.go()
        assert seen == ["listener_b"]

        class DynamicSM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        DynamicSM()
        assert "_all_conventional_names" not in DynamicSM.__dict__

        dyn_seen: list[str] = []
        DynamicSM.on_enter_b = lambda self: dyn_seen.append("dyn_b")  # type: ignore[attr-defined]
        sm2 = DynamicSM()
        sm2.go()
        assert dyn_seen == ["dyn_b"]

    def test_lazy_callback_spec_list_materialize_via_conventional_specs_and_empty_access(self):
        specs = CallbackSpecList()
        assert specs.conventional_specs == set()
        specs._materialize()

        class SM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        assert SM.a._specs._pending_setup is not None
        assert "on_enter_a" in SM.a._specs.conventional_specs
        assert SM.a._specs._pending_setup is None

    def test_event_from_spec_variants_copy_and_pickle(self):
        import copy
        import pickle

        from statemachine.blueprint import EventSpec

        for spec in (
            EventSpec(id="go"),
            EventSpec(id="go", name="Run", delay=5, internal=False),
            EventSpec(id="ping", internal=True),
            EventSpec(id="*"),
            EventSpec(id="error.*"),
            EventSpec(id="done."),
        ):
            ev = Event._from_spec(spec)
            ref_ev = Event(id=spec.id, name=spec.name, delay=spec.delay, internal=spec.internal)
            assert ev == ref_ev
            assert ev.id == ref_ev.id
            assert ev.name == ref_ev.name
            assert ev.delay == ref_ev.delay
            assert ev.internal == ref_ev.internal
            assert ev._match_exact == ref_ev._match_exact
            assert ev._match_prefix == ref_ev._match_prefix
            assert ev._explicit_name == ref_ev._explicit_name
            assert ev._explicit_delay == ref_ev._explicit_delay
            assert ev._explicit_internal == ref_ev._explicit_internal
            assert ev._has_real_id is True
            assert copy.copy(ev) == ev
            unpickled = pickle.loads(pickle.dumps(ev))
            assert unpickled == ev
            assert unpickled.name == ev.name

    def test_instance_state_direct_init_and_shared_ref(self):
        from statemachine.state import InstanceState

        class SM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        sm = SM()
        assert sm.a._machine is sm.b._machine
        direct = InstanceState(SM.a, sm, {})
        assert direct == SM.a
        assert direct.is_active is True

    def test_detached_bound_event_model_binding_pickle_and_machine_kwarg(self):
        assert "_cached_mro_attrs" not in Model.__dict__

        class SM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        fn = SM().go
        gc.collect()
        fn()
        assert fn._sm is not None
        assert fn._sm.b.is_active

        m = Model()
        SM(model=m).bind_events_to(m)
        gc.collect()
        m.go()  # type: ignore[attr-defined]
        assert m.state == "b"

        sm = _PicklableBoundEventSM()
        bev = pickle.loads(pickle.dumps(sm.go))
        del sm
        gc.collect()
        bev()
        assert bev._sm is not None
        assert bev._sm.b.is_active

        sm2 = SM()
        with pytest.raises(TypeError, match="machine"):
            sm2.go(machine="custom")

    def test_custom_dir_and_getattr_callbacks_are_not_skipped(self):
        class DynamicDirSM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

            def __init__(self):
                self.calls: list[str] = []
                super().__init__()

            def __dir__(self):
                return [*super().__dir__(), "on_go", "on_enter_b"]

            def __getattr__(self, name: str):
                if name in ("on_go", "on_enter_b"):
                    return lambda: self.calls.append(name)
                raise AttributeError(name)

        sm = DynamicDirSM()
        sm.go()
        assert sm.calls == ["on_go", "on_enter_b"]

    def test_concurrent_first_instantiation_builds_callback_index_safely(self):
        class ConcurrentSM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b, before="before_go")

            def __init__(self):
                self.log: list[str] = []
                super().__init__()

            def on_enter_a(self):
                self.log.append("enter_a")

            def before_go(self):
                self.log.append("before_go")

            def on_go(self):
                self.log.append("on_go")

            def on_enter_b(self):
                self.log.append("enter_b")

        assert "_all_conventional_names" not in ConcurrentSM.__dict__
        barrier = threading.Barrier(8)

        def worker() -> list[str]:
            barrier.wait(timeout=5)
            sm = ConcurrentSM()
            sm.go()
            return sm.log

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(worker) for _ in range(8)]
            results = [f.result(timeout=5) for f in futures]

        assert results == [["enter_a", "before_go", "on_go", "enter_b"]] * 8
        ConcurrentSM._build_callback_index()
        ConcurrentSM._refresh_mro_attrs_cache()

    def test_fast_initial_activation_with_transition_only_vs_on_init_callbacks(self):
        from statemachine.signature import SignatureAdapter

        calls: list[str] = []

        class CompoundTransitionOnlySC(StateChart):
            class active(State.Compound, initial=True):
                s1 = State(initial=True)
                s2 = State()
                step = s1.to(s2, on="record_step")

            done = State(final=True)
            finish = active.to(done)
            internal_ping = Event(
                active.s1.to.itself(internal=True),
                name="Ping",
                delay=0,
                internal=True,
            )
            delayed_finish = Event(active.s2.to(done), delay=25, internal=False)

            def record_step(self):
                calls.append("step")

        sm1 = CompoundTransitionOnlySC()
        sm2 = CompoundTransitionOnlySC()
        assert list(sm1.configuration_values) == ["active", "s1"]
        assert list(sm2.configuration_values) == ["active", "s1"]
        assert sm1.internal_ping.internal is True
        assert sm1.internal_ping._explicit_name == "Ping"
        assert sm1.internal_ping._explicit_delay == 0
        assert sm1.delayed_finish.delay == 25
        assert sm1.delayed_finish._explicit_internal is False
        sm1.step()
        assert calls == ["step"]

        class NonBlueprintAttrSM(StateMachine):
            __blueprint__ = "user_tag"
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        sm_tag = NonBlueprintAttrSM()
        sm_tag.go()
        assert sm_tag.current_state_value == "b"

        class PropertyStateFieldSM(StateMachine):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

            def __init__(self):
                self.on_go = lambda: calls.append("pre_init_on_go")
                super().__init__()

            @property
            def state_field(self) -> str:
                return self._custom_sf

            @state_field.setter
            def state_field(self, val: str) -> None:
                self._custom_sf = val

        sm_prop = PropertyStateFieldSM()
        sm_prop.go()
        assert sm_prop.current_state_value == "b"
        assert calls == ["step", "pre_init_on_go"]

        init_calls: list[str] = []

        class CompoundWithOnInitSC(StateChart):
            class active(State.Compound, initial=True):
                s1 = State(initial=True)
                s2 = State(final=True)
                step = s1.to(s2)

            def on_init_active(self):
                init_calls.append("init_active")

        sm_init = CompoundWithOnInitSC()
        assert list(sm_init.configuration_values) == ["active", "s1"]
        assert init_calls == ["init_active"]

        sig = SignatureAdapter.from_callable(lambda x, y=1: x + y)
        first_hash = hash(sig)
        assert sig._cached_hash == first_hash
        assert hash(sig) == first_hash
