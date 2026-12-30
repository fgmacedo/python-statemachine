from __future__ import annotations

import functools
import sys
import threading
from collections.abc import Callable
from functools import partial
from functools import partialmethod
from inspect import BoundArguments
from inspect import Parameter
from inspect import Signature
from inspect import iscoroutinefunction
from operator import attrgetter
from types import FunctionType
from types import MethodType
from types import MethodWrapperType
from typing import Any
from typing import NamedTuple
from weakref import WeakKeyDictionary

BindCacheKey = tuple[int, tuple[str, ...]]


class BindTemplate(NamedTuple):
    """Where each argument comes from, for calls with the same number of positional arguments
    and the same keywords.
    """

    call_args: tuple[int | str, ...]
    """The position or the keyword of each value to pass by position."""

    call_kwargs: tuple[str, ...]


_PARTIALMETHOD_ATTR = "__partialmethod__" if sys.version_info >= (3, 13) else "_partialmethod"

_PLACEHOLDER = getattr(functools, "Placeholder", None)
_partial_args_key: Callable[[tuple[Any, ...]], Any]
if _PLACEHOLDER is not None:  # pragma: no cover

    def _placeholder_key(args: tuple[Any, ...]) -> Any:
        return tuple(arg is _PLACEHOLDER for arg in args)

    _partial_args_key = _placeholder_key
else:  # pragma: no cover
    _partial_args_key = len


def _raw_call(kind: type):
    for cls in kind.__mro__:
        if "__call__" in cls.__dict__:
            return cls.__dict__["__call__"]
    return None


def _cache_key(method) -> "tuple[Any, Any] | None":
    """The object that defines how to call `method`, and how `method` derives from it.

    Bound methods, and most partials, are new objects on every access, so they are identified
    by their function. The first item is always compared by identity: a user-defined ``__eq__``
    could equate callables that have different signatures.

    Returns:
        ``None`` if the callable cannot be cached.
    """
    kind = type(method)
    if kind is FunctionType:
        return method, "function"

    if kind is MethodType:
        func = method.__func__
        return (func, "method") if type(func) in (FunctionType, partial) else None

    if kind is partial:
        attrs = method.__dict__
        source = (
            None
            if attrs and (len(attrs) > 1 or "__self__" not in attrs)
            else _cache_key(method.func)
        )
        if source is None:
            return method, "function"
        return source[0], (source[1], _partial_args_key(method.args), tuple(method.keywords))

    if isinstance(method, (type, partial)) or hasattr(kind, "__get__"):
        return None

    if _has_own_call_attrs(method):
        return None

    call = _raw_call(kind)
    return (call, "instance") if type(call) is FunctionType else None


def _has_own_call_attrs(method) -> bool:
    """If the object has an attribute that `inspect` reads before looking at its ``__call__``."""
    return (
        hasattr(method, "__signature__")
        or hasattr(method, "__wrapped__")
        or hasattr(method, "__defaults__")
        or hasattr(method, _PARTIALMETHOD_ATTR)
        or hasattr(method, "_is_coroutine_marker")
    )


def returns_coroutine(method) -> bool:  # noqa: C901
    """If calling `method` returns a coroutine.

    `inspect.iscoroutinefunction` answers it for functions, but not for an object whose type
    has an ``async def __call__``.
    """
    seen: set[int] | None = None
    while True:
        while type(method) in (MethodType, partial):
            method = method.__func__ if type(method) is MethodType else method.func
        if iscoroutinefunction(method):
            return True
        source = getattr(method, _PARTIALMETHOD_ATTR, None)
        if isinstance(source, partialmethod):
            next_method: Any = source.func
        elif type(method) is FunctionType:
            return False
        else:
            call = _call_method(method)
            if call is None:
                return False
            if isinstance(call, MethodWrapperType):
                if isinstance(method, partial):
                    next_method = method.func
                elif isinstance(method, type):
                    return False
                else:
                    next_method = getattr(method, "__wrapped__", None)
                    if next_method is None:
                        return False
            else:
                next_method = call
        if seen is None:
            seen = {id(method)}
        elif id(method) in seen:
            return False
        else:
            seen.add(id(method))
        method = next_method


