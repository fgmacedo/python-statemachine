"""Tests for the high-level ``io.load`` / ``io.build_processor`` facade."""

import json

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import TransitionNotAllowed
from statemachine.io import build_processor
from statemachine.io import create_machine_class_from_definition
from statemachine.io import load
from statemachine.io.class_factory import blueprint_from_definition
from statemachine.io.class_factory import build_class_from_blueprint
from statemachine.statemachine import StateChart
from statemachine.statemachine import StateMachine
from statemachine.statemachine import UMLStateMachine

TOGGLE_NATIVE = {
    "name": "Toggle",
    "states": {
        "on": {"initial": True, "transitions": [{"event": "flip", "target": "off"}]},
        "off": {"transitions": [{"event": "flip", "target": "on"}]},
    },
}

SCXML_DOC = (
    '<?xml version="1.0"?>'
    '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1" name="Demo">'
    '<state id="s1"><transition event="go" target="s2"/></state>'
    '<final id="s2"/></scxml>'
)


class TestInlineContent:
    def test_json_inline(self):
        cls = load(json.dumps(TOGGLE_NATIVE), format="json")
        assert issubclass(cls, StateChart)
        sm = cls()
        assert "on" in sm.configuration_values
        sm.send("flip")
        assert "off" in sm.configuration_values

    def test_yaml_inline(self):
        text = (
            "states:\n"
            "  a:\n"
            "    initial: true\n"
            "    transitions:\n"
            "      - {event: go, target: b}\n"
            "  b: {}\n"
        )
        cls = load(text, format="yaml")
        sm = cls()
        sm.send("go")
        assert "b" in sm.configuration_values

    def test_scxml_inline(self):
        sm = load(SCXML_DOC, format="scxml")()
        sm.send("go")
        assert "s2" in sm.configuration_values

    def test_inline_without_format_raises(self):
        with pytest.raises(ValueError, match="Cannot detect format"):
            load(json.dumps(TOGGLE_NATIVE))

    def test_name_override(self):
        cls = load(json.dumps(TOGGLE_NATIVE), format="json", name="Custom")
        assert cls.__name__ == "Custom"

    def test_long_single_line_inline_is_not_probed_as_path(self):
        # A long single-line inline document reaches Path.is_file(); on some platforms that
        # raises OSError(ENAMETOOLONG) instead of returning False. load() must treat it as
        # inline content, never let the OSError escape.
        big = {
            "datamodel": [{"id": "blob", "expr": "'" + "x" * 5000 + "'"}],
            "states": {
                "s1": {"initial": True, "transitions": [{"event": "go", "target": "s2"}]},
                "s2": {},
            },
        }
        text = json.dumps(big)
        assert "\n" not in text
        sm = load(text, format="json")()
        sm.send("go")
        assert "s2" in sm.configuration_values

    def test_is_file_oserror_is_treated_as_not_a_file(self, monkeypatch):
        # Simulate the Linux ENAMETOOLONG behaviour on any platform: Path.is_file raising
        # OSError must be swallowed so inline content still loads.
        import errno
        from pathlib import Path

        def _raise(self):
            raise OSError(errno.ENAMETOOLONG, "File name too long")

        monkeypatch.setattr(Path, "is_file", _raise)
        sm = load(json.dumps(TOGGLE_NATIVE), format="json")()
        assert "on" in sm.configuration_values


class TestFileSources:
    def test_load_json_file(self, tmp_path):
        path = tmp_path / "toggle.json"
        path.write_text(json.dumps(TOGGLE_NATIVE))
        cls = load(path)  # Path, format detected by extension
        assert cls().send  # instantiable
        # also accept a string path
        cls2 = load(str(path))
        assert issubclass(cls2, StateChart)

    def test_load_yaml_file(self, tmp_path):
        path = tmp_path / "m.yaml"
        path.write_text("states:\n  a: {initial: true}\n")
        assert issubclass(load(path), StateChart)

    def test_load_scxml_file_changes_cwd(self, tmp_path):
        path = tmp_path / "demo.scxml"
        path.write_text(SCXML_DOC)
        sm = load(path)()
        sm.send("go")
        assert "s2" in sm.configuration_values


class TestSecurity:
    def test_safe_by_default_rejects_arbitrary_python(self):
        doc = {
            "states": {
                "s": {
                    "initial": True,
                    "transitions": [{"event": "go", "cond": "__import__('os')", "target": "s"}],
                }
            }
        }
        with pytest.raises(InvalidDefinition):
            load(json.dumps(doc), format="json")

    def test_trusted_enables_python_expressions(self):
        doc = {
            "states": {
                "s": {
                    "initial": True,
                    "transitions": [{"event": "go", "cond": "len(items) > 0", "target": "t"}],
                },
                "t": {"final": True},
            }
        }
        cls = load(json.dumps(doc), format="json", trusted=True)

        class Model:
            def __init__(self):
                self.items = [1]

        sm = cls(model=Model())
        sm.send("go")
        assert "t" in sm.configuration_values


class TestValidation:
    def test_validate_valid_document(self):
        cls = load(json.dumps(TOGGLE_NATIVE), format="json", validate=True)
        assert issubclass(cls, StateChart)

    def test_validate_rejects_invalid_document(self):
        bad = {"states": {"a": {"initial": True, "unexpected": 1}}}
        with pytest.raises(InvalidDefinition, match="failed schema validation"):
            load(json.dumps(bad), format="json", validate=True)

    def test_validate_not_supported_for_scxml(self):
        with pytest.raises(ValueError, match="not supported for the 'scxml' format"):
            load(SCXML_DOC, format="scxml", validate=True)


