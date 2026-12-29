"""Evaluation strategies for statechart datamodel expressions and scripts.

An :class:`Evaluator` turns the raw expression/script strings carried by the
neutral IR (:mod:`statemachine.io.model`) into callables, deciding *how* they are
evaluated:

- :class:`RestrictedEvaluator` (secure default): compiles expressions with the
  AST-allowlist evaluator (:func:`statemachine.spec_parser.parse_expr`), which
  cannot reach builtins, dunder attributes, or arbitrary calls. ``<script>`` and
  raw-Python evaluation are rejected because they are arbitrary code.
- :class:`PythonEvaluator` (opt-in, ``trusted=True``): preserves the legacy
  behavior of evaluating expressions and scripts as arbitrary Python via
  ``eval``/``exec``.

The restricted evaluator validates the *structure* of an expression at compile
time (a violation raises :class:`~statemachine.exceptions.InvalidDefinition`),
but name resolution and value computation still happen at call time, so runtime
errors (``NameError``, ``TypeError``) keep flowing to ``error.execution`` as
before.

The evaluator is also the trust gate for external resource references: an external
``<data src>`` / ``<invoke src>`` reads a local file, so the restricted evaluator rejects
it via :meth:`ensure_external_src_allowed` (the trusted one allows it).

This module is format-neutral: it is shared by the SCXML, JSON and YAML readers.
See the :mod:`statemachine.io.scxml` package docstring and the GHSA-v4jc-pm6r-3vj8
(code execution) and GHSA-fj3w-533r-fvf6 (file disclosure) advisories for the rationale.
"""

import ast
import builtins
import html
import re
import types
from collections.abc import Callable
from collections.abc import Collection
from functools import partial
from functools import partialmethod
from inspect import iscoroutine
from inspect import ismemberdescriptor
from typing import Any
from typing import Protocol

from ..dispatcher import callable_method
from ..event import _event_data_kwargs
from ..exceptions import InvalidDefinition
from ..signature import returns_coroutine
from ..spec_parser import InState
from ..spec_parser import awaited_in_guard
from ..spec_parser import parse_expr

_SYSTEM_VARS = frozenset({"_event", "_name", "_sessionid", "_ioprocessors"})

#: Attributes that must never be exposed to or overwritten by datamodel
#: expressions (engine internals and SCXML system variables).
protected_attrs = _event_data_kwargs | _SYSTEM_VARS


_COND_REPLACEMENTS = {
    "true": "True",
    "false": "False",
    "null": "None",
    "===": "==",
    "!==": "!=",
    "&&": "and",
    "||": "or",
}
_COND_PATTERN = re.compile(r"\b(?:true|false|null)\b|===|!==|&&|\|\|")


def normalize_cond(cond: str) -> str:
    """Normalize a JavaScript-like condition to Python syntax.

    Decodes XML entities (e.g. ``&lt;``) and maps ``true``/``false``/``null`` and
    the ``===``/``!==``/``&&``/``||`` operators to their Python equivalents. This
    is primarily an SCXML (ECMAScript datamodel) concern; for Python-style
    expressions (JSON/YAML) it is effectively a no-op.
    """
    cond = html.unescape(cond)
    return _COND_PATTERN.sub(lambda match: _COND_REPLACEMENTS[match.group(0)], cond)


_MISSING: Any = object()


def _is_public_name(name: str) -> bool:
    return name not in protected_attrs and not name.startswith("_")


def _model_attr(name: str, model) -> Any:
    """Resolve a bare name off the model through the security boundary, or ``_MISSING``."""
    return getattr(model, name, _MISSING) if _is_public_name(name) else _MISSING


def _declared(name: str, obj) -> Any:
    for cls in type(obj).__mro__:
        attrs = vars(cls)
        if name in attrs:
            return attrs[name]
    return _MISSING


def _unwrap_declared(value: Any) -> Any:
    while isinstance(value, (classmethod, staticmethod, partialmethod, partial)):
        value = value.func if isinstance(value, (partialmethod, partial)) else value.__func__
    return value


def _is_callable_declaration(declared: Any) -> bool:
    if isinstance(declared, _METHOD_TYPES):
        return True
    return (
        callable(declared)
        and not isinstance(declared, type)
        and not hasattr(type(declared), "__get__")
    )


