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


def _bind_dict(  # noqa: C901
    parameters_tuple: tuple[Parameter, ...],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    """Map ``args`` and ``kwargs`` to ``parameters_tuple`` without raising ``TypeError``.

    Adapted from the internal ``inspect.Signature._bind``.
    """
    arguments: dict[str, Any] = {}

    parameters = iter(parameters_tuple)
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

    if kwargs and kwargs_param is not None:
        arguments[kwargs_param.name] = kwargs

    return arguments


def bind_call_with_cache(
    parameters_tuple: tuple[Parameter, ...],
    bind_cache: dict[BindCacheKey, BindTemplate],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> tuple[list[Any], dict[str, Any]]:
    """Bind ``args`` and ``kwargs`` using ``bind_cache``, without retaining a SignatureAdapter."""
    cache_key: BindCacheKey = (len(args), tuple(kwargs))
    template = bind_cache.get(cache_key)
    if template is None:
        bound = BoundArguments(
            Signature(parameters_tuple),
            _bind_dict(
                parameters_tuple,
                tuple(range(cache_key[0])),
                {name: name for name in cache_key[1]},
            ),
        )
        template = bind_cache[cache_key] = BindTemplate(bound.args, tuple(bound.kwargs))

    arg_sources, kwarg_names = template
    return (
        [args[s] if isinstance(s, int) else kwargs[s] for s in arg_sources],
        {name: kwargs[name] for name in kwarg_names},
    )


class SignatureAdapter(Signature):
    """How to call a callable: the names and kinds of its parameters.

    Default values and annotations are left out. Binding does not use them, and they may refer
    to the callable or to its class, which a cached adapter would then keep alive.
    """

    is_coroutine: bool = False
    _bind_cache: dict[BindCacheKey, BindTemplate]
    _params_tuple: tuple[Parameter, ...]
    _cached_hash: int | None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._bind_cache = {}
        self._params_tuple = tuple(self.parameters.values())
        self._cached_hash = None

    def __hash__(self) -> int:
        cached = self._cached_hash
        if cached is None:
            cached = super().__hash__()
            self._cached_hash = cached
        return cached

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
        return bind_call_with_cache(self._params_tuple, self._bind_cache, args, kwargs)

    def bind_expected(self, *args: Any, **kwargs: Any) -> BoundArguments:
        return self._bind(args, kwargs)

    def _bind(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> BoundArguments:
        return BoundArguments(self, _bind_dict(self._params_tuple, args, kwargs))
