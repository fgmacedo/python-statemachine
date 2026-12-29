"""Bare-name resolution in native expressions is the same under both evaluators.

A name in a ``cond`` or in a value expression can come from the datamodel, from an attribute
of the bound model or from the keyword arguments passed to ``send``. The restricted
(``trusted=False``) and the trusted evaluators must resolve it to the same value.
"""

from functools import partialmethod

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.io import load

DOCUMENT = """
datamodel:
  - {{id: seen, expr: "None"}}
{datamodel}
states:
  wait:
    initial: true
    transitions:
      - event: go
        target: matched
        cond: "{expr} == {expected}"
        on:
          - assign: {{location: seen, expr: "{expr}"}}
      - {{event: go, target: unmatched}}
  matched: {{final: true}}
  unmatched: {{final: true}}
"""

VALUE_FROM_DATAMODEL = '  - {id: value, expr: "1"}'


class InstanceAttribute:
    def __init__(self):
        self.value = 3


class Property:
    @property
    def value(self):
        return 3


class ClassAttribute:
    value = 3


class Slots:
    __slots__ = ("value", "state", "seen")

    def __init__(self):
        self.value = 3


MODEL_KINDS = [
    pytest.param(kind, id=kind.__name__)
    for kind in (InstanceAttribute, Property, ClassAttribute, Slots)
]


@pytest.fixture(params=[False, True], ids=["restricted", "trusted"])
def trusted(request):
    return request.param


def _run(trusted, *, expected, expr="value", datamodel="", model=None, **payload):
    sc = load(
        DOCUMENT.format(datamodel=datamodel, expr=expr, expected=expected),
        format="yaml",
        trusted=trusted,
        validate=True,
    )
    sm = sc() if model is None else sc(model=model())
    sm.send("go", **payload)
    return sm


@pytest.mark.parametrize(
    ("datamodel", "payload", "expected"),
    [
        pytest.param(VALUE_FROM_DATAMODEL, {}, 1, id="datamodel-only"),
        pytest.param("", {"value": 5}, 5, id="kwarg-only"),
    ],
)
def test_name_from_a_single_source(trusted, datamodel, payload, expected):
    sm = _run(trusted, expected=expected, datamodel=datamodel, **payload)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == expected


@pytest.mark.parametrize("model", MODEL_KINDS)
def test_name_from_the_model_only(trusted, model):
    sm = _run(trusted, expected=3, model=model)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 3


def test_event_data_reaches_the_payload(trusted):
    sm = _run(
        trusted, expected=5, expr="_event.data.value", datamodel=VALUE_FROM_DATAMODEL, value=5
    )

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 5


def test_datamodel_shadows_the_payload(trusted):
    sm = _run(trusted, expected=1, datamodel=VALUE_FROM_DATAMODEL, value=5)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 1


@pytest.mark.parametrize("model", MODEL_KINDS)
def test_model_attribute_shadows_the_payload(trusted, model):
    sm = _run(trusted, expected=3, model=model, value=5)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 3


def test_assigned_value_shadows_the_payload(trusted):
    sc = load(
        """
        datamodel:
          - {id: value, expr: "1"}
        states:
          wait:
            initial: true
            transitions:
              - event: update
                on:
                  - assign: {location: value, expr: "7"}
              - {event: go, target: matched, cond: "value == 7"}
              - {event: go, target: unmatched}
          matched: {final: true}
          unmatched: {final: true}
        """,
        format="yaml",
        trusted=trusted,
        validate=True,
    )
    sm = sc()
    sm.send("update")
    sm.send("go", value=5)

    assert sm.configuration_values == {"matched"}


class Method:
    def value(self):
        return 3


class ClassMethod:
    @classmethod
    def value(cls):
        return 3


class StaticMethod:
    @staticmethod
    def value():
        return 3


class PartialMethod:
    def _value(self, result):
        return result

    value = partialmethod(_value, 3)


class _NamedCallable:
    __name__ = "value"

    def __call__(self):
        return 3


class CallableClassAttribute:
    value = _NamedCallable()


METHOD_KINDS = [
    pytest.param(kind, id=kind.__name__)
    for kind in (Method, ClassMethod, StaticMethod, PartialMethod, CallableClassAttribute)
]

ERROR_ROUTING_DOCUMENT = """
states:
  wait:
    initial: true
    transitions:
      - event: go
        target: matched
        cond: "{cond}"
      - event: error.execution
        target: errored
  matched: {{final: true}}
  errored: {{final: true}}
"""


class _ErrorRecorder:
    def __init__(self):
        self.errors: list[BaseException] = []

    def on_enter_errored(self, error=None, **kwargs):
        if error is not None:
            self.errors.append(error)


@pytest.mark.parametrize("model", METHOD_KINDS)
@pytest.mark.parametrize("payload", [{}, {"value": 5}], ids=["no-payload", "with-payload"])
def test_restricted_mode_calls_model_method_in_guard(model, payload):
    sc = load(
        ERROR_ROUTING_DOCUMENT.format(cond="value == 3"),
        format="yaml",
        trusted=False,
        validate=True,
    )
    sm = sc(model=model())
    sm.send("go", **payload)

    assert sm.configuration_values == {"matched"}