class TestProcessorAccess:
    def test_returned_class_keeps_processor(self):
        cls = load(json.dumps(TOGGLE_NATIVE), format="json")
        assert cls._io_processor is not None
        assert "Toggle" in cls._io_processor.scs

    def test_build_processor_low_level(self):
        proc = build_processor(SCXML_DOC, format="scxml")
        assert "Demo" in proc.scs
        sm = proc.start()
        sm.send("go")
        assert "s2" in sm.configuration_values


class TestOptionsAndBaseClass:
    EMPTY_REGION_YAML = """
    name: EmptyDoc
    options:
      allow_empty_regions: true
      complete_on_enclosing_target: true
      catch_errors_as_events: false
    states:
      waiting:
        initial: true
        transitions:
          - {event: start, target: s1}
      s1:
        states:
          s1_1: {}
        transitions:
          - {event: done.state.s1, target: done}
      done:
        final: true
    """

    async def test_document_options_enable_uml_semantics(self, sm_runner):
        cls = load(self.EMPTY_REGION_YAML, format="yaml", validate=True)
        assert cls.allow_empty_regions is True
        assert cls.complete_on_enclosing_target is True
        assert cls.catch_errors_as_events is False

        sm = await sm_runner.start(cls)
        await sm_runner.send(sm, "start")
        assert set(sm.configuration_values) == {"done"}

    def test_document_options_strict_and_atomic(self):
        doc = {
            "options": {
                "allow_event_without_transition": False,
                "atomic_configuration_update": True,
            },
            "states": {
                "a": {"initial": True, "transitions": [{"event": "go", "target": "b"}]},
                "b": {"final": True},
            },
        }
        cls = load(json.dumps(doc), format="json", validate=True)
        assert cls.allow_event_without_transition is False
        assert cls.atomic_configuration_update is True
        sm = cls()
        with pytest.raises(TransitionNotAllowed):
            sm.send("unknown")

    def test_precedence_base_class_lt_document_options_lt_loader_options(self):
        # Document sets allow_empty_regions=True; loader overrides to False.
        cls = load(
            self.EMPTY_REGION_YAML,
            format="yaml",
            validate=True,
            base_class=UMLStateMachine,
            options={"allow_empty_regions": False},
        )
        assert issubclass(cls, UMLStateMachine)
        assert cls.allow_empty_regions is False
        assert cls.complete_on_enclosing_target is True
        assert cls.catch_errors_as_events is False

        sm = cls()
        sm.send("start")
        # With allow_empty_regions=False, s1 entered its first child s1_1 instead of completing.
        assert set(sm.configuration_values) == {"s1", "s1_1"}

    def test_base_class_preset_in_load_build_processor_and_dict_factory(self):
        cls = load(json.dumps(TOGGLE_NATIVE), format="json", base_class=StateMachine)
        assert issubclass(cls, StateMachine)
        assert cls.allow_event_without_transition is False

        proc = build_processor(
            json.dumps(TOGGLE_NATIVE),
            format="json",
            base_class=UMLStateMachine,
            options={"catch_errors_as_events": True},
        )
        loaded_cls = proc.scs["Toggle"]
        assert issubclass(loaded_cls, UMLStateMachine)
        assert loaded_cls.allow_empty_regions is True
        assert loaded_cls.catch_errors_as_events is True

        dict_cls = create_machine_class_from_definition(
            "DictUML",
            states={
                "wait": {"initial": True, "on": {"go": [{"target": "s1"}]}},
                "s1": {
                    "states": {"child": {}},
                    "on": {"done.state.s1": [{"target": "done"}]},
                },
                "done": {"final": True},
            },
            base_class=UMLStateMachine,
            validate_disconnected_states=False,
        )
        assert issubclass(dict_cls, UMLStateMachine)
        sm = dict_cls()
        sm.send("go")
        assert set(sm.configuration_values) == {"done"}

    def test_document_options_accept_schema_flag_strings(self):
        doc = {
            "options": {
                "allow_empty_regions": "yes",
                "catch_errors_as_events": "off",
            },
            "states": {"a": {"initial": True}},
        }
        cls = load(json.dumps(doc), format="json", validate=True)
        assert cls.allow_empty_regions is True
        assert cls.catch_errors_as_events is False

    def test_invalid_options_and_base_class_rejected(self):
        with pytest.raises(InvalidDefinition, match="Options must be a mapping"):
            load(json.dumps({**TOGGLE_NATIVE, "options": []}), format="json")

        with pytest.raises(InvalidDefinition, match="Options must be a mapping"):
            load(json.dumps(TOGGLE_NATIVE), format="json", options=[])  # type: ignore[arg-type]

        with pytest.raises(InvalidDefinition, match="Unknown options key"):
            load(json.dumps(TOGGLE_NATIVE), format="json", options={"bogus": True})

        with pytest.raises(TypeError, match="base_class must be a StateChart subclass"):
            load(json.dumps(TOGGLE_NATIVE), format="json", base_class=object)  # type: ignore[arg-type]

        bp = blueprint_from_definition("M", states={"a": {"initial": True}})
        with pytest.raises(TypeError, match="base_class must be a StateChart subclass"):
            build_class_from_blueprint(bp, base_class=object)  # type: ignore[arg-type]
