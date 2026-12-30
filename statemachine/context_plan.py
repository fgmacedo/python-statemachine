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

_ParamSpec = tuple[int, str, Any]
_ContextPlanKey = tuple[frozenset[str], frozenset[str], str | None]


def _invoke_noargs(fn: Callable[..., Any], _ctx: Any) -> Any:
    return fn()


def _direct_noargs(fn: Callable[..., Any], _args: tuple[Any, ...], _kwargs: dict[str, Any]) -> Any:
    return fn()


def _build_uu_invoker(n0: str, n1: str) -> Callable[[Callable[..., Any], Any], Any]:
    def _inv_uu(fn: Callable[..., Any], ctx: Any) -> Any:
        kw = ctx.kwargs
        args = ctx.args
        n_args = len(args)
        has0 = True
        if n0 in kw:
            v0 = kw[n0]
        elif n_args > 0:
            v0 = args[0]
        else:
            has0 = False
        has1 = True
        if n1 in kw:
            v1 = kw[n1]
        elif n_args > 1:
            v1 = args[1]
        else:
            has1 = False
        if has0:
            return fn(v0, v1) if has1 else fn(v0)
        if has1:
            return fn(**{n1: v1})
        return fn()

    return _inv_uu


def _build_ud_invoker(n0: str, n1: str, g1: Any) -> Callable[[Callable[..., Any], Any], Any]:
    def _inv_ud(fn: Callable[..., Any], ctx: Any) -> Any:
        kw = ctx.kwargs
        if n0 in kw:
            return fn(kw[n0], g1(ctx))
        args = ctx.args
        if args:
            return fn(args[0], g1(ctx))
        return fn(**{n1: g1(ctx)})

    return _inv_ud


def _build_du_invoker(g0: Any, n1: str) -> Callable[[Callable[..., Any], Any], Any]:
    def _inv_du(fn: Callable[..., Any], ctx: Any) -> Any:
        kw = ctx.kwargs
        if n1 in kw:
            return fn(g0(ctx), kw[n1])
        args = ctx.args
        if len(args) > 1:
            return fn(g0(ctx), args[1])
        return fn(g0(ctx))

    return _inv_du


def _build_pair_invoker(
    p0: _ParamSpec, p1: _ParamSpec
) -> Callable[[Callable[..., Any], Any], Any]:
    c0, n0, g0 = p0
    c1, n1, g1 = p1
    if c0 == _P_USER and c1 == _P_USER:
        return _build_uu_invoker(n0, n1)
    if c0 == _P_USER and c1 == _P_DI_ATTR:
        return _build_ud_invoker(n0, n1, g1)
    return _build_du_invoker(g0, n1)


def _build_param_invoker(  # noqa: C901
    pos_specs: tuple[_ParamSpec, ...],
    kw_specs: tuple[_ParamSpec, ...],
    var_pos_index: int,
) -> Callable[[Callable[..., Any], Any], Any]:
    n_pos = len(pos_specs)

    def _inv_params(fn: Callable[..., Any], ctx: Any) -> Any:  # noqa: C901
        args = ctx.args
        kw = ctx.kwargs
        n_args = len(args)
        call_args: list[Any] = []
        call_kwargs: dict[str, Any] | None = None
        gap = False
        for i, (code, name, getter) in enumerate(pos_specs):
            if code == _P_DI_ATTR:
                val = getter(ctx)
            elif code == _P_USER:
                if name in kw:
                    val = kw[name]
                elif i < n_args:
                    val = args[i]
                else:
                    gap = True
                    continue
            elif code == _P_POS_ONLY:
                if i < n_args:
                    val = args[i]
                else:
                    gap = True
                    continue
            elif code == _P_DI_EVENT_DATA:
                val = ctx.get_event_data()
            else:
                if ctx.has_configs:
                    val = getter(ctx)
                elif name in kw:
                    val = kw[name]
                elif i < n_args:
                    val = args[i]
                else:
                    gap = True
                    continue
            if gap:
                if call_kwargs is None:
                    call_kwargs = {name: val}
                else:
                    call_kwargs[name] = val
            else:
                call_args.append(val)

        if var_pos_index >= 0 and not gap and n_args > var_pos_index:
            call_args.extend(args[var_pos_index:])

        if kw_specs:
            # Matches SignatureAdapter._bind where an excess positional arg consumes the first
            # keyword-only parameter when there is no *args.
            kw_slice = kw_specs[1:] if (var_pos_index < 0 and n_args > n_pos) else kw_specs
            for code, name, getter in kw_slice:
                if code == _P_DI_ATTR:
                    val = getter(ctx)
                elif code == _P_USER:
                    if name in kw:
                        val = kw[name]
                    else:
                        continue
                elif code == _P_DI_EVENT_DATA:
                    val = ctx.get_event_data()
                else:
                    if ctx.has_configs:
                        val = getter(ctx)
                    elif name in kw:
                        val = kw[name]
                    else:
                        continue
                if call_kwargs is None:
                    call_kwargs = {name: val}
                else:
                    call_kwargs[name] = val

        if call_kwargs is None:
            return fn(*call_args)
        return fn(*call_args, **call_kwargs)

    return _inv_params


