"""Security of secure-by-default loading (GHSA-v4jc-pm6r-3vj8), unified across formats.

The restricted evaluator is shared by every format, so the same vectors run through the
:func:`~statemachine.io.load` facade for SCXML, JSON and YAML. The default (``trusted=False``)
evaluates expressions with an AST allowlist and rejects ``script``/``<script>``;
``trusted=True`` restores ``eval``/``exec``. Concerns that need a bound Python model (the
guard name-resolution boundary) live in their own class at the end.
"""

import asyncio
import gc
import json
import threading
import time
from abc import ABC
from collections.abc import MutableMapping
from enum import Enum
from xml.sax.saxutils import escape as xml_escape

import pytest
import yaml
from statemachine.exceptions import InvalidDefinition
from statemachine.io import load

FORMATS = ["yaml", "json", "scxml"]

# Expressions that try to escape the sandbox; all must be rejected at load (parse) time.
ESCAPE_VECTORS = [
    "__import__('os').system('id')",
    "().__class__.__bases__",
    "[].__class__",
    "(lambda: 1)()",
    "[y for y in [1, 2]]",
    "x.bit_length()",
]


def _attr(expr: str) -> str:
    return xml_escape(expr, {'"': "&quot;"})


def _cond_doc(expr: str, fmt: str) -> str:
    """A machine whose first (eventless) transition is guarded by ``expr``."""
    if fmt == "scxml":
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
            f'<state id="s1"><transition cond="{_attr(expr)}" target="s2"/>'
            '<transition target="s3"/></state><final id="s2"/><final id="s3"/></scxml>'
        )
    doc = {
        "states": {
            "s1": {
                "initial": True,
                "transitions": [{"target": "s2", "cond": expr}, {"target": "s3"}],
            },
            "s2": {"final": True},
            "s3": {"final": True},
        }
    }
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


def _data_doc(expr: str, fmt: str) -> str:
    """A machine that assigns ``x = expr`` in its datamodel."""
    if fmt == "scxml":
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
            f'<datamodel><data id="x" expr="{_attr(expr)}"/></datamodel>'
            '<state id="s1"><transition target="s2"/></state><final id="s2"/></scxml>'
        )
    doc = {
        "datamodel": [{"id": "x", "expr": expr}],
        "states": {
            "s1": {"initial": True, "transitions": [{"target": "s2"}]},
            "s2": {"final": True},
        },
    }
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


def _script_doc(body: str, fmt: str) -> str:
    """A machine that runs ``body`` as a ``script`` on entry."""
    if fmt == "scxml":
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
            f'<state id="s1"><onentry><script>{body}</script></onentry>'
            '<transition target="s2"/></state><final id="s2"/></scxml>'
        )
    doc = {
        "states": {
            "s1": {
                "initial": True,
                "enter": [{"script": body}],
                "transitions": [{"target": "s2"}],
            },
            "s2": {"final": True},
        }
    }
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


def _data_src_doc(src: str, fmt: str) -> str:
    """A machine whose datamodel ``x`` is loaded from an external ``src``."""
    if fmt == "scxml":
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
            f'<datamodel><data id="x" src="{_attr(src)}"/></datamodel>'
            '<state id="s1"><transition target="s2"/></state><final id="s2"/></scxml>'
        )
    doc = {
        "datamodel": [{"id": "x", "src": src}],
        "states": {
            "s1": {"initial": True, "transitions": [{"target": "s2"}]},
            "s2": {"final": True},
        },
    }
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


def _invoke_src_doc(src: str, fmt: str) -> str:
    """A machine that invokes a child statechart from an external ``src``."""
    if fmt == "scxml":
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
            f'<state id="s1"><invoke type="scxml" src="{_attr(src)}"/></state></scxml>'
        )
    doc = {"states": {"s1": {"initial": True, "invoke": [{"type": "scxml", "src": src}]}}}
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


def _run(doc: str, fmt: str, *, trusted: bool = False):
    return load(doc, format=fmt, trusted=trusted)()


def _config(sm):
    return {s.id for s in sm.configuration}


@pytest.mark.parametrize("fmt", FORMATS)
class TestSecureModeAllows:
    """Legitimate expressivity needs no ``trusted=True``."""

    def test_comparison_guard(self, fmt):
        assert "s2" in _config(_run(_cond_doc("1 < 2", fmt), fmt))
        assert "s3" in _config(_run(_cond_doc("1 > 2", fmt), fmt))

    def test_in_predicate(self, fmt):
        assert "s2" in _config(_run(_cond_doc("In('s1')", fmt), fmt))

    def test_arithmetic_datamodel(self, fmt):
        assert _run(_data_doc("2 + 3", fmt), fmt).model.x == 5


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("expr", ESCAPE_VECTORS)
class TestEscapeRejected:
    """Sandbox-escape expressions are rejected at load time, before anything runs."""

    def test_rejected_in_guard(self, expr, fmt):
        with pytest.raises(InvalidDefinition):
            load(_cond_doc(expr, fmt), format=fmt)

    def test_rejected_in_datamodel(self, expr, fmt):
        with pytest.raises(InvalidDefinition):
            load(_data_doc(expr, fmt), format=fmt)


@pytest.mark.parametrize("fmt", FORMATS)
class TestScript:
    def test_rejected_in_secure_mode(self, fmt):
        with pytest.raises(InvalidDefinition, match="script"):
            load(_script_doc("x = 1", fmt), format=fmt)

    def test_runs_in_trusted_mode(self, fmt):
        sm = _run(_script_doc('greeting = "hi"', fmt), fmt, trusted=True)
        assert sm.model.greeting == "hi"


@pytest.mark.parametrize("fmt", FORMATS)
class TestTrustedRestoresArbitrary:
    def test_arbitrary_expression(self, fmt):
        sm = _run(_data_doc("[].__class__.__name__", fmt), fmt, trusted=True)
        assert sm.model.x == "list"


@pytest.mark.parametrize("fmt", FORMATS)
class TestRuntimeErrorsContained:
    """A runtime evaluation error becomes ``error.execution``, never a crash."""

    def test_undefined_name_is_caught(self, fmt):
        if fmt == "scxml":
            doc = (
                '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
                '<datamodel><data id="x" expr="0"/></datamodel>'
                '<state id="s1"><onentry><assign location="x" expr="missing + 1"/></onentry>'
                '<transition event="error.execution" target="s2"/></state><final id="s2"/></scxml>'
            )
        else:
            d = {
                "datamodel": [{"id": "x", "expr": "0"}],
                "states": {
                    "s1": {
                        "initial": True,
                        "enter": [{"assign": {"location": "x", "expr": "missing + 1"}}],
                        "transitions": [{"event": "error.execution", "target": "s2"}],
                    },
                    "s2": {"final": True},
                },
            }
            doc = json.dumps(d) if fmt == "json" else yaml.safe_dump(d)
        assert "s2" in _config(_run(doc, fmt))


class TestGuardNameResolutionBoundary:
    """A guard binds names against the model. A method is called (parity with the Python
    dialect), but the secure boundary still holds: private/dunder names and builtins never
    resolve, so a document cannot read the model's internals or walk the object graph."""

    @staticmethod
    def _guard(cond, model):
        doc = (
            "states:\n"
            "  a:\n"
            "    initial: true\n"
            "    transitions:\n"
            f'      - {{event: go, target: hit, cond: "{cond}"}}\n'
            "      - {event: go, target: miss}\n"
            "  hit: {final: true}\n"
            "  miss: {final: true}\n"
        )
        sm = load(doc, format="yaml")(model=model)
        sm.send("go")
        return next(iter(_config(sm)))

    class Model:
        def __init__(self):
            self._secret = "TOPSECRET"
            self.flag = True

        def allow(self):
            return True

    def test_model_method_is_called(self):
        assert self._guard("allow", self.Model()) == "hit"

    def test_public_attribute_is_read(self):
        assert self._guard("flag", self.Model()) == "hit"

    @pytest.mark.parametrize("name", ["_secret", "__class__", "__init__", "open", "eval"])
    def test_private_dunder_and_builtins_do_not_resolve(self, name):
        # None reach the model internals or builtins: the guard evaluates falsy (NameError
        # contained) and the transition is not taken.
        assert self._guard(name, self.Model()) == "miss"


class TestSCXMLSpecific:
    """Concerns tied to SCXML's XML syntax, with no native equivalent."""

    def test_top_level_script_rejected_in_secure_mode(self):
        doc = (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
            "<script>y = 2</script>"
            '<state id="s1"><transition target="s2"/></state><final id="s2"/></scxml>'
        )
        with pytest.raises(InvalidDefinition, match="script"):
            load(doc, format="scxml")


@pytest.mark.parametrize("fmt", FORMATS)
class TestExternalDataSrc:
    """``<data src="file:…">`` reads a local file, so it is gated like ``<script>``
    (GHSA-fj3w-533r-fvf6). The default mode rejects it at load, before opening anything."""

    def test_rejected_in_secure_mode(self, fmt, tmp_path):
        secret = tmp_path / "secret.txt"
        secret.write_text("123")
        with pytest.raises(InvalidDefinition, match="disabled by default"):
            load(_data_src_doc(f"file://{secret}", fmt), format=fmt)

    def test_missing_file_not_opened_in_secure_mode(self, fmt):
        # The rejection happens before any open(), so a non-existent path still raises
        # InvalidDefinition (not FileNotFoundError).
        with pytest.raises(InvalidDefinition, match="disabled by default"):
            load(_data_src_doc("file:///no/such/file-xyz", fmt), format=fmt)

    def test_read_in_trusted_mode(self, fmt, tmp_path):
        secret = tmp_path / "secret.txt"
        secret.write_text("123")
        sm = _run(_data_src_doc(f"file://{secret}", fmt), fmt, trusted=True)
        assert sm.model.x == 123

    def test_non_file_scheme_is_ignored(self, fmt):
        # Only the file scheme is resolved; other schemes are left untouched (as before),
        # so loading does not fail in secure mode.
        sm = _run(_data_src_doc("http://example.test/x", fmt), fmt)
        assert sm.model.x is None


