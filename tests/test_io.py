"""Tests for statemachine.io module (dictionary-based state machine definitions)."""

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.io import create_machine_class_from_definition

from statemachine import Event


class TestHistoryFromDefinition:
    def test_history_without_transitions(self):
        """History state with no 'on' or 'transitions' keys."""
        sm_cls = create_machine_class_from_definition(
            "HistoryNoDefault",
            states={
                "outer": {
                    "initial": True,
                    "states": {
                        "a": {"initial": True, "on": {"step": [{"target": "b"}]}},
                        "b": {},
                    },
                    "history": {"h1": {"type": "shallow"}},
                    "on": {"leave": [{"target": "away"}]},
                },
                "away": {"on": {"resume": [{"target": "h1"}]}},
            },
        )
        sm = sm_cls()
        sm.send("step")
        sm.send("leave")
        sm.send("resume")
        assert set(sm.configuration_values) == {"outer", "b"}

    def test_history_with_default_transition(self):
        """History state with default transition enters its default target."""
        sm_cls = create_machine_class_from_definition(
            "HistoryWithDefault",
            states={
                "away": {"initial": True, "on": {"enter_h": [{"target": "h1"}]}},
                "outer": {
                    "states": {
                        "a": {"initial": True},
                        "b": {},
                    },
                    "history": {"h1": {"type": "deep", "transitions": [{"target": "b"}]}},
                    "on": {"leave": [{"target": "away"}]},
                },
            },
        )
        sm = sm_cls()
        sm.send("enter_h")
        assert set(sm.configuration_values) == {"outer", "b"}

    def test_unknown_target_raises_invalid_definition(self):
        with pytest.raises(InvalidDefinition, match="Unknown target state"):
            create_machine_class_from_definition(
                "BadTarget",
                states={"s1": {"initial": True, "on": {"go": [{"target": "missing"}]}}},
            )

    def test_targetless_transition_and_donedata_from_definition(self):
        log: list[str] = []
        sm_cls = create_machine_class_from_definition(
            "TargetlessAndDone",
            states={
                "outer": {
                    "initial": True,
                    "states": {
                        "a": {
                            "initial": True,
                            "on": {
                                "ping": [{"target": None, "on": lambda: log.append("ping")}],
                                "finish": [{"target": "done"}],
                            },
                        },
                        "done": {"final": True, "donedata": lambda: {"result": 42}},
                    },
                    "on": {
                        "done.state.outer": [
                            {"target": "end", "on": lambda result: log.append(f"got:{result}")}
                        ]
                    },
                },
                "end": {"final": True},
            },
        )
        sm = sm_cls()
        sm.send("ping")
        sm.send("finish")
        assert log == ["ping", "got:42"]

    def test_donedata_on_non_final_state_raises_invalid_definition(self):
        with pytest.raises(InvalidDefinition, match="donedata"):
            create_machine_class_from_definition(
                "BadDoneData",
                states={"a": {"initial": True, "donedata": lambda: 1}},
            )


class TestCreateMachineWithEventNameConcat:
    def test_transition_with_both_parent_and_own_event_name(self):
        """Transition inside 'on' dict that also has its own 'event' key concatenates names."""
        sm_cls = create_machine_class_from_definition(
            "TestMachine",
            states={
                "s1": {
                    "initial": True,
                    "on": {
                        "parent_evt": [
                            {"target": "s2", "event": "sub_evt"},
                        ],
                    },
                },
                "s2": {"final": True},
            },
        )
        sm = sm_cls()
        # The concatenated event name "parent_evt sub_evt" gets split into two events
        event_ids = sorted(e.id for e in sm.events)
        assert "parent_evt" in event_ids
        assert "sub_evt" in event_ids


class TestTransitionValidators:
    """A ``validators`` entry in a transition definition must be materialized
    onto the Transition (the explicit-rejection channel), not silently dropped.
    """

    def test_validators_from_definition_run_on_send(self):
        class Rejected(Exception):
            pass

        def reject(*args, **kwargs):
            raise Rejected("not allowed")

        sm_cls = create_machine_class_from_definition(
            "ValidatedMachine",
            states={
                "s1": {
                    "initial": True,
                    "on": {"go": [{"target": "s2", "validators": reject}]},
                },
                "s2": {"final": True},
            },
        )
        sm = sm_cls()

        # Without the validator being materialized, send() would succeed and
        # the machine would land in s2. With it, the validator aborts.
        with pytest.raises(Rejected):
            sm.send("go")
        assert "s1" in sm.configuration_values


