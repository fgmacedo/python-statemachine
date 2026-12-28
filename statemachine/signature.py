from __future__ import annotations

import functools
import threading
from functools import partial
from functools import partialmethod
from inspect import BoundArguments
from inspect import Parameter
from inspect import Signature
from inspect import iscoroutinefunction
from itertools import chain
from types import FunctionType
from types import MethodType
from types import MethodWrapperType
from typing import Any
from typing import NamedTuple
from weakref import WeakKeyDictionary

BindCacheKey = tuple[int, frozenset[str]]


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


_PLACEHOLDER = getattr(functools, "Placeholder", object())
"""Reserves a positional argument of a ``partial`` (Python 3.14+)."""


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
        source = None if _has_own_call_attrs(method) else _cache_key(method.func)
        if source is None:
            return method, "function"
        reserved = tuple([arg is _PLACEHOLDER for arg in method.args])
        return source[0], (source[1], reserved, tuple(method.keywords))

    if isinstance(method, (type, partial)) or hasattr(kind, "__get__"):
        return None

    if _has_own_call_attrs(method):
        return None

    call = getattr(method, "__call__", None)  # noqa: B004
    if type(call) is not MethodType or call.__func__ is not kind.__call__:
        return None
    return (call.__func__, "instance") if type(call.__func__) is FunctionType else None


def _has_own_call_attrs(method) -> bool:
    """If the object has an attribute that `inspect` reads before looking at its ``__call__``."""
    return (
        hasattr(method, "__signature__")
        or hasattr(method, "__wrapped__")
        or hasattr(method, "__defaults__")
        or hasattr(method, "__text_signature__")
        or hasattr(method, "__partialmethod__")
        or hasattr(method, "_partialmethod")
        or hasattr(method, "_is_coroutine_marker")
    )


def returns_coroutine(method) -> bool:
    """If calling `method` returns a coroutine.

    `inspect.iscoroutinefunction` answers it for functions, but not for an object whose type
    has an ``async def __call__``.
    """
    while isinstance(method, (MethodType, partial)):
        method = method.__func__ if isinstance(method, MethodType) else method.func
    if iscoroutinefunction(method):
        return True
    # Python 3.13 renamed ``_partialmethod`` to ``__partialmethod__``.
    for name in ("__partialmethod__", "_partialmethod"):
        source = getattr(method, name, None)
        if isinstance(source, partialmethod):
            return returns_coroutine(source.func)
    if type(method) is FunctionType:
        return False
    call = _call_method(method)
    if call is None or isinstance(call, MethodWrapperType):
        if isinstance(method, type):
            return False
        wrapped = getattr(method, "__wrapped__", None)
        return wrapped is not None and returns_coroutine(wrapped)
    return returns_coroutine(call)