@pytest.mark.parametrize("fmt", FORMATS)
class TestExternalInvokeSrc:
    """``<invoke src="…">`` reads (and runs) a child document from disk; a static ``src``
    is rejected at load, mirroring ``<data src>`` (GHSA-fj3w-533r-fvf6)."""

    def test_rejected_in_secure_mode(self, fmt):
        with pytest.raises(InvalidDefinition, match="disabled by default"):
            load(_invoke_src_doc("file:///some/child", fmt), format=fmt)

    def test_relative_src_rejected_in_secure_mode(self, fmt):
        # The strict policy blocks any external src, including a confined relative path.
        with pytest.raises(InvalidDefinition, match="disabled by default"):
            load(_invoke_src_doc("child.scxml", fmt), format=fmt)

    def test_allowed_in_trusted_mode(self, fmt):
        # The invoker is built at load time, so loading under trusted=True is enough to
        # exercise the gate (a no-op); no need to instantiate and run the invoke.
        load(_invoke_src_doc("file:///some/child", fmt), format=fmt, trusted=True)


class TestXMLEntityExpansion:
    """A DOCTYPE/DTD enables internal-entity expansion bombs (billion laughs); the SCXML
    parser refuses it at parse time, independent of the trust level."""

    BOMB = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE scxml [<!ENTITY a "AAAAAAAAAA"><!ENTITY b "&a;&a;&a;&a;&a;">]>'
        '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
        '<datamodel><data id="x" expr="\'&b;\'"/></datamodel>'
        '<state id="s1"><transition target="s2"/></state><final id="s2"/></scxml>'
    )

    @pytest.mark.parametrize("trusted", [False, True])
    def test_doctype_rejected(self, trusted):
        with pytest.raises(InvalidDefinition, match="DOCTYPE"):
            load(self.BOMB, format="scxml", trusted=trusted)


class TestAssignLocationTraversal:
    """``<assign location>`` must not walk into private/dunder objects, even on an
    intermediate hop (only the final attribute was guarded before). The traversal guard
    raises, which the engine routes to ``error.execution``."""

    class Model:
        def __init__(self):
            import types as _types

            self.public = type("Box", (), {"value": 0})()
            self._private = type("Box", (), {"value": 0})()
            self.a_class = type("Box", (), {"value": 0})
            self.a_module = _types.ModuleType("fake_module")

    @staticmethod
    def _assign(location: str, model):
        doc = (
            "states:\n"
            "  start:\n"
            "    initial: true\n"
            "    transitions: [{event: go, target: s1}]\n"
            "  s1:\n"
            f'    enter: [{{assign: {{location: "{location}", expr: "1"}}}}]\n'
            "    transitions: [{event: error.execution, target: failed}]\n"
            "  failed: {final: true}\n"
        )
        sm = load(doc, format="yaml")(model=model)
        sm.send("go")
        return _config(sm)

    def test_public_intermediate_allowed(self):
        model = self.Model()
        assert "s1" in self._assign("public.value", model)
        assert model.public.value == 1

    def test_private_intermediate_rejected(self):
        model = self.Model()
        assert "failed" in self._assign("_private.value", model)
        assert model._private.value == 0  # never written

    def test_dunder_intermediate_rejected(self):
        model = self.Model()
        assert "failed" in self._assign("public.__class__.value", model)
        assert type(model.public).value == 0  # class object not corrupted (would be 1 if written)

    def test_class_valued_attribute_rejected(self):
        # Even reached via a public name, a class is never a valid write target (Defense B).
        model = self.Model()
        assert "failed" in self._assign("a_class.value", model)
        assert model.a_class.value == 0  # shared class not corrupted

    def test_module_valued_attribute_rejected(self):
        # A module is likewise rejected as a hop/write target (Defense B).
        model = self.Model()
        assert "failed" in self._assign("a_module.value", model)
        assert not hasattr(model.a_module, "value")  # module not mutated


def _exec_doc(enter_scxml: str, enter_native: list, fmt: str) -> str:
    """A machine that runs executable content on entering ``s1`` (reached via ``go``).

    A datamodel ``x`` is predeclared so ``<assign location="x">`` is a valid target, and
    ``error.execution`` is routed to a ``failed`` final state so a rejected action is
    observable.
    """
    if fmt == "scxml":
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="start">'
            '<datamodel><data id="x" expr="0"/></datamodel>'
            '<state id="start"><transition event="go" target="s1"/></state>'
            f'<state id="s1"><onentry>{enter_scxml}</onentry>'
            '<transition event="error.execution" target="failed"/></state>'
            '<final id="failed"/></scxml>'
        )
    doc = {
        "datamodel": [{"id": "x", "expr": "0"}],
        "states": {
            "start": {"initial": True, "transitions": [{"event": "go", "target": "s1"}]},
            "s1": {
                "enter": enter_native,
                "transitions": [{"event": "error.execution", "target": "failed"}],
            },
            "failed": {"final": True},
        },
    }
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


def _run_exec(enter_scxml: str, enter_native: list, fmt: str):
    sm = load(_exec_doc(enter_scxml, enter_native, fmt), format=fmt)()
    sm.send("go")
    return sm


# Names a document must never be allowed to write to: dunder (class rebind / sandbox escape),
# private (``_``-prefixed), or engine-protected (GHSA-v3qq-3xvg-m77g, GHSA-4857-ggqc-p3jc).
BAD_WRITE_NAMES = ["__class__", "_secret", "state"]


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("name", BAD_WRITE_NAMES)
class TestWriteTargetGuard:
    """Every document-controlled write target rejects a private, dunder or engine-protected
    name and routes to ``error.execution``. The guard lives in the shared ``actions.py``, so
    it holds identically for SCXML, JSON and YAML."""

    def test_assign_location(self, fmt, name):
        sm = _run_exec(
            f'<assign location="{_attr(name)}" expr="1"/>',
            [{"assign": {"location": name, "expr": "1"}}],
            fmt,
        )
        assert "failed" in _config(sm)

    def test_foreach_item(self, fmt, name):
        sm = _run_exec(
            f'<foreach item="{_attr(name)}" array="[1]"><log expr="1"/></foreach>',
            [{"foreach": {"item": name, "array": "[1]", "do": [{"log": "1"}]}}],
            fmt,
        )
        assert "failed" in _config(sm)

    def test_foreach_index(self, fmt, name):
        sm = _run_exec(
            f'<foreach item="ok" index="{_attr(name)}" array="[1]"><log expr="1"/></foreach>',
            [{"foreach": {"item": "ok", "index": name, "array": "[1]", "do": [{"log": "1"}]}}],
            fmt,
        )
        assert "failed" in _config(sm)

    def test_send_idlocation(self, fmt, name):
        sm = _run_exec(
            f'<send event="e" idlocation="{_attr(name)}"/>',
            [{"send": {"event": "e", "idlocation": name}}],
            fmt,
        )
        assert "failed" in _config(sm)


@pytest.mark.parametrize("fmt", FORMATS)
class TestAssignClassPollution:
    """The reported process-wide vector: ``<assign location="__class__.pwned">`` would
    ``setattr`` on the *shared* model class, corrupting every machine in the process. The
    traversal guard rejects it (GHSA-v3qq-3xvg-m77g)."""

    def test_shared_model_class_not_corrupted(self, fmt):
        from statemachine.model import Model

        assert not hasattr(Model, "pwned")
        sm = _run_exec(
            '<assign location="__class__.pwned" expr="1"/>',
            [{"assign": {"location": "__class__.pwned", "expr": "1"}}],
            fmt,
        )
        assert "failed" in _config(sm)
        assert not hasattr(Model, "pwned")  # shared class intact, process-wide


#: The live engine-capability objects the restricted evaluator must never hand to an
#: untrusted expression (they are exactly ``statemachine.event._event_data_kwargs``).
ENGINE_OBJECTS = [
    "machine",
    "model",
    "event",
    "event_data",
    "transition",
    "state",
    "source",
    "target",
]


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("name", ENGINE_OBJECTS)
class TestEngineObjectsWithheld:
    """The restricted evaluator withholds the live engine objects (``machine``, ``model``,
    ``event``, ...) from name resolution: a bare value expression naming one raises NameError,
    which the engine contains as ``error.execution`` (GHSA-v3qq-3xvg-m77g). Trusted mode is
    unaffected, so a trusted document can still reference them."""

    def test_rejected_in_secure_mode(self, fmt, name):
        sm = _run_exec(
            f'<assign location="x" expr="{_attr(name)}"/>',
            [{"assign": {"location": "x", "expr": name}}],
            fmt,
        )
        assert "failed" in _config(sm)

    def test_resolvable_in_trusted_mode(self, fmt, name):
        # Under trusted=True the object resolves (legacy eval namespace); no error.execution.
        doc = _exec_doc(
            f'<assign location="x" expr="{_attr(name)}"/>',
            [{"assign": {"location": "x", "expr": name}}],
            fmt,
        )
        sm = load(doc, format=fmt, trusted=True)()
        sm.send("go")
        assert "failed" not in _config(sm)


