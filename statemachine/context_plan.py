"""Signature-compiled ``DispatchContext`` callers for callback dependency injection.

Compiles a :class:`~statemachine.signature.SignatureAdapter` once per parameter-set into a
specialized callable ``ctx_invoker(fn, ctx)`` that reads engine attributes (``state``,
``source``, ``target``, ``event``, ``model``, ``machine``, ``event_data``, configurations)
and caller payload (``args``, ``kwargs``) from :class:`~statemachine.event_data.DispatchContext`
without constructing per-phase ``EventData`` or ``extended_kwargs`` dictionaries.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from inspect import Parameter
from operator import attrgetter
from typing import Any
from weakref import WeakKeyDictionary

from .event_data import BASE_DI_ATTRS
from .event_data import CONFIG_DI_ATTRS
from .signature import BindCacheKey
from .signature import BindTemplate
from .signature import SignatureAdapter
from .signature import bind_call_with_cache

_P_POS_ONLY = 0
_P_USER = 1
_P_DI_ATTR = 2
_P_DI_EVENT_DATA = 3
_P_DI_CONFIG = 4

_MISSING: Any = object()
_ParamSpec = tuple[int, str, Any]
_ContextPlanKey = tuple[tuple[Parameter, ...], frozenset[str], frozenset[str], str | None]


def _invoke_noargs(fn: Callable[..., Any], _ctx: Any) -> Any:
    """Invoke a zero-parameter callback ignoring ``DispatchContext``."""
    return fn()


def _direct_noargs(fn: Callable[..., Any], _args: tuple[Any, ...], _kwargs: dict[str, Any]) -> Any:
    """Invoke a zero-parameter callback ignoring positional and keyword arguments."""
    return fn()


def _build_two_user_params_invoker(
    name_0: str, name_1: str
) -> Callable[[Callable[..., Any], Any], Any]:
    """Build an invoker for ``fn(user_0, user_1)`` resolving from ``kwargs`` then ``args``.

    Preserves Python default values when either argument is omitted by the event caller.
    """

    def _invoke_two_user_params(fn: Callable[..., Any], ctx: Any) -> Any:
        kw = ctx.kwargs
        args = ctx.args
        n_args = len(args)
        has_0 = True
        if name_0 in kw:
            val_0 = kw[name_0]
        elif n_args > 0:
            val_0 = args[0]
        else:
            has_0 = False
        has_1 = True
        if name_1 in kw:
            val_1 = kw[name_1]
        elif n_args > 1:
            val_1 = args[1]
        else:
            has_1 = False
        if has_0:
            return fn(val_0, val_1) if has_1 else fn(val_0)
        if has_1:
            return fn(**{name_1: val_1})
        return fn()

    return _invoke_two_user_params


def _build_user_and_di_invoker(
    user_name: str, di_name: str, di_getter: Any
) -> Callable[[Callable[..., Any], Any], Any]:
    """Build an invoker for ``fn(user_0, di_1)`` where ``di_1`` is injected from ``ctx``."""

    def _invoke_user_and_di(fn: Callable[..., Any], ctx: Any) -> Any:
        kw = ctx.kwargs
        if user_name in kw:
            return fn(kw[user_name], di_getter(ctx))
        args = ctx.args
        if args:
            return fn(args[0], di_getter(ctx))
        return fn(**{di_name: di_getter(ctx)})

    return _invoke_user_and_di


def _build_di_and_user_invoker(
    di_getter: Any, user_name: str
) -> Callable[[Callable[..., Any], Any], Any]:
    """Build an invoker for ``fn(di_0, user_1)`` resolving ``user_1`` from ``kwargs``/``args``."""

    def _invoke_di_and_user(fn: Callable[..., Any], ctx: Any) -> Any:
        kw = ctx.kwargs
        if user_name in kw:
            return fn(di_getter(ctx), kw[user_name])
        args = ctx.args
        if len(args) > 1:
            return fn(di_getter(ctx), args[1])
        return fn(di_getter(ctx))

    return _invoke_di_and_user


def _build_two_param_invoker(
    param_0: _ParamSpec, param_1: _ParamSpec
) -> Callable[[Callable[..., Any], Any], Any]:
    """Select a specialized two-parameter invoker for user/DI positional pairs."""
    code_0, name_0, getter_0 = param_0
    code_1, name_1, getter_1 = param_1
    if code_0 == _P_USER and code_1 == _P_USER:
        return _build_two_user_params_invoker(name_0, name_1)
    if code_0 == _P_USER and code_1 == _P_DI_ATTR:
        return _build_user_and_di_invoker(name_0, name_1, getter_1)
    return _build_di_and_user_invoker(getter_0, name_1)


def _resolve_positional_spec(
    spec: _ParamSpec,
    index: int,
    ctx: Any,
    args: tuple[Any, ...],
    n_args: int,
    kw: dict[str, Any],
) -> Any:
    """Resolve one positional spec from ``ctx``, ``kw``, or ``args[index]`` (else ``_MISSING``)."""
    code, name, getter = spec
    if code == _P_DI_ATTR:
        return getter(ctx)
    if code == _P_USER:
        if name in kw:
            return kw[name]
        return args[index] if index < n_args else _MISSING
    if code == _P_POS_ONLY:
        return args[index] if index < n_args else _MISSING
    if code == _P_DI_EVENT_DATA:
        return ctx.get_event_data()
    if ctx.has_configs:
        return getter(ctx)
    if name in kw:
        return kw[name]
    return args[index] if index < n_args else _MISSING


def _resolve_kwonly_spec(spec: _ParamSpec, ctx: Any, kw: dict[str, Any]) -> Any:
    """Resolve one keyword-only parameter from ``ctx`` or ``kw`` (else ``_MISSING``)."""
    code, name, getter = spec
    if code == _P_DI_ATTR:
        return getter(ctx)
    if code == _P_USER:
        return kw[name] if name in kw else _MISSING
    if code == _P_DI_EVENT_DATA:
        return ctx.get_event_data()
    if ctx.has_configs:
        return getter(ctx)
    return kw[name] if name in kw else _MISSING


def _put_kwarg(call_kwargs: dict[str, Any] | None, name: str, val: Any) -> dict[str, Any]:
    """Insert ``name=val`` into lazily allocated ``call_kwargs``."""
    if call_kwargs is None:
        return {name: val}
    call_kwargs[name] = val
    return call_kwargs


def _build_general_param_invoker(
    pos_specs: tuple[_ParamSpec, ...],
    kw_specs: tuple[_ParamSpec, ...],
    var_pos_index: int,
) -> Callable[[Callable[..., Any], Any], Any]:
    """Build an invoker for mixed DI, user, defaulted, ``*args``, and keyword-only signatures.

    Once an optional positional parameter is omitted (``gap=True``), subsequent resolved
    positional parameters are passed by keyword so earlier default values stay intact.
    """
    n_pos = len(pos_specs)

    def _invoke_params(fn: Callable[..., Any], ctx: Any) -> Any:
        args = ctx.args
        kw = ctx.kwargs
        n_args = len(args)
        call_args: list[Any] = []
        call_kwargs: dict[str, Any] | None = None
        gap = False

        for index, spec in enumerate(pos_specs):
            val = _resolve_positional_spec(spec, index, ctx, args, n_args, kw)
            if val is _MISSING:
                gap = True
            elif gap:
                call_kwargs = _put_kwarg(call_kwargs, spec[1], val)
            else:
                call_args.append(val)

        if var_pos_index >= 0 and not gap and n_args > var_pos_index:
            call_args.extend(args[var_pos_index:])

        if kw_specs:
            # Matches SignatureAdapter._bind where an excess positional arg consumes the first
            # keyword-only parameter when there is no *args.
            kw_slice = kw_specs[1:] if (var_pos_index < 0 and n_args > n_pos) else kw_specs
            for spec in kw_slice:
                val = _resolve_kwonly_spec(spec, ctx, kw)
                if val is not _MISSING:
                    call_kwargs = _put_kwarg(call_kwargs, spec[1], val)

        return fn(*call_args) if call_kwargs is None else fn(*call_args, **call_kwargs)

    return _invoke_params


def _classify_named_param(
    name: str,
    di_attrs: frozenset[str],
    config_attrs: frozenset[str],
    event_data_attr: str | None,
) -> tuple[_ParamSpec, bool, bool]:
    """Classify a named parameter into ``(spec, is_base_di, needs_configurations)``."""
    if name in di_attrs:
        return (_P_DI_ATTR, name, attrgetter(name)), True, False
    if event_data_attr is not None and name == event_data_attr:
        return (_P_DI_EVENT_DATA, name, None), False, False
    if name in config_attrs:
        return (_P_DI_CONFIG, name, attrgetter(name)), False, True
    return (_P_USER, name, None), False, False


def _classify_parameters(
    params: tuple[Parameter, ...],
    di_attrs: frozenset[str],
    config_attrs: frozenset[str],
    event_data_attr: str | None,
) -> tuple[tuple[_ParamSpec, ...], tuple[_ParamSpec, ...], int, bool, bool, bool]:
    """Partition ``params`` into positional/keyword specs and dispatch capability flags."""
    pos_specs: list[_ParamSpec] = []
    kw_specs: list[_ParamSpec] = []
    var_pos_index = -1
    has_var_kw = False
    all_di_pos = True
    needs_configurations = False

    for param in params:
        kind = param.kind
        name = param.name
        if kind == Parameter.VAR_POSITIONAL:
            var_pos_index = len(pos_specs)
            all_di_pos = False
        elif kind == Parameter.VAR_KEYWORD:
            has_var_kw = True
            needs_configurations = True
            all_di_pos = False
        elif kind == Parameter.POSITIONAL_ONLY:
            pos_specs.append((_P_POS_ONLY, name, None))
            all_di_pos = False
        else:
            spec, is_base_di, needs_cfg = _classify_named_param(
                name, di_attrs, config_attrs, event_data_attr
            )
            needs_configurations = needs_configurations or needs_cfg
            if kind == Parameter.KEYWORD_ONLY:
                kw_specs.append(spec)
                all_di_pos = False
            else:
                pos_specs.append(spec)
                all_di_pos = all_di_pos and is_base_di

    return (
        tuple(pos_specs),
        tuple(kw_specs),
        var_pos_index,
        has_var_kw,
        all_di_pos,
        needs_configurations,
    )


def _build_di_only_invoker(
    pos_t: tuple[_ParamSpec, ...],
) -> Callable[[Callable[..., Any], Any], Any]:
    """Build an invoker for callbacks whose parameters are all base DI attributes on ``ctx``."""
    names = tuple(name for _, name, _ in pos_t)
    if len(names) == 1:
        getter_one = attrgetter(names[0])

        def _invoke_one_di(fn: Callable[..., Any], ctx: Any) -> Any:
            return fn(getter_one(ctx))

        return _invoke_one_di
    getter_many = attrgetter(*names)

    def _invoke_many_di(fn: Callable[..., Any], ctx: Any) -> Any:
        return fn(*getter_many(ctx))

    return _invoke_many_di


def _build_one_user_param_invoker(user_name: str) -> Callable[[Callable[..., Any], Any], Any]:
    """Build an invoker for ``fn(user_0)`` resolving from ``kwargs[user_0]`` or ``args[0]``."""

    def _invoke_one_user_param(fn: Callable[..., Any], ctx: Any) -> Any:
        kw = ctx.kwargs
        if user_name in kw:
            return fn(kw[user_name])
        args = ctx.args
        if args:
            return fn(args[0])
        return fn()

    return _invoke_one_user_param


def _select_ctx_invoker(
    pos_t: tuple[_ParamSpec, ...],
    kw_t: tuple[_ParamSpec, ...],
    var_pos_index: int,
    has_var_kw: bool,
    all_di_pos: bool,
    params_tuple: tuple[Parameter, ...],
    bind_cache: dict[BindCacheKey, BindTemplate],
) -> Callable[[Callable[..., Any], Any], Any]:
    """Pick the fastest ``(fn, ctx) -> result`` invoker matching the classified signature."""
    if has_var_kw:

        def _invoke_with_varkw(fn: Callable[..., Any], ctx: Any) -> Any:
            ca, ckw = bind_call_with_cache(
                params_tuple, bind_cache, ctx.args, ctx.build_extended_kwargs()
            )
            return fn(*ca, **ckw)

        return _invoke_with_varkw

    if var_pos_index >= 0:
        return _build_general_param_invoker(pos_t, kw_t, var_pos_index)

    if all_di_pos:
        return _build_di_only_invoker(pos_t)

    if len(pos_t) == 1 and not kw_t and pos_t[0][0] == _P_USER:
        return _build_one_user_param_invoker(pos_t[0][1])

    if (
        len(pos_t) == 2
        and not kw_t
        and pos_t[0][0] in (_P_USER, _P_DI_ATTR)
        and pos_t[1][0] in (_P_USER, _P_DI_ATTR)
    ):
        return _build_two_param_invoker(pos_t[0], pos_t[1])

    return _build_general_param_invoker(pos_t, kw_t, -1)


class CompiledContextPlan:
    """Pre-compiled ``DispatchContext`` argument binding plan for a :class:`SignatureAdapter`."""

    __slots__ = (
        "is_noargs",
        "needs_configurations",
        "ctx_invoker",
        "direct_invoker",
        "__weakref__",
    )

    def __init__(
        self,
        adapter: SignatureAdapter,
        di_attrs: frozenset[str],
        config_attrs: frozenset[str],
        event_data_attr: str | None,
    ) -> None:
        params_tuple = adapter._params_tuple
        self.is_noargs = not params_tuple
        self.needs_configurations = False

        if not params_tuple:
            self.ctx_invoker: Callable[[Callable[..., Any], Any], Any] = _invoke_noargs
            self.direct_invoker: Callable[
                [Callable[..., Any], tuple[Any, ...], dict[str, Any]], Any
            ] = _direct_noargs
            return

        bind_cache = adapter._bind_cache

        def _direct_via_bind(
            fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> Any:
            ca, ckw = bind_call_with_cache(params_tuple, bind_cache, args, kwargs)
            return fn(*ca, **ckw)

        self.direct_invoker = _direct_via_bind

        (
            pos_t,
            kw_t,
            var_pos_index,
            has_var_kw,
            all_di_pos,
            self.needs_configurations,
        ) = _classify_parameters(params_tuple, di_attrs, config_attrs, event_data_attr)

        self.ctx_invoker = _select_ctx_invoker(
            pos_t, kw_t, var_pos_index, has_var_kw, all_di_pos, params_tuple, bind_cache
        )


_PLAN_CACHE: WeakKeyDictionary[SignatureAdapter, dict[_ContextPlanKey, CompiledContextPlan]] = (
    WeakKeyDictionary()
)
_PLAN_CACHE_LOCK = threading.Lock()


def compile_context_plan(
    adapter: SignatureAdapter,
    di_attrs: frozenset[str] = BASE_DI_ATTRS,
    config_attrs: frozenset[str] = CONFIG_DI_ATTRS,
    event_data_attr: str | None = "event_data",
) -> CompiledContextPlan:
    """Return a cached :class:`CompiledContextPlan` for ``adapter`` and the given DI attributes."""
    key: _ContextPlanKey = (adapter._params_tuple, di_attrs, config_attrs, event_data_attr)
    entries = _PLAN_CACHE.get(adapter)
    if entries is not None:
        plan = entries.get(key)
        if plan is not None:
            return plan
    plan = CompiledContextPlan(adapter, di_attrs, config_attrs, event_data_attr)
    with _PLAN_CACHE_LOCK:
        _PLAN_CACHE.setdefault(adapter, {})[key] = plan
    return plan
