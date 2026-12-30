from enum import Enum

import pytest
from statemachine._body_scope import _active_scopes
from statemachine._body_scope import current_body_scope
from statemachine._body_scope import pop_body_scope
from statemachine._body_scope import push_body_scope
from statemachine.blueprint import _state_to_blueprint
from statemachine.blueprint import iter_blueprint_declarations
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
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import NameClashWarning
from statemachine.factory import root_state
from statemachine.graph import visit_connected_states
from statemachine.states import States
from statemachine.transition import Transition

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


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

    def test_iter_blueprint_declarations_covers_all_kinds(self):
        class Kind(Enum):
            idle = 1
            done = 2

        with pytest.warns(NameClashWarning):

            class SM(StateChart):
                states = States.from_enum(Kind, initial=Kind.idle, final=Kind.done)
                h = HistoryState()

                class sub(State.Compound):
                    inner = State(initial=True)
                    step = inner.to.itself()

                inner_ref = sub.inner
                aliased = Event(states.idle.to(sub), id="enter_sub")
                finish = sub.to(states.done)
                default_h = h.to(states.idle)
                send = sub.to.itself()

        decls = list(iter_blueprint_declarations(SM.__own_blueprint__))
        kinds = {d[0] for d in decls}
        assert {"State", "History state", "State alias", "Event"} <= kinds


class TestAmbiguousCallbackNamesFastPath:
    def test_prefix_fast_path_and_history_traversal(self):
        class SafeSM(StateChart):
            a = State(initial=True)
            b = State(final=True)
            go = a.to(b)

        assert SafeSM._ambiguous_callback_names == frozenset()
        assert ambiguous_callback_names(root_state(SafeSM)) == frozenset()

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

        found = scoped_ambiguous_callback_names(root_state(ScopedClash), ScopedClash._scoped_specs)
        assert found == {"on_enter_inner"}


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