@pytest.mark.parametrize("fmt", ["yaml", "scxml"])
class TestLeakedEngineClassPollution:
    """The reported bypass: store the live engine (``machine``) in a public model slot, then
    traverse it to a shared exception class and ``setattr`` a public name onto it, mutating
    that class process-wide. Both defenses close it: the engine object is withheld from the
    expression (Defense A), and even a leaked class/module is rejected as an assign hop or
    write target (Defense B). Asserted to route to ``error.execution`` and to leave the shared
    class untouched (GHSA-v3qq-3xvg-m77g)."""

    def test_shared_exception_class_not_corrupted(self, fmt):
        from statemachine.exceptions import TransitionNotAllowed

        had_own = "add_note" in TransitionNotAllowed.__dict__
        scxml = (
            '<assign location="x" expr="machine"/>'
            '<assign location="x.TransitionNotAllowed.add_note" expr="1"/>'
        )
        native = [
            {"assign": {"location": "x", "expr": "machine"}},
            {"assign": {"location": "x.TransitionNotAllowed.add_note", "expr": "1"}},
        ]
        try:
            sm = _run_exec(scxml, native, fmt)
            assert "failed" in _config(sm)
            # The shared class is intact: the exploit did not inject ``add_note = 1`` onto it.
            # ``BaseException.add_note`` only exists on Python 3.11+, so assert on the injection
            # site (the class ``__dict__``) rather than the inherited method, to stay
            # version-agnostic.
            assert "add_note" not in TransitionNotAllowed.__dict__
            assert getattr(TransitionNotAllowed, "add_note", None) != 1
            # A normal exception still constructs.
            TransitionNotAllowed(None, set())
        finally:
            # Defensive: if a regression ever mutated the shared class, restore it so the
            # rest of the suite is not corrupted.
            if not had_own and "add_note" in TransitionNotAllowed.__dict__:
                del TransitionNotAllowed.add_note


def _data_id_doc(data_id: str, fmt: str) -> str:
    """A machine whose datamodel declares a single ``<data>`` with the given id."""
    if fmt == "scxml":
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
            f'<datamodel><data id="{_attr(data_id)}" expr="1"/></datamodel>'
            '<state id="s1"/></scxml>'
        )
    doc = {"datamodel": [{"id": data_id, "expr": "1"}], "states": {"s1": {"initial": True}}}
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


@pytest.mark.parametrize("fmt", FORMATS)
class TestDataIdGuard:
    """A ``<data id>`` names a model attribute. A private/dunder/protected id is rejected
    during datamodel initialization (contained), so it never lands on the model."""

    def test_private_id_not_written(self, fmt):
        sm = load(_data_id_doc("_secret", fmt), format=fmt)()
        assert not hasattr(sm.model, "_secret")

    def test_dunder_id_does_not_rebind_class(self, fmt):
        from statemachine.model import Model

        sm = load(_data_id_doc("__class__", fmt), format=fmt)()
        assert type(sm.model) is Model


def _dos_expr_scxml(expr: str) -> str:
    return f'<assign location="x" expr="{_attr(expr)}"/>'


@pytest.mark.parametrize("fmt", FORMATS)
class TestArithmeticDoS:
    """``**``, ``*``, ``+`` and ``%`` are magnitude-capped in the restricted evaluator: the
    denial-of-service forms are rejected, but ordinary scalar arithmetic keeps working
    (GHSA-r8gj-366q-cgvj)."""

    @pytest.mark.parametrize(
        "expr",
        [
            "9**9**9",
            "2**100000",
            "[0]*20000000",
            "'a'*20000000",
            "3**2048 * 3**2048",
            "[0]*999999 + [0]*999999",
            "'%20000000d' % 0",
        ],
    )
    def test_dos_expr_rejected(self, fmt, expr):
        # The cap raises while evaluating the expression, surfacing as error.execution.
        sm = _run_exec(
            _dos_expr_scxml(expr),
            [{"assign": {"location": "x", "expr": expr}}],
            fmt,
        )
        assert "failed" in _config(sm)

    def test_scalar_arithmetic_preserved(self, fmt):
        sm = _run_exec(
            _dos_expr_scxml("x * 2 + 3 ** 2 + 10 % 3"),
            [{"assign": {"location": "x", "expr": "x * 2 + 3 ** 2 + 10 % 3"}}],
            fmt,
        )
        assert "failed" not in _config(sm)
        assert sm.model.x == 10  # 0 * 2 + 3 ** 2 + 10 % 3


@pytest.mark.parametrize("fmt", FORMATS)
class TestSystemVariableFacadeLeak:
    """Second-round finding (GHSA-v3qq-3xvg-m77g): the ``_``-prefixed SCXML system-variable
    facades (``_event`` / ``_ioprocessors``) must not re-expose the machine, interpreter or a
    shared State through public attribute chains. Each reviewer PoC mutates a process-shared
    object across sibling instances of the same loaded class; the source is now sanitized so
    the attack routes to ``error.execution`` and leaves the shared object untouched. A
    ``finally`` restores the shared object so a regression cannot corrupt the rest of the suite.
    """

    def test_route1_interpreter_via_ioprocessors(self, fmt):
        # Route 1: reach the shared Interpreter via _ioprocessors.interpreter, then setattr its
        # sessions dict; on 5218687 this silently broke every sibling instance.
        cls = load(
            _exec_doc(
                '<assign location="x" expr="_ioprocessors.interpreter"/>'
                '<assign location="x.sessions" expr="0"/>',
                [
                    {"assign": {"location": "x", "expr": "_ioprocessors.interpreter"}},
                    {"assign": {"location": "x.sessions", "expr": "0"}},
                ],
                fmt,
            ),
            format=fmt,
        )
        interpreter = cls._io_processor
        original_sessions = interpreter.sessions
        try:
            sm = cls()
            sm.send("go")
            assert "failed" in _config(sm)
            # x never became the interpreter, so its sessions mapping is the same object, intact.
            assert interpreter.sessions is original_sessions
            assert isinstance(interpreter.sessions, MutableMapping)
            # x holds the untouched datamodel default, not a live Interpreter.
            assert sm.model.x == 0
        finally:
            interpreter.sessions = original_sessions

    def test_route2_machine_and_state_via_event(self, fmt):
        # Route 2: reach the machine (and from it a shared State) via _event.trigger_data.machine.
        cls = load(
            _exec_doc(
                '<assign location="x" expr="_event.trigger_data.machine"/>',
                [{"assign": {"location": "x", "expr": "_event.trigger_data.machine"}}],
                fmt,
            ),
            format=fmt,
        )
        shared_state = cls.states_map["s1"]  # class-level State, shared across instances
        original_name = shared_state.name
        try:
            sm = cls()
            sm.send("go")
            assert "failed" in _config(sm)
            assert shared_state.name == original_name  # shared State not renamed
            assert sm.model.x == 0  # x never became the machine
        finally:
            shared_state.name = original_name


#: Bare value expressions that reached an engine object through a facade on 5218687. All must
#: be contained as ``error.execution`` (the attribute no longer resolves in restricted mode).
FACADE_LEAK_EXPRS = [
    "_ioprocessors.interpreter",
    "_ioprocessors.machine",
    "_event.trigger_data",
    "_event.event_data",
    "_event.machine",
]


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("expr", FACADE_LEAK_EXPRS)
class TestFacadeBareExprRejected:
    """A bare expression that walks a facade to an engine object no longer resolves in
    restricted mode: the attribute is gone (renamed private) and no ``__getattr__`` forwards
    it, so evaluation raises AttributeError, contained as ``error.execution``."""

    def test_rejected_in_secure_mode(self, fmt, expr):
        sm = _run_exec(
            f'<assign location="x" expr="{_attr(expr)}"/>',
            [{"assign": {"location": "x", "expr": expr}}],
            fmt,
        )
        assert "failed" in _config(sm)


def _visible_surface_doc(fmt: str) -> str:
    """A machine that copies SCXML-visible ``_event`` fields into the datamodel on ``go``."""
    if fmt == "scxml":
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="start">'
            '<datamodel><data id="n" expr="0"/><data id="t" expr="0"/>'
            '<data id="p" expr="0"/></datamodel>'
            '<state id="start"><transition event="go" target="s1"/></state>'
            '<state id="s1"><onentry>'
            '<assign location="n" expr="_event.name"/>'
            '<assign location="t" expr="_event.type"/>'
            '<assign location="p" expr="_event.data.aParam"/>'
            "</onentry></state></scxml>"
        )
    doc = {
        "datamodel": [
            {"id": "n", "expr": "0"},
            {"id": "t", "expr": "0"},
            {"id": "p", "expr": "0"},
        ],
        "states": {
            "start": {"initial": True, "transitions": [{"event": "go", "target": "s1"}]},
            "s1": {
                "enter": [
                    {"assign": {"location": "n", "expr": "_event.name"}},
                    {"assign": {"location": "t", "expr": "_event.type"}},
                    {"assign": {"location": "p", "expr": "_event.data.aParam"}},
                ]
            },
        },
    }
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


@pytest.mark.parametrize("fmt", FORMATS)
class TestFacadeVisibleSurfacePreserved:
    """Sanitizing the facades keeps the SCXML-visible surface working in restricted mode:
    ``_event.name`` / ``_event.type`` / ``_event.data`` / ``_event.data.<field>`` still resolve.
    """

    def test_event_fields_resolve(self, fmt):
        sm = load(_visible_surface_doc(fmt), format=fmt)()
        sm.send("go", aParam=7)
        assert "s1" in _config(sm)
        assert sm.model.n == "go"
        assert sm.model.t == "external"
        assert sm.model.p == 7