def test_restricted_mode_value_expr_reads_model_method_without_calling():
    sc = load(
        """
        datamodel:
          - {id: seen, expr: "None"}
        states:
          wait:
            initial: true
            transitions:
              - event: go
                target: done
                on:
                  - assign: {location: seen, expr: "value"}
          done: {final: true}
        """,
        format="yaml",
        trusted=False,
        validate=True,
    )
    model = Method()
    sm = sc(model=model)
    sm.send("go", value=5)

    assert sm.configuration_values == {"done"}
    assert sm.model.seen == model.value


@pytest.mark.parametrize("model", METHOD_KINDS)
def test_trusted_mode_does_not_resolve_a_model_method_by_bare_name(model):
    sm = _run(True, expected=5, model=model, value=5)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 5


@pytest.mark.parametrize("model", METHOD_KINDS)
def test_trusted_mode_model_method_without_payload_routes_name_error(model):
    sc = load(
        ERROR_ROUTING_DOCUMENT.format(cond="value == 3"),
        format="yaml",
        trusted=True,
        validate=True,
    )
    recorder = _ErrorRecorder()
    sm = sc(model=model(), listeners=[recorder])
    sm.send("go")

    assert sm.configuration_values == {"errored"}
    assert len(recorder.errors) == 1
    assert isinstance(recorder.errors[0], NameError)


@pytest.mark.parametrize("model", METHOD_KINDS)
def test_trusted_mode_calls_model_method_explicitly_via_model(model):
    sm = _run(True, expected=3, expr="model.value()", model=model, value=5)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 3


class InstanceCallable:
    def __init__(self):
        self.fn = lambda: 3


class SlotsCallable:
    __slots__ = ("fn", "state", "seen")

    def __init__(self):
        self.fn = lambda: 3


class PropertyCallable:
    @property
    def fn(self):
        return lambda: 3


NON_METHOD_CALLABLE_KINDS = [
    pytest.param(kind, id=kind.__name__)
    for kind in (InstanceCallable, SlotsCallable, PropertyCallable)
]


@pytest.mark.parametrize("model", NON_METHOD_CALLABLE_KINDS)
def test_trusted_mode_resolves_non_method_callables(model):
    sm = _run(True, expected=3, expr="fn()", model=model)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 3


@pytest.mark.parametrize("model", NON_METHOD_CALLABLE_KINDS)
def test_restricted_mode_rejects_non_method_callables_in_guard(model):
    sc = load(
        ERROR_ROUTING_DOCUMENT.format(cond="fn == 3"),
        format="yaml",
        trusted=False,
        validate=True,
    )
    recorder = _ErrorRecorder()
    sm = sc(model=model(), listeners=[recorder])
    sm.send("go")

    assert sm.configuration_values == {"errored"}
    assert len(recorder.errors) == 1
    assert isinstance(recorder.errors[0], TypeError)


class _Tag:
    pass


class ClassObjectAttribute:
    value = _Tag


def test_class_object_attribute_resolves_as_value_on_both_evaluators(trusted):
    sc = load(
        """
        datamodel:
          - {id: seen, expr: "None"}
        states:
          wait:
            initial: true
            transitions:
              - event: go
                target: matched
                cond: "value == value"
                on:
                  - assign: {location: seen, expr: "value"}
              - {event: go, target: unmatched}
          matched: {final: true}
          unmatched: {final: true}
        """,
        format="yaml",
        trusted=trusted,
        validate=True,
    )
    sm = sc(model=ClassObjectAttribute())
    sm.send("go", value=5)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen is _Tag


class BuiltinNamedClassAttribute:
    len = 0
    type = "vip"
    value = 3


class BuiltinNamedProperty:
    value = 3

    @property
    def len(self):
        return 0

    @property
    def type(self):
        return "vip"


class BuiltinNamedSlots:
    __slots__ = ("len", "type", "value", "state", "seen")

    def __init__(self):
        self.len = 0
        self.type = "vip"
        self.value = 3


class BuiltinNamedInstanceAttribute:
    def __init__(self):
        self.len = 0
        self.type = "vip"
        self.value = 3


BUILTIN_NON_DICT_MODELS = [
    pytest.param(kind, id=kind.__name__)
    for kind in (BuiltinNamedClassAttribute, BuiltinNamedProperty, BuiltinNamedSlots)
]


@pytest.mark.parametrize(
    "model",
    [
        *BUILTIN_NON_DICT_MODELS,
        pytest.param(BuiltinNamedInstanceAttribute, id="BuiltinNamedInstanceAttribute"),
    ],
)
@pytest.mark.parametrize("payload", [{}, {"type": "guest"}], ids=["no-payload", "with-payload"])
def test_restricted_mode_resolves_builtin_named_model_attribute(model, payload):
    sm = _run(False, expected="'vip'", expr="type", model=model, **payload)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == "vip"