def _is_async_declared(value: Any) -> bool:
    if isinstance(value, property):
        return returns_coroutine(value.fget)
    declared = _unwrap_declared(value)
    return _is_callable_declaration(declared) and returns_coroutine(declared)


def _is_data_descriptor(value: Any) -> bool:
    vtype = type(value)
    return hasattr(vtype, "__set__") or hasattr(vtype, "__delete__")


def _instance_dict(obj) -> "dict[str, Any] | None":
    try:
        attrs: dict[str, Any] = object.__getattribute__(obj, "__dict__")
        return attrs
    except AttributeError:
        return None


_METHOD_TYPES = (
    types.FunctionType,
    types.MethodType,
    types.BuiltinFunctionType,
    types.BuiltinMethodType,
    types.MethodDescriptorType,
    types.ClassMethodDescriptorType,
    types.WrapperDescriptorType,
)


def _is_declared_method(name: str, model) -> bool:
    declared = _declared(name, model)
    return declared is not _MISSING and _is_callable_declaration(_unwrap_declared(declared))


def _is_own_method(name: str, model) -> bool:
    """Whether ``name`` is a callable declared on ``type(model)``, not shadowed on ``model``."""
    instance_attrs = _instance_dict(model)
    if instance_attrs is not None and name in instance_attrs:
        return False
    return _is_declared_method(name, model)


def _is_async_attr(name: str, obj) -> bool:
    """Whether ``obj.<name>`` is async, without executing property getters."""
    value = _declared(name, obj)
    instance_attrs = _instance_dict(obj)
    if instance_attrs is not None and name in instance_attrs:
        if value is _MISSING or not _is_data_descriptor(value):
            return False
    if ismemberdescriptor(value):
        try:
            value.__get__(obj, type(obj))
        except AttributeError:
            value = _MISSING
        else:
            return False
    if value is _MISSING:
        try:
            value = getattr(obj, name, _MISSING)
        except Exception:
            return False
        if iscoroutine(value):
            value.close()
            return True
        return False
    return _is_async_declared(value)


def _kwarg(name: str, kwargs: dict) -> Any:
    if (name in _SYSTEM_VARS or _is_public_name(name)) and name in kwargs:
        return kwargs[name]
    raise NameError(f"name '{name}' is not defined")


def variable_hook(name: str) -> Callable:
    """Resolve a datamodel name at call time.

    Looks the name up as a (non-protected, non-private) attribute of ``machine.model``
    first, so the datamodel shadows an event keyword argument of the same name (the payload
    stays reachable as ``_event.data.<name>``). It then falls back to the call kwargs, which
    carry the SCXML system variables (``_event``, ``_name``) and the event payload. Names in
    :data:`~statemachine.event._event_data_kwargs` (``machine``, ``model``, ``event``,
    ``transition``, ...) are the live engine-capability objects; they are **withheld** from
    the kwargs lookup so an untrusted expression cannot obtain the engine and pivot through
    it onto shared classes (GHSA-v3qq-3xvg-m77g). The ``_``-prefixed system variables are not
    engine objects and stay resolvable.
    """

    def resolver(*args, **kwargs):
        value = _model_attr(name, kwargs["machine"].model)
        return _kwarg(name, kwargs) if value is _MISSING else value

    resolver.__name__ = name
    return resolver


def cond_variable_hook(name: str) -> Callable:
    """Resolve a name inside a guard, following the Python guard dialect.

    Same lookup as :func:`variable_hook`, but a referenced **method** is *called*
    (with dependency injection), while a property or plain attribute is *read*.
    This keeps native ``cond``/``unless`` at parity with class-defined guards (see
    ``docs/guards.md``): a name can be a property, an attribute or a method.
    """

    def resolver(*args, **kwargs):
        model = kwargs["machine"].model
        value = _model_attr(name, model)
        if value is _MISSING:
            return _kwarg(name, kwargs)
        if callable(value) and not isinstance(value, type):
            if not _is_own_method(name, model):
                raise TypeError(f"'{name}' is not a method of the model class")
            return callable_method(value)(*args, **kwargs)
        return value

    resolver.__name__ = name
    return resolver