class TestEngineInstanceWriteTargetRejected:
    """Sink hardening (Defense B): even if a public alias ever leaked a live engine object as a
    value, ``<assign>`` rejects it as a traversed hop or write target, so it cannot be pivoted
    onto shared state. Built directly by placing engine instances in public model slots."""

    class Model:
        def __init__(self):
            from statemachine.event import Event
            from statemachine.state import State
            from statemachine.transition import Transition

            self.a_state = State("run")
            self.an_event = Event("go")
            self.a_transition = Transition(State("a"), State("b"), event="go")

    @staticmethod
    def _assign(location: str, model):
        doc = (
            "states:\n"
            "  start:\n"
            "    initial: true\n"
            "    transitions: [{event: go, target: s1}]\n"
            "  s1:\n"
            f'    enter: [{{assign: {{location: "{location}", expr: "1"}}}}]\n'
            "    transitions: [{event: error.execution, target: failed}]\n"
            "  failed: {final: true}\n"
        )
        sm = load(doc, format="yaml")(model=model)
        sm.send("go")
        return _config(sm)

    def test_state_instance_rejected(self):
        model = self.Model()
        assert "failed" in self._assign("a_state.name", model)
        assert model.a_state.name == "run"  # shared State not renamed

    def test_event_instance_rejected(self):
        model = self.Model()
        assert "failed" in self._assign("an_event.pwned", model)
        assert not hasattr(model.an_event, "pwned")  # engine Event not mutated

    def test_transition_instance_rejected(self):
        model = self.Model()
        assert "failed" in self._assign("a_transition.pwned", model)
        assert not hasattr(model.a_transition, "pwned")  # engine Transition not mutated

    def test_machine_instance_rejected(self):
        # The machine (StateChart) reached as a value is rejected as a write target too.
        doc = (
            "states:\n"
            "  start:\n"
            "    initial: true\n"
            "    transitions: [{event: go, target: s1}]\n"
            "  s1:\n"
            '    enter: [{assign: {location: "leaked.name", expr: "1"}}]\n'
            "    transitions: [{event: error.execution, target: failed}]\n"
            "  failed: {final: true}\n"
        )
        model = type("Model", (), {})()
        sm = load(doc, format="yaml")(model=model)
        model.leaked = sm  # a public alias to the live machine
        original_name = sm.name
        sm.send("go")
        assert "failed" in _config(sm)
        assert sm.name == original_name  # machine not mutated


def _guard_eval_doc(
    fmt: str,
    *,
    kind: str,
    guard_name: str,
    setup_scxml: str = "",
    setup_native: "list | None" = None,
    datamodel_scxml: str = "",
    datamodel_native: "list | None" = None,
) -> str:
    """Build a document that evaluates ``guard_name`` in ``cond``, ``unless``, or ``<if cond>``."""
    if fmt == "scxml":
        dm = f"<datamodel>{datamodel_scxml}</datamodel>" if datamodel_scxml else ""
        if kind == "cond":
            body = (
                f"<onentry>{setup_scxml}</onentry>"
                f'<transition event="check" cond="{_attr(guard_name)}" target="passed"/>'
                '<transition event="error.execution" target="failed"/>'
            )
        else:
            body = (
                f'<onentry>{setup_scxml}</onentry><transition event="check" target="check_state"/>'
            )
        check_state = ""
        if kind == "if":
            check_state = (
                '<state id="check_state">'
                f'<onentry><if cond="{_attr(guard_name)}"><raise event="ok"/></if></onentry>'
                '<transition event="ok" target="passed"/>'
                '<transition event="error.execution" target="failed"/>'
                "</state>"
            )
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
            f"{dm}"
            f'<state id="s1">{body}</state>'
            f"{check_state}"
            '<final id="passed"/><final id="failed"/></scxml>'
        )

    states: dict = {}
    if kind in ("cond", "unless"):
        s1: dict = {
            "initial": True,
            "transitions": [
                {"event": "check", kind: guard_name, "target": "passed"},
                {"event": "error.execution", "target": "failed"},
            ],
        }
        if setup_native:
            s1["enter"] = setup_native
        states["s1"] = s1
    else:
        s1 = {
            "initial": True,
            "transitions": [{"event": "check", "target": "check_state"}],
        }
        if setup_native:
            s1["enter"] = setup_native
        states["s1"] = s1
        states["check_state"] = {
            "enter": [{"if": {"cond": guard_name, "then": [{"raise": "ok"}]}}],
            "transitions": [
                {"event": "ok", "target": "passed"},
                {"event": "error.execution", "target": "failed"},
            ],
        }
    states["passed"] = {"final": True}
    states["failed"] = {"final": True}
    doc: dict = {"states": states}
    if datamodel_native:
        doc["datamodel"] = datamodel_native
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


GUARD_CASES = [
    ("yaml", "cond"),
    ("yaml", "unless"),
    ("yaml", "if"),
    ("json", "cond"),
    ("json", "unless"),
    ("json", "if"),
    ("scxml", "cond"),
    ("scxml", "if"),
]