def test_restricted_mode_rejects_builtin_call_syntax():
    with pytest.raises(InvalidDefinition):
        load(
            DOCUMENT.format(datamodel="", expr="len([value])", expected=1),
            format="yaml",
            trusted=False,
            validate=True,
        )


@pytest.mark.parametrize("model", BUILTIN_NON_DICT_MODELS)
def test_trusted_mode_keeps_builtins_over_non_dict_model_attributes(model):
    sm = _run(True, expected=1, expr="len([value])", model=model)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 1


@pytest.mark.parametrize("model", BUILTIN_NON_DICT_MODELS)
def test_trusted_mode_builtin_named_non_dict_attribute_falls_back_to_payload_or_builtin(model):
    sm_payload = _run(True, expected="'guest'", expr="type", model=model, type="guest")
    assert sm_payload.configuration_values == {"matched"}
    assert sm_payload.model.seen == "guest"

    sm_builtin = _run(True, expected="int", expr="type(value)", model=model)
    assert sm_builtin.configuration_values == {"matched"}
    assert sm_builtin.model.seen is int

    sm_explicit = _run(True, expected="'vip'", expr="model.type", model=model, type="guest")
    assert sm_explicit.configuration_values == {"matched"}
    assert sm_explicit.model.seen == "vip"


def test_builtin_named_instance_attribute_resolves_on_both_evaluators(trusted):
    sm = _run(
        trusted, expected="'vip'", expr="type", model=BuiltinNamedInstanceAttribute, type="guest"
    )

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == "vip"


class CatchAllGetAttr:
    def __init__(self):
        self.state = None
        self.seen = None
        self.lookups = []

    def __getattr__(self, name):
        self.lookups.append(name)
        return 3


class SlotsCatchAllGetAttr:
    __slots__ = ("state", "seen", "lookups")

    def __init__(self):
        self.state = None
        self.seen = None
        self.lookups = []

    def __getattr__(self, name):
        self.lookups.append(name)
        return 3


CATCH_ALL_MODELS = [
    pytest.param(kind, id=kind.__name__) for kind in (CatchAllGetAttr, SlotsCatchAllGetAttr)
]


@pytest.mark.parametrize("model", CATCH_ALL_MODELS)
@pytest.mark.parametrize("payload", [{}, {"value": 5}], ids=["no-payload", "with-payload"])
def test_catch_all_getattr_resolves_public_bare_name(trusted, model, payload):
    sm = _run(trusted, expected=3, model=model, **payload)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 3


@pytest.mark.parametrize("model", CATCH_ALL_MODELS)
def test_catch_all_getattr_event_data_reaches_payload(trusted, model):
    sc = load(
        DOCUMENT.format(datamodel="", expr="_event.data.value", expected=5),
        format="yaml",
        trusted=trusted,
        validate=True,
    )
    instance = model()
    sm = sc(model=instance)
    instance.lookups.clear()
    sm.send("go", value=5)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 5
    assert instance.lookups == []


@pytest.mark.parametrize("model", CATCH_ALL_MODELS)
@pytest.mark.parametrize("name", ["_secret", "__dunder__"])
def test_catch_all_getattr_never_resolves_private_or_dunder_names(trusted, model, name):
    sc = load(
        ERROR_ROUTING_DOCUMENT.format(cond=f"{name} == 3"),
        format="yaml",
        trusted=trusted,
        validate=True,
    )
    instance = model()
    recorder = _ErrorRecorder()
    sm = sc(model=instance, listeners=[recorder])
    assert name not in instance.lookups
    instance.lookups.clear()
    sm.send("go")

    assert sm.configuration_values == {"errored"}
    assert len(recorder.errors) == 1
    assert isinstance(recorder.errors[0], NameError)
    assert instance.lookups == []


@pytest.mark.parametrize("model", CATCH_ALL_MODELS)
def test_catch_all_getattr_builtin_names_in_restricted_mode(model):
    sm = _run(False, expected=3, expr="len", model=model, len=99)

    assert sm.configuration_values == {"matched"}
    assert sm.model.seen == 3


@pytest.mark.parametrize("model", CATCH_ALL_MODELS)
def test_catch_all_getattr_builtin_names_in_trusted_mode(model):
    sc_call = load(
        DOCUMENT.format(datamodel="", expr="len([value])", expected=1),
        format="yaml",
        trusted=True,
        validate=True,
    )
    instance = model()
    sm_call = sc_call(model=instance)
    instance.lookups.clear()
    sm_call.send("go")

    assert sm_call.configuration_values == {"matched"}
    assert sm_call.model.seen == 1
    assert "len" not in instance.lookups

    sc_payload = load(
        DOCUMENT.format(datamodel="", expr="len", expected=99),
        format="yaml",
        trusted=True,
        validate=True,
    )
    instance_payload = model()
    sm_payload = sc_payload(model=instance_payload)
    instance_payload.lookups.clear()
    sm_payload.send("go", len=99)

    assert sm_payload.configuration_values == {"matched"}
    assert sm_payload.model.seen == 99
    assert instance_payload.lookups == []