class _TrustedNamespace(dict):
    """``eval`` locals that resolve a bare name the way the restricted evaluator does.

    The model shadows the call kwargs. Instance attributes in ``__dict__`` resolve as
    before; any other attribute (property, class attribute, slot, ``__getattr__``)
    resolves through the same boundary as :func:`_model_attr`, unless it is named like a
    builtin or declared as a method on the model class. Methods are left out because the
    restricted guard dialect calls a bare method name, which ``eval`` cannot reproduce per
    name.
    """

    def __init__(self, model, kwargs: dict, **overrides):
        super().__init__(kwargs)
        self.update(overrides)
        self._model = model
        self._overrides = overrides

    def __getitem__(self, name: str) -> Any:
        if name not in self._overrides and name not in protected_attrs:
            instance_attrs = _instance_dict(self._model)
            if instance_attrs is not None and name in instance_attrs:
                return instance_attrs[name]
            if name not in builtins.__dict__:
                value = _model_attr(name, self._model)
                if value is not _MISSING and not (
                    callable(value)
                    and not isinstance(value, type)
                    and _is_declared_method(name, self._model)
                ):
                    return value
        return super().__getitem__(name)


def _eval(expr: str, **kwargs) -> Any:
    """Evaluate an expression as arbitrary Python (``trusted=True`` path only).

    .. warning::

        Calls the built-in :func:`eval` with no sandboxing. Only reachable when
        the document is loaded with ``trusted=True``.
    """
    if "machine" in kwargs:
        machine = kwargs["machine"]
        return eval(expr, {}, _TrustedNamespace(machine.model, kwargs, In=InState(machine)))
    return eval(expr, {}, kwargs)


class Evaluator(Protocol):
    """Port: turns expression/script strings into callables.

    This is the contract consumers (the processors, action compilers) depend on. They
    never name a concrete implementation; wiring goes through :func:`evaluator_for`.
    """

    def compile_value(self, expr: str) -> Callable:  # pragma: no cover - structural Protocol
        """Compile a value expression (``<assign>``, ``<send>``, ``<data>``, ...)."""
        ...

    def compile_bool(self, expr: str) -> Callable:  # pragma: no cover - structural Protocol
        """Compile a boolean expression (e.g. an ``<if>`` condition)."""
        ...

    def compile_guard(  # pragma: no cover - structural Protocol
        self, expr: str, datamodel_names: "Collection[str]" = ()
    ) -> Callable:
        """Compile a transition guard (``cond``/``unless``)."""
        ...

    def compile_script(self, content: str) -> Callable:  # pragma: no cover - structural Protocol
        """Compile a ``<script>`` body into a callable side effect."""
        ...

    def eval_literal(self, content: str) -> Any:  # pragma: no cover - structural Protocol
        """Evaluate inline ``<content>`` as a literal, falling back to the raw string."""
        ...

    def ensure_external_src_allowed(  # pragma: no cover - structural Protocol
        self, descriptor: str
    ) -> None:
        """Guard external resource references (``<data src>`` / ``<invoke src>``).

        Reading a local file named by an untrusted document is a confidentiality risk, so
        it is gated on the trust level just like ``<script>``. ``descriptor`` names the
        offending element for the error message.
        """
        ...

    def ensure_callback_ref_allowed(  # pragma: no cover - structural Protocol
        self, ref: str
    ) -> None:
        """Guard named callback references in declarative documents."""
        ...