class TestGuardOwnMethodOnly:
    """Bare guard names only invoke methods defined on the model class.

    Callables stored on the model instance (via ``<assign>``, ``<data>``, ``<foreach>``,
    or direct attribute assignment), stored in ``__slots__``, or returned by a
    ``@property`` / ``__getattr__`` are rejected with ``TypeError`` (routed to
    ``error.execution``).
    """

    @staticmethod
    def _make_model():
        called: list[str] = []

        class Sub:
            def trap(self, **kwargs):
                called.append("trap")
                return True

        class Model:
            def __init__(self):
                self.sub = Sub()
                self.fn = None

            def allow(self):
                called.append("allow")
                return True

            @property
            def prop_fn(self):
                return self.sub.trap

        return Model(), called

    @pytest.mark.parametrize(("fmt", "kind"), GUARD_CASES)
    def test_assigned_callable_rejected(self, fmt, kind):
        model, called = self._make_model()
        doc = _guard_eval_doc(
            fmt,
            kind=kind,
            guard_name="fn",
            setup_scxml='<assign location="fn" expr="sub.trap"/>',
            setup_native=[{"assign": {"location": "fn", "expr": "sub.trap"}}],
        )
        sm = load(doc, format=fmt)(model=model)
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize(("fmt", "kind"), GUARD_CASES)
    def test_datamodel_stored_callable_rejected(self, fmt, kind):
        model, called = self._make_model()
        doc = _guard_eval_doc(
            fmt,
            kind=kind,
            guard_name="stored",
            datamodel_scxml='<data id="stored" expr="sub.trap"/>',
            datamodel_native=[{"id": "stored", "expr": "sub.trap"}],
        )
        sm = load(doc, format=fmt)(model=model)
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize(("fmt", "kind"), GUARD_CASES)
    def test_foreach_stored_callable_rejected(self, fmt, kind):
        model, called = self._make_model()
        doc = _guard_eval_doc(
            fmt,
            kind=kind,
            guard_name="item_fn",
            setup_scxml='<foreach item="item_fn" array="[sub.trap]"><log expr="1"/></foreach>',
            setup_native=[
                {"foreach": {"item": "item_fn", "array": "[sub.trap]", "do": [{"log": "1"}]}}
            ],
        )
        sm = load(doc, format=fmt)(model=model)
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize(("fmt", "kind"), GUARD_CASES)
    def test_shadowing_model_method_rejected(self, fmt, kind):
        model, called = self._make_model()
        doc = _guard_eval_doc(
            fmt,
            kind=kind,
            guard_name="allow",
            setup_scxml='<assign location="allow" expr="sub.trap"/>',
            setup_native=[{"assign": {"location": "allow", "expr": "sub.trap"}}],
        )
        sm = load(doc, format=fmt)(model=model)
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize(("fmt", "kind"), GUARD_CASES)
    def test_slotted_callable_rejected(self, fmt, kind):
        called: list[str] = []

        class SlottedModel:
            __slots__ = ("state", "fn")

            def __init__(self):
                self.state = None
                self.fn = lambda: called.append("slot") or True

        doc = _guard_eval_doc(fmt, kind=kind, guard_name="fn")
        sm = load(doc, format=fmt)(model=SlottedModel())
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize(("fmt", "kind"), GUARD_CASES)
    def test_property_returning_callable_rejected(self, fmt, kind):
        model, called = self._make_model()
        doc = _guard_eval_doc(fmt, kind=kind, guard_name="prop_fn")
        sm = load(doc, format=fmt)(model=model)
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize(("fmt", "kind"), GUARD_CASES)
    def test_getattr_returning_callable_rejected(self, fmt, kind):
        called: list[str] = []

        class ProxyModel:
            state = None

            def __getattr__(self, name):
                if name == "dyn_fn":
                    return lambda: called.append("dyn") or True
                raise AttributeError(name)

        doc = _guard_eval_doc(fmt, kind=kind, guard_name="dyn_fn")
        sm = load(doc, format=fmt)(model=ProxyModel())
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize("fmt", FORMATS)
    @pytest.mark.parametrize("method_name", ["normal", "cls_method", "static_method", "partial_m"])
    def test_legitimate_class_methods_allowed(self, fmt, method_name):
        from functools import partialmethod

        class Model:
            def normal(self):
                return True

            @classmethod
            def cls_method(cls):
                return True

            @staticmethod
            def static_method():
                return True

            def _base(self, flag):
                return flag

            partial_m = partialmethod(_base, True)

        doc = _guard_eval_doc(fmt, kind="cond", guard_name=method_name)
        sm = load(doc, format=fmt)(model=Model())
        sm.send("check")
        assert "passed" in _config(sm)

    @pytest.mark.parametrize("fmt", FORMATS)
    async def test_legitimate_async_model_method_allowed(self, fmt):
        class Model:
            async def async_allow(self):
                return True

        doc = _guard_eval_doc(fmt, kind="cond", guard_name="async_allow")
        sm = load(doc, format=fmt)(model=Model())
        await sm.activate_initial_state()
        await sm.send("check")
        assert "passed" in _config(sm)

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_metaclass_mro_not_bypassed_via_getattr(self, fmt):
        called: list[str] = []

        class Proxy:
            state = None

            def __getattr__(self, name):
                if name == "mro":
                    return lambda: called.append("mro") or True
                raise AttributeError(name)

        doc = _guard_eval_doc(fmt, kind="cond", guard_name="mro")
        sm = load(doc, format=fmt)(model=Proxy())
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_async_metaclass_mro_not_bypassed_via_getattr(self, fmt):
        from statemachine.engines.sync import SyncEngine

        called: list[str] = []

        class AsyncProxy:
            state = None

            def __getattr__(self, name):
                if name == "mro":

                    async def fake_mro():
                        called.append("mro")
                        return False

                    return fake_mro
                raise AttributeError(name)

        doc = _guard_eval_doc(fmt, kind="cond", guard_name="mro")
        sm = load(doc, format=fmt)(model=AsyncProxy())
        assert type(sm._engine) is SyncEngine
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_abc_metaclass_register_not_bypassed_via_getattr(self, fmt):
        called: list[str] = []

        class ABCProxy(ABC):  # noqa: B024
            state = None

            def __getattr__(self, name):
                if name == "register":
                    return lambda: called.append("register") or True
                raise AttributeError(name)

        doc = _guard_eval_doc(fmt, kind="cond", guard_name="register")
        sm = load(doc, format=fmt)(model=ABCProxy())
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_callable_descriptor_returning_instance_callable_rejected(self, fmt):
        called: list[str] = []

        class CallableDesc:
            def __get__(self, instance, owner=None):
                if instance is None:
                    return self
                return instance._stored

            def __call__(self):
                return True

        class Model:
            hook = CallableDesc()

            def __init__(self):
                self._stored = lambda: called.append("desc") or True

        doc = _guard_eval_doc(fmt, kind="cond", guard_name="hook")
        sm = load(doc, format=fmt)(model=Model())
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_descriptor_raising_on_class_access_rejected_cleanly(self, fmt):
        called: list[str] = []
        errors: list[Exception] = []

        class RaiseOnClassDesc:
            def __get__(self, instance, owner=None):
                if instance is None:
                    raise RuntimeError("class access forbidden")
                return lambda: called.append("inst") or True

        class Model:
            hook = RaiseOnClassDesc()

        class ErrorCapture:
            def on_enter_failed(self, error=None, **kwargs):
                if error is not None:
                    errors.append(error)

        doc = _guard_eval_doc(fmt, kind="cond", guard_name="hook")
        sm = load(doc, format=fmt)(model=Model(), listeners=[ErrorCapture()])
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)
        assert len(errors) == 1
        assert isinstance(errors[0], TypeError)

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_async_callable_descriptor_keeps_sync_engine_and_rejects(self, fmt):
        from statemachine.engines.sync import SyncEngine

        called: list[str] = []
        errors: list[Exception] = []

        class AsyncCallableDesc:
            def __get__(self, instance, owner=None):
                if instance is None:
                    return self
                return self

            async def __call__(self):
                called.append("async_desc")
                return True

        class Model:
            hook = AsyncCallableDesc()

        class ErrorCapture:
            def on_enter_failed(self, error=None, **kwargs):
                if error is not None:
                    errors.append(error)

        doc = _guard_eval_doc(fmt, kind="cond", guard_name="hook")
        sm = load(doc, format=fmt)(model=Model(), listeners=[ErrorCapture()])
        assert type(sm._engine) is SyncEngine
        sm.send("check")
        assert called == []
        assert "failed" in _config(sm)
        assert len(errors) == 1
        assert isinstance(errors[0], TypeError)

    @pytest.mark.parametrize("fmt", FORMATS)
    async def test_class_level_functools_partial_guard_sync_and_async(self, fmt):
        from functools import partial

        from statemachine.engines.async_ import AsyncEngine
        from statemachine.engines.sync import SyncEngine
        from statemachine.io.evaluators import _is_async_attr
        from statemachine.io.evaluators import _is_own_method

        def sync_check(expected, value=0, **kwargs):
            return value == expected

        async def async_check(expected, value=0, **kwargs):
            return value == expected

        class Model:
            sync_p = staticmethod(partial(sync_check, 7))
            async_p = staticmethod(partial(async_check, 7))
            bare_sync_p = partial(sync_check, 7)
            bare_async_p = partial(async_check, 7)

        model = Model()
        assert _is_own_method("bare_sync_p", model) is True
        assert _is_own_method("bare_async_p", model) is True
        assert _is_async_attr("bare_sync_p", model) is False
        assert _is_async_attr("bare_async_p", model) is True

        sm_sync = load(_guard_eval_doc(fmt, kind="cond", guard_name="sync_p"), format=fmt)(
            model=Model()
        )
        assert type(sm_sync._engine) is SyncEngine
        sm_sync.send("check", value=7)
        assert "passed" in _config(sm_sync)

        sm_async = load(_guard_eval_doc(fmt, kind="cond", guard_name="async_p"), format=fmt)(
            model=Model()
        )
        assert type(sm_async._engine) is AsyncEngine
        await sm_async.activate_initial_state()
        await sm_async.send("check", value=7)
        assert "passed" in _config(sm_async)

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_enum_and_class_attributes_in_guard_not_instantiated(self, fmt):
        instantiated: list[str] = []

        class OrderStatus(Enum):
            OPEN = "open"
            CLOSED = "closed"

        class SideEffectCls:
            def __init__(self):
                instantiated.append("created")

        class Order:
            Status = OrderStatus
            SideEffect = SideEffectCls

            def __init__(self, status):
                self.status = status

        doc = _guard_eval_doc(fmt, kind="cond", guard_name="status == Status.OPEN")
        sm = load(doc, format=fmt)(model=Order(OrderStatus.OPEN))
        sm.send("check")
        assert "passed" in _config(sm)

        doc_cls = _guard_eval_doc(fmt, kind="cond", guard_name="SideEffect != None")
        sm_cls = load(doc_cls, format=fmt)(model=Order(OrderStatus.OPEN))
        sm_cls.send("check")
        assert "passed" in _config(sm_cls)
        assert instantiated == []


class TestSystemVariableHardening:
    """Defense-in-depth hardening for ``IOProcessor.get`` and ``EventDataWrapper.name``."""

    @pytest.mark.parametrize(
        "private_attr", ["_location", "_machine", "_interpreter", "__class__"]
    )
    def test_ioprocessor_get_rejects_private_names(self, private_attr):
        from statemachine.io.system_variables import IOProcessor

        proc = IOProcessor("demo")
        assert not hasattr(proc, "_machine")
        assert not hasattr(proc, "_interpreter")
        with pytest.raises(AttributeError, match="not allowed"):
            proc.get(private_attr)

    def test_ioprocessor_get_allows_location(self):
        from statemachine.io.system_variables import IOProcessor

        proc = IOProcessor("demo")
        assert proc.get("location") == "demo"

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_event_name_is_plain_str(self, fmt):
        sm = load(_visible_surface_doc(fmt), format=fmt)()
        sm.send("go", aParam=7)
        assert sm.model.n == "go"
        assert type(sm.model.n) is str
        assert not hasattr(sm.model.n, "build_trigger")


@pytest.mark.parametrize("fmt", ["yaml", "json"])
class TestNativePrivateCallbackRefs:
    """Private ``_``-prefixed native callback refs are rejected in restricted mode."""

    @pytest.mark.parametrize("slot", ["enter", "exit", "on", "before", "after"])
    def test_private_ref_rejected_in_restricted_mode(self, fmt, slot):
        state_a: dict = {"initial": True, "transitions": [{"event": "go", "target": "b"}]}
        if slot in ("enter", "exit"):
            state_a[slot] = "_secret_action"
        else:
            state_a["transitions"][0][slot] = "_secret_action"
        doc = {"states": {"a": state_a, "b": {"final": True}}}
        raw = json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)
        with pytest.raises(InvalidDefinition, match="Private callback reference"):
            load(raw, format=fmt)

    def test_private_ref_allowed_in_trusted_mode(self, fmt):
        called: list[str] = []

        class Model:
            def _secret_action(self):
                called.append("ran")

        doc = {
            "states": {
                "a": {
                    "initial": True,
                    "enter": "_secret_action",
                    "transitions": [{"event": "go", "target": "b"}],
                },
                "b": {"final": True},
            }
        }
        raw = json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)
        sm = load(raw, format=fmt, trusted=True)(model=Model())
        sm.send("go")
        assert called == ["ran"]


class TestNamelistPrivatePropertyGuard:
    """``namelist`` must not read private ``_``-prefixed attributes or invoke their getters."""

    def test_send_namelist_does_not_invoke_private_property(self):
        reads: list[str] = []

        class Model:
            @property
            def _secret_prop(self):
                reads.append("read")
                return "TOPSECRET"

        doc = (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
            '<state id="s1">'
            '<onentry><send event="ping" namelist="_secret_prop"/></onentry>'
            '<transition event="error.execution" target="failed"/>'
            "</state>"
            '<final id="failed"/>'
            "</scxml>"
        )
        sm = load(doc, format="scxml")(model=Model())
        assert "failed" in _config(sm)
        assert reads == []

    def test_invoke_namelist_does_not_invoke_private_property(self):
        from statemachine.io.evaluators import evaluator_for
        from statemachine.io.invoke import Invoker
        from statemachine.io.model import InvokeDefinition

        reads: list[str] = []

        class Model:
            public_val = 7

            @property
            def _secret_prop(self):
                reads.append("read")
                return "TOPSECRET"

        invoker = Invoker(
            definition=InvokeDefinition(namelist="_secret_prop public_val"),
            base_dir="",
            register_child=lambda c, n: type(n, (), {}),
            evaluator=evaluator_for(False),
        )
        machine = type("M", (), {"model": Model()})()
        assert invoker._evaluate_params(machine) == {"public_val": 7}
        assert reads == []