def _call_method(obj):
    """What Python calls for ``obj()``: ``__call__`` of the type, ignoring one set on `obj`."""
    kind = type(obj)
    call = _raw_call(kind)
    getter = getattr(type(call), "__get__", None)
    return getter(call, obj, kind) if getter else call


def signature_cache(user_function):
    """Caches the adapter of each function, for as long as the function is alive."""
    cache: WeakKeyDictionary[Any, dict[Any, Any]] = WeakKeyDictionary()
    lock = threading.Lock()

    def cached_function(cls, method):
        key = _cache_key(method)
        if key is None:
            return user_function(cls, method)

        func, derivation = key
        # Hot reload tools replace the code of a function in place. A new signature behind a
        # `functools.wraps` wrapper is not noticed: the wrapper keeps its own code.
        code = (
            func.__code__ if type(func) is FunctionType else getattr(func.func, "__code__", None)
        )

        entries = cache.get(func)
        if entries is not None:
            entry = entries.get(derivation)
            if entry is not None and entry[0] is code:
                return entry[1]

        adapter = user_function(cls, method)
        with lock:
            cache.setdefault(func, {})[derivation] = (code, adapter)
        return adapter

    def clear_cache():
        with lock:
            cache.clear()

    cached_function.clear_cache = clear_cache

    return cached_function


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
    params: list[Parameter],
    di_attrs: frozenset[str],
    config_attrs: frozenset[str],
    event_data_attr: str | None,
) -> tuple[tuple[_ParamSpec, ...], tuple[_ParamSpec, ...], int, bool, bool, bool, bool]:
    pos_specs: list[_ParamSpec] = []
    kw_specs: list[_ParamSpec] = []
    var_pos_index = -1
    has_var_kw = False
    all_di_pos = True
    needs_event_data = False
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
            needs_event_data = True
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
            needs_event_data = True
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
        needs_event_data,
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
    bind_call: Callable[[tuple[Any, ...], dict[str, Any]], tuple[list[Any], dict[str, Any]]],
) -> Callable[[Callable[..., Any], Any], Any]:
    if has_var_kw:

        def _inv_varkw(fn: Callable[..., Any], ctx: Any) -> Any:
            ca, ckw = bind_call(ctx.args, ctx.build_extended_kwargs())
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
    """Pre-compiled argument binding plan for a :class:`SignatureAdapter`.

    Built once per cached signature so each bound callback instance invokes
    ``ctx_invoker(fn, ctx)`` with zero per-instance closure allocation.
    """

    __slots__ = (
        "is_noargs",
        "needs_event_data",
        "needs_configurations",
        "ctx_invoker",
        "direct_invoker",
    )

    def __init__(
        self,
        adapter: SignatureAdapter,
        di_attrs: frozenset[str],
        config_attrs: frozenset[str],
        event_data_attr: str | None,
    ) -> None:
        params = list(adapter.parameters.values())
        self.is_noargs = not params
        self.needs_event_data = False
        self.needs_configurations = False

        if not params:
            self.ctx_invoker: Callable[[Callable[..., Any], Any], Any] = _invoke_noargs
            self.direct_invoker: Callable[
                [Callable[..., Any], tuple[Any, ...], dict[str, Any]], Any
            ] = _direct_noargs
            return

        bind_call = adapter.bind_call

        def _direct_via_bind(
            fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> Any:
            ca, ckw = bind_call(args, kwargs)
            return fn(*ca, **ckw)

        self.direct_invoker = _direct_via_bind

        (
            pos_t,
            kw_t,
            var_pos_index,
            has_var_kw,
            all_di_pos,
            self.needs_event_data,
            self.needs_configurations,
        ) = _classify_parameters(params, di_attrs, config_attrs, event_data_attr)

        self.ctx_invoker = _select_ctx_invoker(
            pos_t, kw_t, var_pos_index, has_var_kw, all_di_pos, bind_call
        )


class SignatureAdapter(Signature):
    """How to call a callable: the names and kinds of its parameters.

    Default values and annotations are left out. Binding does not use them, and they may refer
    to the callable or to its class, which a cached adapter would then keep alive.
    """

    is_coroutine: bool = False
    _bind_cache: dict[BindCacheKey, BindTemplate]
    _ctx_plan_key: _ContextPlanKey | None
    _ctx_plan: CompiledContextPlan | None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._bind_cache = {}
        self._ctx_plan_key = None
        self._ctx_plan = None

    def compile_context_plan(
        self,
        di_attrs: frozenset[str],
        config_attrs: frozenset[str] = frozenset(),
        event_data_attr: str | None = None,
    ) -> CompiledContextPlan:
        key: _ContextPlanKey = (di_attrs, config_attrs, event_data_attr)
        if self._ctx_plan is not None and self._ctx_plan_key == key:
            return self._ctx_plan
        plan = CompiledContextPlan(self, di_attrs, config_attrs, event_data_attr)
        self._ctx_plan_key = key
        self._ctx_plan = plan
        return plan

    @classmethod
    @signature_cache
    def from_callable(cls, method):
        sig = Signature.from_callable(method)
        adapter = SignatureAdapter([Parameter(p.name, p.kind) for p in sig.parameters.values()])
        adapter.is_coroutine = returns_coroutine(method)
        return adapter

    def bind_call(
        self, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> tuple[list[Any], dict[str, Any]]:
        """The ``args`` and ``kwargs`` of `bind_expected`, bound only once for all the calls with
        the same number of positional arguments and the same keywords.
        """
        cache_key: BindCacheKey = (len(args), tuple(kwargs))
        template = self._bind_cache.get(cache_key)
        if template is None:
            template = self._bind_cache[cache_key] = self._bind_template(*cache_key)

        arg_sources, kwarg_names = template
        return (
            [args[s] if isinstance(s, int) else kwargs[s] for s in arg_sources],
            {name: kwargs[name] for name in kwarg_names},
        )

    def _bind_template(self, args_count: int, keywords: tuple[str, ...]) -> BindTemplate:
        """Bind the positions and the keywords themselves, to see where each one ends up."""
        bound = self._bind(tuple(range(args_count)), {name: name for name in keywords})
        return BindTemplate(bound.args, tuple(bound.kwargs))

    def bind_expected(self, *args: Any, **kwargs: Any) -> BoundArguments:
        return self._bind(args, kwargs)

    def _bind(  # noqa: C901
        self, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> BoundArguments:
        """Get a BoundArguments object, that maps the passed `args`
        and `kwargs` to the function's signature.  It avoids to raise `TypeError`
        trying to fill all the required arguments and ignoring the unknown ones.

        Adapted from the internal `inspect.Signature._bind`.
        """
        arguments: dict[str, Any] = {}

        parameters = iter(self.parameters.values())
        arg_vals = iter(enumerate(args))
        kwargs_param = None

        while True:
            try:
                index, arg_val = next(arg_vals)
            except StopIteration:
                break
            else:
                try:
                    param = next(parameters)
                except StopIteration:
                    break
                else:
                    if param.kind == Parameter.VAR_KEYWORD:
                        kwargs_param = param
                        break

                    if param.kind == Parameter.KEYWORD_ONLY:
                        break

                    if param.kind == Parameter.VAR_POSITIONAL:
                        arguments[param.name] = args[index:]
                        break

                    if param.name in kwargs and param.kind != Parameter.POSITIONAL_ONLY:
                        arguments[param.name] = kwargs.pop(param.name)
                    else:
                        arguments[param.name] = arg_val

        for param in parameters:
            if param.kind == Parameter.VAR_KEYWORD:
                kwargs_param = param
                continue

            if param.kind in (Parameter.VAR_POSITIONAL, Parameter.POSITIONAL_ONLY):
                continue

            param_name = param.name
            try:
                arg_val = kwargs.pop(param_name)
            except KeyError:
                pass
            else:
                arguments[param_name] = arg_val

        if kwargs:
            if kwargs_param is not None:
                arguments[kwargs_param.name] = kwargs  # type: ignore[assignment]

        return BoundArguments(self, arguments)  # type: ignore[arg-type]