def _call_method(obj):
    """What Python calls for ``obj()``: ``__call__`` of the type, ignoring one set on `obj`."""
    kind = type(obj)
    call = next((vars(cls)["__call__"] for cls in kind.__mro__ if "__call__" in vars(cls)), None)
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
        code = getattr(func.func if type(func) is partial else func, "__code__", None)

        with lock:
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
        if hasattr(method, "__signature__"):
            sig = method.__signature__
        else:
            sig = Signature.from_callable(method)

        adapter = SignatureAdapter([Parameter(p.name, p.kind) for p in sig.parameters.values()])
        adapter.is_coroutine = returns_coroutine(method)
        return adapter

    def bind_expected(self, *args: Any, **kwargs: Any) -> BoundArguments:
        cache_key: BindCacheKey = (len(args), frozenset(kwargs.keys()))
        template = self._bind_cache.get(cache_key)

        if template is not None:
            return self._fast_bind(args, kwargs, template)

        result = self._full_bind(cache_key, *args, **kwargs)
        return result

    def _fast_bind(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        template: BindTemplate,
    ) -> BoundArguments:
        from_args, from_kwargs, var_positional, var_keyword = template
        arguments: dict[str, Any] = {name: args[index] for name, index in from_args}

        if var_positional is not None:
            name, start = var_positional
            arguments[name] = args[start:]

        for name in from_kwargs:
            arguments[name] = kwargs.pop(name)

        if var_keyword is not None:
            arguments[var_keyword] = kwargs

        return BoundArguments(self, arguments)  # type: ignore[arg-type]

    def _full_bind(  # noqa: C901
        self,
        cache_key: BindCacheKey,
        *args: Any,
        **kwargs: Any,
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
        parameters_ex: Any = ()
        kwargs_param = None
        kwargs_param_name: str | None = None
        var_positional: tuple[str, int] | None = None

        while True:
            # Let's iterate through the positional arguments and corresponding
            # parameters
            try:
                index, arg_val = next(arg_vals)
            except StopIteration:
                # No more positional arguments
                try:
                    param = next(parameters)
                except StopIteration:
                    # No more parameters. That's it. Just need to check that
                    # we have no `kwargs` after this while loop
                    break
                else:
                    if param.kind == Parameter.VAR_POSITIONAL:
                        # That's OK, just empty *args.  Let's start parsing
                        # kwargs
                        break
                    elif param.name in kwargs:
                        if param.kind == Parameter.POSITIONAL_ONLY:
                            msg = (
                                "{arg!r} parameter is positional only, but was passed as a keyword"
                            )
                            msg = msg.format(arg=param.name)
                            raise TypeError(msg) from None
                        parameters_ex = (param,)
                        break
                    else:
                        # Not in `kwargs`: if it is required, the call itself fails
                        parameters_ex = (param,)
                        break
            else:
                # We have a positional argument to process
                try:
                    param = next(parameters)
                except StopIteration:
                    # raise TypeError('too many positional arguments') from None
                    break
                else:
                    if param.kind == Parameter.VAR_KEYWORD:
                        # Memorize that we have a '**kwargs'-like parameter
                        kwargs_param = param
                        break

                    if param.kind == Parameter.KEYWORD_ONLY:
                        # Looks like we have no parameter for this positional
                        # argument
                        # 'too many positional arguments' forgiven
                        break

                    if param.kind == Parameter.VAR_POSITIONAL:
                        # We have an '*args'-like argument, let's fill it with
                        # all positional arguments we have left and move on to
                        # the next phase
                        arguments[param.name] = args[index:]
                        var_positional = (param.name, index)
                        break

                    if param.name in kwargs and param.kind != Parameter.POSITIONAL_ONLY:
                        arguments[param.name] = kwargs.pop(param.name)
                        from_kwargs.append(param.name)
                    else:
                        arguments[param.name] = arg_val
                        from_args.append((param.name, index))

        # Now, we iterate through the remaining parameters to process
        # keyword arguments
        for param in chain(parameters_ex, parameters):
            if param.kind == Parameter.VAR_KEYWORD:
                # Memorize that we have a '**kwargs'-like parameter
                kwargs_param = param
                continue

            if param.kind == Parameter.VAR_POSITIONAL:
                # Named arguments don't refer to '*args'-like parameters.
                # We only arrive here if the positional arguments ended
                # before reaching the last parameter before *args.
                continue

            param_name = param.name
            try:
                arg_val = kwargs.pop(param_name)
            except KeyError:
                # We have no value for this parameter.  It's fine though,
                # if it has a default value, or it is an '*args'-like
                # parameter, left alone by the processing of positional
                # arguments.
                pass
            else:
                arguments[param_name] = arg_val
                from_kwargs.append(param_name)

        if kwargs:
            if kwargs_param is not None:
                # Process our '**kwargs'-like parameter
                arguments[kwargs_param.name] = kwargs  # type: ignore[assignment]
                kwargs_param_name = kwargs_param.name
            else:
                # 'ignoring we got an unexpected keyword argument'
                pass

        self._bind_cache[cache_key] = BindTemplate(
            tuple(from_args), tuple(from_kwargs), var_positional, kwargs_param_name
        )

        return BoundArguments(self, arguments)  # type: ignore[arg-type]