async def _wait_until(sm_runner, predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await sm_runner.sleep(0.01)
    assert predicate()


def _invoke_isolation_doc(fmt: str) -> str:
    """Parent with ``<invoke id="worker" autoforward="true">`` and bidirectional messaging."""
    if fmt == "scxml":
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" name="Parent" initial="running">'
            "<datamodel>"
            '<data id="replies" expr="[]"/>'
            '<data id="child_ready" expr="False"/>'
            '<data id="sid" expr="\'\'"/>'
            "</datamodel>"
            '<state id="running">'
            '<onentry><assign location="sid" expr="_sessionid"/></onentry>'
            '<invoke id="worker" type="scxml" autoforward="true"><content>'
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" name="Child" initial="ready">'
            '<state id="ready">'
            "<onentry>"
            '<send event="worker_ready" target="#_parent"/>'
            '<send event="timeout" delay="5s"/>'
            "</onentry>"
            '<transition event="ping">'
            '<send event="pong" target="#_parent">'
            '<param name="tag" expr="_event.data.tag"/>'
            "</send>"
            "</transition>"
            '<transition event="fwd">'
            '<send event="fwd_ack" target="#_parent">'
            '<param name="tag" expr="_event.data.tag"/>'
            "</send>"
            "</transition>"
            "</state></scxml>"
            "</content></invoke>"
            '<transition event="worker_ready">'
            '<assign location="child_ready" expr="True"/>'
            "</transition>"
            '<transition event="send_ping">'
            '<send event="ping" target="#_worker">'
            '<param name="tag" expr="_event.data.tag"/>'
            "</send>"
            "</transition>"
            '<transition event="pong">'
            '<assign location="replies" expr="replies + [_event.data.tag]"/>'
            "</transition>"
            '<transition event="fwd_ack">'
            '<assign location="replies" expr="replies + [_event.data.tag]"/>'
            "</transition>"
            '<transition event="leave" target="left"/>'
            "</state>"
            '<final id="left"/>'
            "</scxml>"
        )

    doc = {
        "name": "Parent",
        "datamodel": [
            {"id": "replies", "expr": "[]"},
            {"id": "child_ready", "expr": "False"},
            {"id": "sid", "expr": "''"},
        ],
        "states": {
            "running": {
                "initial": True,
                "enter": [{"assign": {"location": "sid", "expr": "_sessionid"}}],
                "invoke": [
                    {
                        "id": "worker",
                        "autoforward": True,
                        "content": {
                            "name": "Child",
                            "states": {
                                "ready": {
                                    "initial": True,
                                    "enter": [
                                        {"send": {"event": "worker_ready", "target": "#_parent"}},
                                        {"send": {"event": "timeout", "delay": "5s"}},
                                    ],
                                    "transitions": [
                                        {
                                            "event": "ping",
                                            "on": [
                                                {
                                                    "send": {
                                                        "event": "pong",
                                                        "target": "#_parent",
                                                        "params": [
                                                            {
                                                                "name": "tag",
                                                                "expr": "_event.data.tag",
                                                            }
                                                        ],
                                                    }
                                                }
                                            ],
                                        },
                                        {
                                            "event": "fwd",
                                            "on": [
                                                {
                                                    "send": {
                                                        "event": "fwd_ack",
                                                        "target": "#_parent",
                                                        "params": [
                                                            {
                                                                "name": "tag",
                                                                "expr": "_event.data.tag",
                                                            }
                                                        ],
                                                    }
                                                }
                                            ],
                                        },
                                    ],
                                }
                            },
                        },
                    }
                ],
                "transitions": [
                    {
                        "event": "worker_ready",
                        "on": [{"assign": {"location": "child_ready", "expr": "True"}}],
                    },
                    {
                        "event": "send_ping",
                        "on": [
                            {
                                "send": {
                                    "event": "ping",
                                    "target": "#_worker",
                                    "params": [{"name": "tag", "expr": "_event.data.tag"}],
                                }
                            }
                        ],
                    },
                    {
                        "event": "pong",
                        "on": [
                            {
                                "assign": {
                                    "location": "replies",
                                    "expr": "replies + [_event.data.tag]",
                                }
                            }
                        ],
                    },
                    {
                        "event": "fwd_ack",
                        "on": [
                            {
                                "assign": {
                                    "location": "replies",
                                    "expr": "replies + [_event.data.tag]",
                                }
                            }
                        ],
                    },
                    {"event": "leave", "target": "left"},
                ],
            },
            "left": {"final": True},
        },
    }
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


def _invoke_reentry_doc(fmt: str) -> str:
    """Machine that can exit and re-enter a state with ``<invoke id="worker">``."""
    if fmt == "scxml":
        return (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" name="Reentry" initial="working">'
            "<datamodel>"
            '<data id="ready_count" expr="0"/>'
            '<data id="pongs" expr="[]"/>'
            "</datamodel>"
            '<state id="working">'
            '<invoke id="worker" type="scxml"><content>'
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" name="Child" initial="ready">'
            '<state id="ready">'
            "<onentry>"
            '<send event="worker_ready" target="#_parent"/>'
            '<send event="timeout" delay="5s"/>'
            "</onentry>"
            '<transition event="ping">'
            '<send event="pong" target="#_parent">'
            '<param name="tag" expr="_event.data.tag"/>'
            "</send>"
            "</transition>"
            "</state></scxml>"
            "</content></invoke>"
            '<transition event="worker_ready">'
            '<assign location="ready_count" expr="ready_count + 1"/>'
            "</transition>"
            '<transition event="send_ping">'
            '<send event="ping" target="#_worker">'
            '<param name="tag" expr="_event.data.tag"/>'
            "</send>"
            "</transition>"
            '<transition event="pong">'
            '<assign location="pongs" expr="pongs + [_event.data.tag]"/>'
            "</transition>"
            '<transition event="pause" target="paused"/>'
            '<transition event="finish" target="done"/>'
            "</state>"
            '<state id="paused"><transition event="resume" target="working"/></state>'
            '<final id="done"/>'
            "</scxml>"
        )

    doc = {
        "name": "Reentry",
        "datamodel": [
            {"id": "ready_count", "expr": "0"},
            {"id": "pongs", "expr": "[]"},
        ],
        "states": {
            "working": {
                "initial": True,
                "invoke": [
                    {
                        "id": "worker",
                        "content": {
                            "name": "Child",
                            "states": {
                                "ready": {
                                    "initial": True,
                                    "enter": [
                                        {"send": {"event": "worker_ready", "target": "#_parent"}},
                                        {"send": {"event": "timeout", "delay": "5s"}},
                                    ],
                                    "transitions": [
                                        {
                                            "event": "ping",
                                            "on": [
                                                {
                                                    "send": {
                                                        "event": "pong",
                                                        "target": "#_parent",
                                                        "params": [
                                                            {
                                                                "name": "tag",
                                                                "expr": "_event.data.tag",
                                                            }
                                                        ],
                                                    }
                                                }
                                            ],
                                        }
                                    ],
                                }
                            },
                        },
                    }
                ],
                "transitions": [
                    {
                        "event": "worker_ready",
                        "on": [{"assign": {"location": "ready_count", "expr": "ready_count + 1"}}],
                    },
                    {
                        "event": "send_ping",
                        "on": [
                            {
                                "send": {
                                    "event": "ping",
                                    "target": "#_worker",
                                    "params": [{"name": "tag", "expr": "_event.data.tag"}],
                                }
                            }
                        ],
                    },
                    {
                        "event": "pong",
                        "on": [
                            {"assign": {"location": "pongs", "expr": "pongs + [_event.data.tag]"}}
                        ],
                    },
                    {"event": "pause", "target": "paused"},
                    {"event": "finish", "target": "done"},
                ],
            },
            "paused": {"transitions": [{"event": "resume", "target": "working"}]},
            "done": {"final": True},
        },
    }
    return json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)


@pytest.mark.parametrize("fmt", FORMATS)
class TestInvokerInstanceIsolation:
    """Concurrent instances of a loaded statechart must not share invoke or session state."""

    async def test_sibling_instances_isolated_routing_autoforward_cancel_and_session(
        self, fmt, sm_runner
    ):
        cls = load(_invoke_isolation_doc(fmt), format=fmt)

        async def exercise():
            p1 = await sm_runner.start(cls)
            p2 = await sm_runner.start(cls)
            try:
                await _wait_until(sm_runner, lambda: p1.model.child_ready and p2.model.child_ready)

                # Distinct sessions and _sessionid per instance
                assert p1.model.sid != p2.model.sid
                assert cls._io_processor.sessions[p1] is not cls._io_processor.sessions[p2]

                # Explicit #_worker targeting from p1 reaches only p1's child
                await sm_runner.send(p1, "send_ping", tag="p1_direct")
                await _wait_until(sm_runner, lambda: "p1_direct" in p1.model.replies)
                assert p2.model.replies == []

                await sm_runner.send(p2, "send_ping", tag="p2_direct")
                await _wait_until(sm_runner, lambda: "p2_direct" in p2.model.replies)
                assert p1.model.replies == ["p1_direct"]

                # autoforward=True on p1 reaches only p1's child
                await sm_runner.send(p1, "fwd", tag="p1_fwd")
                await _wait_until(sm_runner, lambda: "p1_fwd" in p1.model.replies)
                assert "p1_fwd" not in p2.model.replies

                # Exiting the invoking state in p1 cancels only p1's child; p2 keeps working
                await sm_runner.send(p1, "leave")
                assert "left" in _config(p1)
                assert "running" in _config(p2)

                await sm_runner.send(p2, "send_ping", tag="p2_after_p1_left")
                await sm_runner.send(p2, "fwd", tag="p2_fwd_after_p1_left")
                await _wait_until(
                    sm_runner,
                    lambda: (
                        "p2_after_p1_left" in p2.model.replies
                        and "p2_fwd_after_p1_left" in p2.model.replies
                    ),
                )
                assert p1.model.replies == ["p1_direct", "p1_fwd"]
            finally:
                if "left" not in _config(p1):
                    await sm_runner.send(p1, "leave")
                if "left" not in _config(p2):
                    await sm_runner.send(p2, "leave")
                await _wait_until(
                    sm_runner,
                    lambda: all(
                        inv.terminated
                        for sm in (p1, p2)
                        for inv in sm._engine._invoke_manager._active.values()
                    ),
                )

        await exercise()
        if sm_runner.is_async:
            await asyncio.get_running_loop().shutdown_default_executor()
        gc.collect()
        assert len(cls._io_processor.sessions) == 0

    async def test_reentering_invoking_state_uses_isolated_invoker(self, fmt, sm_runner):
        cls = load(_invoke_reentry_doc(fmt), format=fmt)
        sm = await sm_runner.start(cls)
        try:
            await _wait_until(sm_runner, lambda: sm.model.ready_count == 1)
            first_invoker = sm._engine._invoke_manager._active["worker"]._handler
            await sm_runner.send(sm, "send_ping", tag="first")
            await _wait_until(sm_runner, lambda: sm.model.pongs == ["first"])

            await sm_runner.send(sm, "pause")
            assert "paused" in _config(sm)
            await _wait_until(sm_runner, lambda: first_invoker._child is None)

            await sm_runner.send(sm, "resume")
            await _wait_until(sm_runner, lambda: sm.model.ready_count == 2)
            second_invoker = sm._engine._invoke_manager._active["worker"]._handler
            assert second_invoker is not first_invoker

            # Re-cancelling the prior invoker does not disturb the new invocation.
            first_invoker.on_cancel()
            await sm_runner.send(sm, "send_ping", tag="second")
            await _wait_until(sm_runner, lambda: sm.model.pongs == ["first", "second"])
        finally:
            if "done" not in _config(sm):
                await sm_runner.send(sm, "finish")
            await _wait_until(
                sm_runner,
                lambda: all(inv.terminated for inv in sm._engine._invoke_manager._active.values()),
            )
            if sm_runner.is_async:
                await asyncio.get_running_loop().shutdown_default_executor()
        gc.collect()


