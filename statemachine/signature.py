from __future__ import annotations

import functools
import sys
import threading
from collections.abc import Callable
from collections.abc import Sequence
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

    from_args: tuple[tuple[str, int], ...]
    """Parameter name and position of its value."""

    from_kwargs: tuple[str, ...]

    var_positional: tuple[str, int] | None
    """Name of the ``*args`` parameter and position of its first value."""

    var_keyword: str | None

    call_args: tuple[int | str, ...]
    """What to pass before ``*args``: the position or the keyword of each value."""

    call_kwargs: tuple[str, ...]
    """Named parameters to pass by keyword."""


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


class SignatureAdapter(Signature):
    """How to call a callable: the names and kinds of its parameters.

    Default values and annotations are left out. Binding does not use them, and they may refer
    to the callable or to its class, which a cached adapter would then keep alive.
    """

    is_coroutine: bool = False
    _bind_cache: dict[BindCacheKey, BindTemplate]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._bind_cache = {}

    @classmethod
    @signature_cache
    def from_callable(cls, method):
        sig = Signature.from_callable(method)
        adapter = SignatureAdapter([Parameter(p.name, p.kind) for p in sig.parameters.values()])
        adapter.is_coroutine = returns_coroutine(method)
        return adapter

    def bind_expected(self, *args: Any, **kwargs: Any) -> BoundArguments:
        cache_key: BindCacheKey = (len(args), tuple(kwargs))
        template = self._bind_cache.get(cache_key)

        if template is not None:
            return self._fast_bind(args, kwargs, template)

        return self._full_bind(cache_key, args, kwargs)

    def bind_call(
        self, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> tuple[Sequence[Any], dict[str, Any]]:
        """The ``args`` and ``kwargs`` of `bind_expected`, without creating a `BoundArguments`.

        `kwargs` may be changed and returned, so the caller must not use it afterwards.
        """
        cache_key: BindCacheKey = (len(args), tuple(kwargs))
        template = self._bind_cache.get(cache_key)

        if template is None:
            bound = self._full_bind(cache_key, args, kwargs)
            return bound.args, bound.kwargs

        _, _, var_positional, var_keyword, arg_sources, kwarg_names = template

        if var_keyword is not None:
            call_args = [args[s] if isinstance(s, int) else kwargs.pop(s) for s in arg_sources]
            call_kwargs = kwargs
            if kwarg_names:
                call_kwargs = {name: kwargs.pop(name) for name in kwarg_names}
                call_kwargs.update(kwargs)
        else:
            call_args = [args[s] if isinstance(s, int) else kwargs[s] for s in arg_sources]
            call_kwargs = {name: kwargs[name] for name in kwarg_names}

        if var_positional is not None:
            call_args.extend(args[var_positional[1] :])

        return call_args, call_kwargs

    def _fast_bind(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        template: BindTemplate,
    ) -> BoundArguments:
        from_args, from_kwargs, var_positional, var_keyword, _, _ = template
        arguments: dict[str, Any] = {name: args[index] for name, index in from_args}

        if var_positional is not None:
            name, start = var_positional
            arguments[name] = args[start:]

        if var_keyword is not None:
            for name in from_kwargs:
                arguments[name] = kwargs.pop(name)
            arguments[var_keyword] = kwargs
        else:
            for name in from_kwargs:
                arguments[name] = kwargs[name]

        return BoundArguments(self, arguments)  # type: ignore[arg-type]

    def _full_bind(  # noqa: C901
        self,
        cache_key: BindCacheKey,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> BoundArguments:
        """Get a BoundArguments object, that maps the passed `args`
        and `kwargs` to the function's signature.  It avoids to raise `TypeError`
        trying to fill all the required arguments and ignoring the unknown ones.

        Adapted from the internal `inspect.Signature._bind`.
        """
        arguments: dict[str, Any] = {}
        from_args: list[tuple[str, int]] = []
        from_kwargs: list[str] = []

        parameters = iter(self.parameters.values())
        arg_vals = iter(enumerate(args))
        kwargs_param = None
        kwargs_param_name: str | None = None
        var_positional: tuple[str, int] | None = None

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
                        var_positional = (param.name, index)
                        break

                    if param.name in kwargs and param.kind != Parameter.POSITIONAL_ONLY:
                        arguments[param.name] = kwargs.pop(param.name)
                        from_kwargs.append(param.name)
                    else:
                        arguments[param.name] = arg_val
                        from_args.append((param.name, index))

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
                from_kwargs.append(param_name)

        if kwargs:
            if kwargs_param is not None:
                arguments[kwargs_param.name] = kwargs  # type: ignore[assignment]
                kwargs_param_name = kwargs_param.name

        self._bind_cache[cache_key] = BindTemplate(
            tuple(from_args),
            tuple(from_kwargs),
            var_positional,
            kwargs_param_name,
            *self._call_sources(dict(from_args), from_kwargs),
        )

        return BoundArguments(self, arguments)  # type: ignore[arg-type]

    def _call_sources(
        self, from_args: dict[str, int], from_kwargs: list[str]
    ) -> tuple[tuple[int | str, ...], tuple[str, ...]]:
        """Split the bound parameters as `BoundArguments.args` and `BoundArguments.kwargs` do:
        those after a parameter without a value are passed by keyword.
        """
        call_args: list[int | str] = []
        call_kwargs: list[str] = []
        by_keyword = False

        for name, param in self.parameters.items():
            if param.kind == Parameter.KEYWORD_ONLY:
                by_keyword = True

            if name in from_args:
                call_args.append(from_args[name])
            elif name not in from_kwargs:
                by_keyword = True
            elif by_keyword:
                call_kwargs.append(name)
            else:
                call_args.append(name)

        return tuple(call_args), tuple(call_kwargs)
