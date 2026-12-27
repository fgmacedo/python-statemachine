"""Tests for statemachine.io module (dictionary-based state machine definitions)."""

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.io import create_machine_class_from_definition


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