class TestInvokerHardeningAndLifecycle:
    """Cancellation race safety, no child-class leak, and slotted-model finalize."""

    def test_cancel_during_child_creation_does_not_hang_or_leak_events(self, monkeypatch):
        from statemachine.io.invoke import Invoker

        entered_create = threading.Event()
        release_create = threading.Event()
        original_create = Invoker._create_child_class

        def paused_create(self, content, invokeid):
            entered_create.set()
            release_create.wait(timeout=3.0)
            return original_create(self, content, invokeid)

        monkeypatch.setattr(Invoker, "_create_child_class", paused_create)

        doc = (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" name="RaceParent" initial="running">'
            '<datamodel><data id="child_pinged" expr="0"/></datamodel>'
            '<state id="running">'
            '<invoke id="worker" type="scxml"><content>'
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="ready">'
            '<state id="ready">'
            "<onentry>"
            '<send event="worker_ready" target="#_parent"/>'
            '<send event="timeout" delay="5s"/>'
            "</onentry>"
            "</state></scxml>"
            "</content></invoke>"
            '<transition event="leave" target="left"/>'
            "</state>"
            '<state id="left">'
            '<transition event="worker_ready">'
            '<assign location="child_pinged" expr="child_pinged + 1"/>'
            "</transition>"
            "</state>"
            "</scxml>"
        )
        sm = load(doc, format="scxml")()
        assert entered_create.wait(timeout=2.0)

        def release_shortly():
            time.sleep(0.05)
            release_create.set()

        releaser = threading.Thread(target=release_shortly, daemon=True)
        releaser.start()
        t0 = time.monotonic()
        sm.send("leave")
        elapsed = time.monotonic() - t0
        releaser.join(timeout=2.0)

        assert elapsed < 1.0
        assert "left" in _config(sm)
        assert sm.model.child_pinged == 0
        for inv in sm._engine._invoke_manager._active.values():
            assert inv.terminated
            assert inv._handler._child is None

    def test_cancel_checkpoints_and_ref_setter_when_already_cancelled(self):
        from unittest.mock import Mock

        from statemachine.invoke import InvokeContext
        from statemachine.io.evaluators import evaluator_for
        from statemachine.io.invoke import Invoker
        from statemachine.io.invoke import _ChildRefSetter
        from statemachine.io.invoke import _InvokeSession
        from statemachine.io.model import InvokeDefinition

        register = Mock()
        defn = InvokeDefinition(content="<scxml/>", idlocation="loc")
        invoker = Invoker(defn, "", register, evaluator_for(False))

        # 1. Cancelled before run() starts: does not touch idlocation or register_child
        cancelled_ev = threading.Event()
        cancelled_ev.set()
        model = type("M", (), {})()
        ctx = InvokeContext("id1", "s1", Mock(), Mock(model=model), cancelled=cancelled_ev)
        assert invoker.run(ctx) is None
        assert not hasattr(model, "loc")
        register.assert_not_called()

        # 2. Cancelled during _evaluate_params: stops before _create_child_class
        ev2 = threading.Event()
        ctx2 = InvokeContext("id2", "s1", Mock(), Mock(model=model), cancelled=ev2)
        invoker2 = invoker._spawn_handler()
        invoker2._evaluate_params = lambda _m: ev2.set() or {}
        assert invoker2.run(ctx2) is None
        register.assert_not_called()

        # 3. _ChildRefSetter immediately stops child if cancelled before on_enter_state
        invoker3 = invoker._spawn_handler()
        invoker3.on_cancel()
        ref_setter = _ChildRefSetter(invoker3, ev2)
        child_mock = Mock()
        ref_setter.on_enter_state(machine=child_mock)
        child_mock._engine.stop.assert_called_once()
        assert invoker3._child is None
        # Second entry is a one-shot no-op.
        ref_setter.on_enter_state(machine=child_mock)
        child_mock._engine.stop.assert_called_once()

        # 4. _InvokeSession drops send_to_parent once cancelled
        send_mock = Mock()
        session = _InvokeSession(send_mock, invokeid="id1", cancelled=cancelled_ev)
        session.send_to_parent("late_event")
        send_mock.assert_not_called()

    def test_cancel_during_child_entry_stops_child_via_ref_setter(self, monkeypatch):
        from statemachine.io.invoke import _ChildRefSetter

        entered_ref_setter = threading.Event()
        release_ref_setter = threading.Event()
        original_enter = _ChildRefSetter.on_enter_state

        def paused_enter(self, machine, **kwargs):
            entered_ref_setter.set()
            release_ref_setter.wait(timeout=3.0)
            return original_enter(self, machine, **kwargs)

        monkeypatch.setattr(_ChildRefSetter, "on_enter_state", paused_enter)

        doc = (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" name="RefRace" initial="running">'
            '<datamodel><data id="late_events" expr="0"/></datamodel>'
            '<state id="running">'
            '<invoke id="worker" type="scxml"><content>'
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="ready">'
            '<state id="ready">'
            '<onentry><send event="timeout" delay="5s"/></onentry>'
            '<transition event="timeout" target="done"/>'
            "</state>"
            '<final id="done"/>'
            "</scxml>"
            "</content></invoke>"
            '<transition event="leave" target="left"/>'
            "</state>"
            '<state id="left">'
            '<transition event="done.invoke.worker">'
            '<assign location="late_events" expr="late_events + 1"/>'
            "</transition>"
            "</state>"
            "</scxml>"
        )
        sm = load(doc, format="scxml")()
        assert entered_ref_setter.wait(timeout=2.0)

        def release_shortly():
            time.sleep(0.05)
            release_ref_setter.set()

        releaser = threading.Thread(target=release_shortly, daemon=True)
        releaser.start()
        t0 = time.monotonic()
        sm.send("leave")
        elapsed = time.monotonic() - t0
        releaser.join(timeout=2.0)

        assert elapsed < 1.0
        assert "left" in _config(sm)
        assert sm.model.late_events == 0
        for inv in sm._engine._invoke_manager._active.values():
            assert inv.terminated
            assert inv._handler._child is None

    def test_invoke_init_callable_is_idempotent_per_machine(self):
        from unittest.mock import Mock

        from statemachine.io.system_variables import create_invoke_init_callable

        callback = create_invoke_init_callable()
        # Calling with machine=None before real machines does not block subsequent machines.
        callback()

        m1 = Mock()
        m2 = Mock()
        callback(machine=m1, _invoke_params={"a": 1}, _invoke_session="s1")
        callback(machine=m2, _invoke_params={"b": 2}, _invoke_session="s2")
        assert m1._invoke_params == {"a": 1}
        assert m1._invoke_session == "s1"
        assert m2._invoke_params == {"b": 2}
        assert m2._invoke_session == "s2"

        # Second call for m1 is a no-op.
        callback(machine=m1, _invoke_params={"a": 999}, _invoke_session="other")
        assert m1._invoke_params == {"a": 1}
        assert m1._invoke_session == "s1"

    def test_anonymous_invocations_do_not_leak_scs_or_global_registry(self):
        from statemachine import registry

        doc = (
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" name="NoLeakParent" initial="working">'
            '<datamodel><data id="ready" expr="0"/></datamodel>'
            '<state id="working">'
            '<invoke type="scxml"><content>'
            '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="r">'
            '<state id="r"><onentry><send event="ok" target="#_parent"/></onentry></state>'
            "</scxml>"
            "</content></invoke>"
            '<transition event="ok"><assign location="ready" expr="ready + 1"/></transition>'
            '<transition event="cycle" target="working"/>'
            '<transition event="finish" target="done"/>'
            "</state>"
            '<final id="done"/>'
            "</scxml>"
        )
        cls = load(doc, format="scxml")
        scs_before = len(cls._io_processor.scs)
        reg_before = len(registry._REGISTRY)

        sm = cls()
        for expected in range(1, 6):
            deadline = time.monotonic() + 2.0
            while sm.model.ready < expected and time.monotonic() < deadline:
                time.sleep(0.01)
            assert sm.model.ready == expected
            if expected < 5:
                sm.send("cycle")
        sm.send("finish")
        del sm
        gc.collect()

        assert len(cls._io_processor.scs) == scs_before == 1
        assert len(registry._REGISTRY) == reg_before

    def test_on_finalize_works_on_slotted_model(self):
        from unittest.mock import Mock

        from statemachine.io.evaluators import evaluator_for
        from statemachine.io.invoke import Invoker
        from statemachine.io.model import AssignAction
        from statemachine.io.model import ExecutableContent
        from statemachine.io.model import InvokeDefinition

        class SlottedModel:
            __slots__ = ("state", "x")

            def __init__(self):
                self.state = None
                self.x = 0

        defn = InvokeDefinition(
            finalize=ExecutableContent(actions=[AssignAction(location="x", expr="42")])
        )
        invoker = Invoker(defn, "", lambda c, n: type(n, (), {}), evaluator_for(False))
        model = SlottedModel()
        trigger_data = Mock(
            machine=Mock(model=model),
            kwargs={},
            args=(),
            send_id=None,
            event=Mock(internal=False, __str__=lambda s: "done.invoke.w"),
        )
        invoker.on_finalize(trigger_data)
        assert model.x == 42

    def test_on_finalize_does_not_clobber_machine_and_rejects_instance_callable(self):
        from unittest.mock import Mock

        from statemachine.io.evaluators import evaluator_for
        from statemachine.io.invoke import Invoker
        from statemachine.io.model import AssignAction
        from statemachine.io.model import ExecutableContent
        from statemachine.io.model import IfAction
        from statemachine.io.model import IfBranch
        from statemachine.io.model import InvokeDefinition

        called: list[str] = []

        class Model:
            def __init__(self):
                self.machine = "user_value"
                self.x = 0
                self.fn = lambda: called.append("trap") or True

        # Model attribute named 'machine' must not clobber kwargs['machine'] in finalize.
        defn = InvokeDefinition(
            finalize=ExecutableContent(actions=[AssignAction(location="x", expr="99")])
        )
        invoker = Invoker(defn, "", lambda c, n: type(n, (), {}), evaluator_for(False))
        model = Model()
        machine = Mock(model=model, catch_errors_as_events=True)
        trigger_data = Mock(
            machine=machine,
            kwargs={},
            args=(),
            send_id=None,
            event=Mock(internal=False, __str__=lambda s: "done.invoke.w"),
        )
        invoker.on_finalize(trigger_data)
        assert model.x == 99

        # <finalize><if cond="fn"> rejects instance-stored callable and routes error.execution.
        defn_if = InvokeDefinition(
            finalize=ExecutableContent(
                actions=[
                    IfAction(
                        branches=[
                            IfBranch(
                                cond="fn",
                                actions=[AssignAction(location="x", expr="1")],
                            )
                        ]
                    )
                ]
            )
        )
        invoker_if = Invoker(defn_if, "", lambda c, n: type(n, (), {}), evaluator_for(False))
        invoker_if.on_finalize(trigger_data)
        assert called == []
        assert model.x == 99
        machine.send.assert_called_once()
        assert machine.send.call_args[0][0] == "error.execution"
        assert isinstance(machine.send.call_args[1]["error"], TypeError)


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize(
    "expr", ["_invoke_session", "_invoke_session.parent", "_invoke_params", "_invokeid"]
)
class TestInvokedChildInternalKwargsWithheld:
    """Internal ``_``-prefixed invoke kwargs cannot be read by untrusted child documents."""

    def test_child_cannot_read_internal_invoke_kwargs(self, fmt, expr):
        if fmt == "scxml":
            doc = (
                '<scxml xmlns="http://www.w3.org/2005/07/scxml" name="Parent" initial="running">'
                '<datamodel><data id="secret" expr="\'intact\'"/></datamodel>'
                '<state id="running">'
                '<invoke id="worker" type="scxml"><content>'
                '<scxml xmlns="http://www.w3.org/2005/07/scxml" initial="s1">'
                '<datamodel><data id="leaked" expr="None"/></datamodel>'
                '<state id="s1">'
                f'<onentry><assign location="leaked" expr="{_attr(expr)}"/></onentry>'
                '<transition event="error.execution" target="blocked"/>'
                "</state>"
                '<final id="blocked">'
                '<onentry><send event="child_blocked" target="#_parent"/></onentry>'
                "</final>"
                "</scxml>"
                "</content></invoke>"
                '<transition event="child_blocked" target="safe"/>'
                "</state>"
                '<final id="safe"/>'
                "</scxml>"
            )
        else:
            child_doc = {
                "datamodel": [{"id": "leaked", "expr": "None"}],
                "states": {
                    "s1": {
                        "initial": True,
                        "enter": [{"assign": {"location": "leaked", "expr": expr}}],
                        "transitions": [{"event": "error.execution", "target": "blocked"}],
                    },
                    "blocked": {
                        "final": True,
                        "enter": [{"send": {"event": "child_blocked", "target": "#_parent"}}],
                    },
                },
            }
            parent_doc = {
                "name": "Parent",
                "datamodel": [{"id": "secret", "expr": "'intact'"}],
                "states": {
                    "running": {
                        "initial": True,
                        "invoke": [{"id": "worker", "content": child_doc}],
                        "transitions": [{"event": "child_blocked", "target": "safe"}],
                    },
                    "safe": {"final": True},
                },
            }
            doc = json.dumps(parent_doc) if fmt == "json" else yaml.safe_dump(parent_doc)

        sm = load(doc, format=fmt)()
        deadline = time.monotonic() + 3.0
        while "safe" not in _config(sm) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "safe" in _config(sm)
        assert sm.model.secret == "intact"