class RestrictedEvaluator:
    """Secure default: AST-allowlist evaluation, no ``eval``/``exec``.

    ``<script>`` and any expression outside the supported subset (method calls,
    dunder attribute access, lambdas, comprehensions, ...) are rejected at
    compile time with :class:`~statemachine.exceptions.InvalidDefinition`.
    """

    def compile_value(self, expr: str) -> Callable:
        return self._compile(expr, variable_hook)

    def compile_bool(self, expr: str) -> Callable:
        value_fn = self._compile(normalize_cond(expr), cond_variable_hook)

        def cond(*args, **kwargs):
            return bool(value_fn(*args, **kwargs))

        return cond

    def compile_guard(self, expr: str, datamodel_names: "Collection[str]" = ()) -> Callable:
        names: set[str] = set()

        def hook(name: str) -> Callable:
            names.add(name)
            return cond_variable_hook(name)

        value_fn = self._compile(normalize_cond(expr), hook, await_parts=True)
        model_names = {name for name in names.difference(datamodel_names) if _is_public_name(name)}

        def cond(*args, **kwargs):
            result = value_fn(*args, **kwargs)
            return result if awaited_in_guard(result) else bool(result)

        if model_names:

            def is_async_for(model, checked: set[str]) -> bool:
                for name in model_names:
                    if name in checked:
                        continue
                    if _is_async_attr(name, model):
                        return True
                    checked.add(name)
                return False

            cond.is_async_for = is_async_for  # type: ignore[attr-defined]
        return cond

    def compile_script(self, content: str) -> Callable:
        raise InvalidDefinition(
            "<script> executes arbitrary code and is disabled by default. Pass "
            "trusted=True to enable it, and only for trusted sources."
        )

    def eval_literal(self, content: str) -> Any:
        try:
            return ast.literal_eval(content)
        except (ValueError, SyntaxError):
            return content

    def ensure_external_src_allowed(self, descriptor: str) -> None:
        raise InvalidDefinition(
            f"{descriptor} loads a local file and is disabled by default. Pass "
            "trusted=True to enable it, and only for trusted sources."
        )

    def ensure_callback_ref_allowed(self, ref: str) -> None:
        if ref.startswith("_"):
            raise InvalidDefinition(
                f"Private callback reference {ref!r} is not allowed by the restricted "
                "datamodel. Pass trusted=True to enable it, and only for trusted sources."
            )

    @staticmethod
    def _compile(expr: str, hook: Callable, await_parts: bool = False) -> Callable:
        try:
            return parse_expr(expr, hook, await_parts=await_parts)
        except (ValueError, SyntaxError) as exc:
            raise InvalidDefinition(
                f"Expression {expr!r} is not allowed by the restricted "
                f"datamodel ({exc}). Pass trusted=True to evaluate it as "
                f"Python, and only for trusted sources."
            ) from exc


class PythonEvaluator:
    """Opt-in (``trusted=True``): evaluate expressions and scripts as Python.

    Preserves the legacy ``eval``/``exec`` behavior, including error timing
    (syntax/name errors surface at call time and become ``error.execution``).
    """

    def compile_value(self, expr: str) -> Callable:
        def value(*args, **kwargs):
            return _eval(expr, **kwargs)

        return value

    def compile_bool(self, expr: str) -> Callable:
        # Intentionally uses ``eval`` (not ``parse_expr``): the whole point of the
        # trusted evaluator is to accept guards the restricted AST allowlist rejects —
        # method/function calls, builtins, etc. (e.g. SCXML conformance conds like
        # ``_event.data.get('x') == 1`` or ``hasattr(_event, 'name')``). Routing this
        # through ``parse_expr`` would make trusted mode no more capable than the
        # restricted one for guards and would break those documents.
        normalized = normalize_cond(expr)

        def cond(*args, **kwargs):
            return _eval(normalized, **kwargs)

        return cond

    def compile_guard(self, expr: str, datamodel_names: "Collection[str]" = ()) -> Callable:
        return self.compile_bool(expr)

    def compile_script(self, content: str) -> Callable:
        def script(*args, **kwargs):
            machine = kwargs["machine"]
            local_vars = {**machine.model.__dict__}
            exec(content, {}, local_vars)
            for var_name, value in local_vars.items():
                setattr(machine.model, var_name, value)

        return script

    def eval_literal(self, content: str) -> Any:
        try:
            return eval(content, {}, {})
        except (NameError, SyntaxError, TypeError):
            return content

    def ensure_external_src_allowed(self, descriptor: str) -> None:
        return None

    def ensure_callback_ref_allowed(self, ref: str) -> None:
        return None


def evaluator_for(trusted: bool = False) -> Evaluator:
    """Return the evaluation strategy for the given trust level (the wiring point).

    This is the single place that maps the public ``trusted`` flag to a concrete
    adapter, so no other module needs to import :class:`RestrictedEvaluator` or
    :class:`PythonEvaluator`. The default (``trusted=False``) is the secure restricted
    evaluator, so callers that omit the argument get the safe behaviour.
    """
    return PythonEvaluator() if trusted else RestrictedEvaluator()