def _classify_parameters(
    params: tuple[Parameter, ...],
    di_attrs: frozenset[str],
    config_attrs: frozenset[str],
    event_data_attr: str | None,
) -> tuple[tuple[_ParamSpec, ...], tuple[_ParamSpec, ...], int, bool, bool, bool]:
    pos_specs: list[_ParamSpec] = []
    kw_specs: list[_ParamSpec] = []
    var_pos_index = -1
    has_var_kw = False
    all_di_pos = True
    needs_configurations = False

    for p in params:
        kind = p.kind
        name = p.name
        if kind == Parameter.VAR_POSITIONAL:
            var_pos_index = len(pos_specs)
            all_di_pos = False
            continue
        if kind == Parameter.VAR_KEYWORD:
            has_var_kw = True
            needs_configurations = True
            all_di_pos = False
            continue
        if kind == Parameter.POSITIONAL_ONLY:
            pos_specs.append((_P_POS_ONLY, name, None))
            all_di_pos = False
            continue

        if name in di_attrs:
            spec: _ParamSpec = (_P_DI_ATTR, name, attrgetter(name))
        elif event_data_attr is not None and name == event_data_attr:
            spec = (_P_DI_EVENT_DATA, name, None)
            all_di_pos = False
        elif name in config_attrs:
            needs_configurations = True
            spec = (_P_DI_CONFIG, name, attrgetter(name))
            all_di_pos = False
        else:
            spec = (_P_USER, name, None)
            all_di_pos = False

        if kind == Parameter.KEYWORD_ONLY:
            kw_specs.append(spec)
            all_di_pos = False
        else:
            pos_specs.append(spec)

    return (
        tuple(pos_specs),
        tuple(kw_specs),
        var_pos_index,
        has_var_kw,
        all_di_pos,
        needs_configurations,
    )


def _build_di_invoker(pos_t: tuple[_ParamSpec, ...]) -> Callable[[Callable[..., Any], Any], Any]:
    names = tuple(name for _, name, _ in pos_t)
    if len(names) == 1:
        getter_one = attrgetter(names[0])

        def _inv_di1(fn: Callable[..., Any], ctx: Any) -> Any:
            return fn(getter_one(ctx))

        return _inv_di1
    getter_many = attrgetter(*names)

    def _inv_din(fn: Callable[..., Any], ctx: Any) -> Any:
        return fn(*getter_many(ctx))

    return _inv_din


def _build_single_user_invoker(u_name: str) -> Callable[[Callable[..., Any], Any], Any]:
    def _inv_u1(fn: Callable[..., Any], ctx: Any) -> Any:
        kw = ctx.kwargs
        if u_name in kw:
            return fn(kw[u_name])
        args = ctx.args
        if args:
            return fn(args[0])
        return fn()

    return _inv_u1


def _select_ctx_invoker(
    pos_t: tuple[_ParamSpec, ...],
    kw_t: tuple[_ParamSpec, ...],
    var_pos_index: int,
    has_var_kw: bool,
    all_di_pos: bool,
    params_tuple: tuple[Parameter, ...],
    bind_cache: dict[BindCacheKey, BindTemplate],
) -> Callable[[Callable[..., Any], Any], Any]:
    if has_var_kw:

        def _inv_varkw(fn: Callable[..., Any], ctx: Any) -> Any:
            ca, ckw = bind_call_with_cache(
                params_tuple, bind_cache, ctx.args, ctx.build_extended_kwargs()
            )
            return fn(*ca, **ckw)

        return _inv_varkw

    if var_pos_index >= 0:
        return _build_param_invoker(pos_t, kw_t, var_pos_index)

    if all_di_pos:
        return _build_di_invoker(pos_t)

    if len(pos_t) == 1 and not kw_t and pos_t[0][0] == _P_USER:
        return _build_single_user_invoker(pos_t[0][1])

    if (
        len(pos_t) == 2
        and not kw_t
        and pos_t[0][0] in (_P_USER, _P_DI_ATTR)
        and pos_t[1][0] in (_P_USER, _P_DI_ATTR)
    ):
        return _build_pair_invoker(pos_t[0], pos_t[1])

    return _build_param_invoker(pos_t, kw_t, -1)


class CompiledContextPlan:
    """Pre-compiled DispatchContext argument binding plan for a :class:`SignatureAdapter`."""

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
    key: _ContextPlanKey = (di_attrs, config_attrs, event_data_attr)
    entries = _PLAN_CACHE.get(adapter)
    if entries is not None:
        plan = entries.get(key)
        if plan is not None:
            return plan
    plan = CompiledContextPlan(adapter, di_attrs, config_attrs, event_data_attr)
    with _PLAN_CACHE_LOCK:
        _PLAN_CACHE.setdefault(adapter, {})[key] = plan
    return plan