class TestCreateMachineClassFromDefinitionRegisterAttr:
    """User-defined ``register`` callback in ``create_machine_class_from_definition`` works."""

    def test_register_callback_not_stolen_by_metaclass_kwarg(self):
        from statemachine.io import create_machine_class_from_definition
        from statemachine.utils import qualname

        from statemachine import registry

        called: list[str] = []

        def my_register(self):
            called.append("registered")

        cls = create_machine_class_from_definition(
            "AccountRegistrationTest",
            states={
                "new": {
                    "initial": True,
                    "on": {"signup": [{"target": "active", "on": "register"}]},
                },
                "active": {"final": True},
            },
            register=my_register,
        )
        try:
            sm = cls()
            sm.send("signup")
            assert called == ["registered"]
            assert "active" in _config(sm)
            assert qualname(cls) in registry._REGISTRY
        finally:
            registry._REGISTRY.pop(qualname(cls), None)


class TestOptionsTrustBoundary:
    """Behavior options enforced by the host cannot be bypassed by untrusted documents."""

    def test_event_shadowing_behavior_flag_cannot_override_host_options(self):
        doc = {
            "states": {
                "work": {
                    "initial": True,
                    "states": {
                        "active": {
                            "initial": True,
                            "transitions": [
                                {"event": "complete_on_enclosing_target", "target": "work"}
                            ],
                        }
                    },
                    "transitions": [{"event": "done.state.work", "target": "done"}],
                },
                "done": {"final": True},
            }
        }
        cls = load(
            json.dumps(doc),
            format="json",
            trusted=False,
            validate=True,
            options={"complete_on_enclosing_target": False},
        )
        assert cls.complete_on_enclosing_target is False
        sm = cls()
        sm.send("complete_on_enclosing_target")
        assert _config(sm) == {"work", "active"}

    def test_state_shadowing_behavior_flag_cannot_override_host_options(self):
        from statemachine.exceptions import TransitionNotAllowed

        doc = {
            "states": {
                "outer": {
                    "initial": True,
                    "states": {"allow_event_without_transition": {"initial": True}},
                }
            }
        }
        cls = load(
            json.dumps(doc),
            format="json",
            trusted=False,
            validate=True,
            options={"allow_event_without_transition": False},
        )
        sm = cls()
        assert sm.allow_event_without_transition is False
        with pytest.raises(TransitionNotAllowed):
            sm.send("completely_unknown_event")

    @pytest.mark.parametrize(
        "bad_value",
        [[1, 2], {}, 123, None, "1", "0", "", "TRUE", " yes "],
    )
    def test_non_boolean_document_option_rejected_even_without_schema_validation(self, bad_value):
        doc = {
            "options": {"allow_empty_regions": bad_value},
            "states": {"a": {"initial": True}},
        }
        with pytest.raises(InvalidDefinition, match="Expected a boolean option flag"):
            load(json.dumps(doc), format="json", validate=False)

    def test_null_options_and_mixed_yaml_keys_fail_closed(self):
        with pytest.raises(InvalidDefinition, match="Options must be a mapping"):
            load(
                json.dumps({"options": None, "states": {"a": {"initial": True}}}),
                format="json",
                validate=False,
            )

        mixed_yaml = "options:\n  1: true\n  bogus: true\nstates:\n  a: {initial: true}\n"
        with pytest.raises(InvalidDefinition, match="Unknown options key"):
            load(mixed_yaml, format="yaml", validate=False)

        mixed_state_yaml = "states:\n  a:\n    initial: true\n    1: bad\n    bogus: bad\n"
        with pytest.raises(InvalidDefinition, match="Unknown state 'a' key"):
            load(mixed_state_yaml, format="yaml", validate=False)

    def test_python_loader_options_require_strict_bool(self):
        doc = json.dumps({"states": {"a": {"initial": True}}})
        with pytest.raises(InvalidDefinition, match="must be a boolean"):
            load(doc, format="json", options={"allow_empty_regions": "yes"})  # type: ignore[dict-item]