class TestTargetWhitespace:
    @pytest.mark.parametrize(
        ("target", "expected"),
        [
            ("b", ["b"]),
            ("b\n", ["b"]),
            ("\tb", ["b"]),
            ("b1 c1", ["b1", "c1"]),
            ("b1\nc1", ["b1", "c1"]),
            ("b1\tc1", ["b1", "c1"]),
        ],
    )
    def test_targets_split_on_any_whitespace(self, target, expected):
        sm_cls = create_machine_class_from_definition(
            "WhitespaceTargets",
            states={
                "a": {"initial": True, "on": {"go": [{"target": target}]}},
                "b": {
                    "parallel": True,
                    "states": {
                        "r1": {"states": {"b1": {"initial": True}}},
                        "r2": {"states": {"c1": {"initial": True}}},
                    },
                },
            },
        )
        assert [state.id for state in sm_cls.a.transitions[0].targets] == expected


class TestDefinitionValidationAndEvents:
    """Dictionary definitions validate keys, ambiguous targets, Event objects, and IR hygiene."""

    def test_unknown_keys_rejected_on_state_history_and_transition(self):
        with pytest.raises(InvalidDefinition, match=r"Unknown key\(s\)"):
            create_machine_class_from_definition(
                "BadStateKey",
                {"a": {"initial": True, "finall": False}},
            )

        with pytest.raises(InvalidDefinition, match=r"Unknown key\(s\)"):
            create_machine_class_from_definition(
                "BadHistoryKey",
                {
                    "box": {
                        "initial": True,
                        "states": {"a": {"initial": True}},
                        "history": {"h": {"typ": "deep"}},
                    }
                },
            )

        with pytest.raises(InvalidDefinition, match=r"Unknown key\(s\)"):
            create_machine_class_from_definition(
                "BadTransKey",
                {
                    "a": {"initial": True, "on": {"go": [{"targt": "b"}]}},
                    "b": {"final": True},
                },
            )

    def test_ambiguous_single_and_multi_target_id_rejected(self):
        with pytest.raises(InvalidDefinition, match="Ambiguous target state 'leaf'"):
            create_machine_class_from_definition(
                "AmbiguousSingle",
                {
                    "left": {
                        "initial": True,
                        "states": {"leaf": {"initial": True}},
                    },
                    "right": {
                        "states": {"leaf": {"initial": True}},
                    },
                    "entry": {
                        "on": {"go": [{"target": "leaf"}]},
                    },
                },
            )

        with pytest.raises(InvalidDefinition, match="Ambiguous target state 'leaf'"):
            create_machine_class_from_definition(
                "AmbiguousMulti",
                {
                    "left": {
                        "initial": True,
                        "states": {"leaf": {"initial": True}},
                    },
                    "right": {
                        "states": {"leaf": {"initial": True}},
                    },
                    "other": {"final": True},
                    "entry": {
                        "on": {"go": [{"target": "other leaf"}]},
                    },
                },
            )

    async def test_event_object_and_list_of_events_in_transition_def(self, sm_runner):
        go_ev = Event(id="go", name="Go Now!", delay=0)
        run_ev = Event(id="run", name="Run Fast!")
        cls = create_machine_class_from_definition(
            "RichEvents",
            {
                "a": {
                    "initial": True,
                    "transitions": [
                        {"target": "b", "event": go_ev},
                        {"target": "c", "event": [run_ev, "sprint"]},
                    ],
                },
                "b": {"final": True},
                "c": {"final": True},
            },
        )
        events_by_id = {e.id: e for e in cls.events}
        assert events_by_id["go"].name == "Go Now!"
        assert events_by_id["run"].name == "Run Fast!"
        assert "sprint" in events_by_id

        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "sprint")
        assert set(sm.configuration_values) == {"c"}

    def test_pre_blueprint_does_not_leak_and_done_state_event_expands(self):
        cls = create_machine_class_from_definition(
            "CleanIO",
            states={
                "a": {"initial": True, "on": {"done_state_x": [{"target": "b"}]}},
                "b": {"final": True},
            },
        )
        assert not hasattr(cls, "_pre_blueprint")
        assert {e.id for e in cls.events} == {"done_state_x", "done.state.x"}

    def test_empty_onexit_block_in_definition_builder(self):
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

    def test_unnamed_event_object_in_definition_rejected(self):
        with pytest.raises(InvalidDefinition, match="has no id"):
            create_machine_class_from_definition(
                "UnnamedEventDef",
                {
                    "a": {"initial": True, "transitions": [{"target": "b", "event": Event()}]},
                    "b": {"final": True},
                },
            )
