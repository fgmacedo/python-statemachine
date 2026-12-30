from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from functools import reduce
from inspect import CO_COROUTINE
from inspect import isawaitable
from inspect import iscoroutine
from operator import attrgetter
from types import FunctionType
from types import MethodType
from typing import TYPE_CHECKING
from typing import Any
from weakref import ProxyTypes

from .callbacks import SPECS_ALL
from .callbacks import SpecReference
from .callbacks import allways_true
from .context_plan import CompiledContextPlan
from .context_plan import compile_context_plan
from .event import Event
from .exceptions import InvalidDefinition
from .i18n import _
from .signature import SignatureAdapter
from .signature import returns_coroutine
from .spec_parser import UnsupportedExpression
from .spec_parser import custom_and
from .spec_parser import operator_mapping
from .spec_parser import parse_boolean_expr

if TYPE_CHECKING:
    from .callbacks import CallbackSpec
    from .callbacks import CallbackSpecList
    from .callbacks import CallbacksRegistry


_OBJECT_ATTRS: frozenset[str] = frozenset(object.__dict__.keys())


@dataclass
class Listener:
    """Object reference that provides attributes to be used as callbacks.

    Args:
        obj: Any object that will serve as lookup for attributes.
        skip_attrs: Protected attrs that will be ignored on the search.
    """

    obj: object
    all_attrs: set[str]
    resolver_id: str
    overrides: "Mapping[str, Any] | None" = None

    @classmethod
    def from_obj(
        cls,
        obj,
        skip_attrs=None,
        *,
        mro_attrs: "frozenset[str] | set[str] | None" = None,
    ) -> "Listener":
        if isinstance(obj, Listener):
            return obj
        if skip_attrs is None:
            skip_attrs = frozenset()
        kind = type(obj)
        if kind.__dir__ is object.__dir__ and kind not in ProxyTypes:
            if mro_attrs is None:
                mro_attrs = (
                    set().union(*(tuple(c.__dict__) for c in kind.__mro__[:-1])) | _OBJECT_ATTRS
                )
            try:
                inst_dict = object.__getattribute__(obj, "__dict__")
            except AttributeError:
                inst_dict = None
            base_attrs = (mro_attrs | inst_dict.keys()) if inst_dict else mro_attrs
            return cls(obj, set(base_attrs - skip_attrs), str(id(obj)))
        all_attrs = set(dir(obj)) - skip_attrs
        return cls(obj, all_attrs, str(id(obj)))

    def with_overrides(self, overrides: "Mapping[str, Any]", scope_id: str) -> "Listener":
        return Listener(
            obj=self.obj,
            all_attrs=self.all_attrs | overrides.keys(),
            resolver_id=f"{self.resolver_id}:{scope_id}",
            overrides=overrides,
        )

    def bind_override(self, raw: Any) -> Any:
        return raw.__get__(self.obj, type(self.obj)) if hasattr(raw, "__get__") else raw

    def build_key(self, attr_name) -> str:
        return f"{attr_name}@{self.resolver_id}"


@dataclass
class Listeners:
    """Listeners that provides attributes to be used as callbacks."""

    items: tuple[Listener, ...]
    all_attrs: set[str]

    @classmethod
    def from_listeners(cls, listeners: Iterable["Listener"]) -> "Listeners":
        listeners = tuple(listeners)
        all_attrs = set().union(*(listener.all_attrs for listener in listeners))
        return cls(listeners, all_attrs)

    def resolve(
        self,
        specs: "CallbackSpecList",
        registry: "CallbacksRegistry",
        allowed_references: SpecReference = SPECS_ALL,
    ):
        found_convention_specs = specs.conventional_specs & self.all_attrs

        for spec in specs.items:
            if (spec.reference not in allowed_references) or (
                spec.is_convention and spec.func not in found_convention_specs
            ):
                continue

            self.resolve_single(spec, specs.grouper(spec.group).key, registry)

    def resolve_single(
        self,
        spec: "CallbackSpec",
        executor_key: str,
        registry: "CallbacksRegistry",
    ) -> None:
        executor = None
        for key, builder in self.build(spec):
            if executor is None:
                executor = registry[executor_key]
            executor.add(key, spec, builder)

    def _take_callback(self, name: str, names_not_found_handler: Callable) -> Callable:
        callbacks: list[Callable] = []
        for key, builder in self.search_name(name, allow_events=False):
            callback = builder()
            callback.unique_key = key  # type: ignore[attr-defined]
            callbacks.append(callback)

        if len(callbacks) == 0:
            names_not_found_handler(name)
            return allways_true
        elif len(callbacks) == 1:
            return callbacks[0]
        else:
            return reduce(custom_and, callbacks)

    def build(self, spec: "CallbackSpec"):
        """
        Resolves the `spec` into callables in the `registry`.

        Args:
            spec (CallbackSpec): A spec to be resolved.
            registry (callable): A callable that will be used to store the resolved callables.
        """
        if not spec.may_contain_boolean_expression:
            yield from self.search(spec)
            return

        # Resolves boolean expressions

        names_not_found: set[str] = set()
        take_callback_partial = partial(
            self._take_callback, names_not_found_handler=names_not_found.add
        )

        try:
            expression = parse_boolean_expr(spec.func, take_callback_partial, operator_mapping)
        except (SyntaxError, UnsupportedExpression) as err:
            # ``UnsupportedExpression`` comes from the AST allowlist rejecting a node
            # kind that cannot appear in a boolean expression (e.g. ``"user.age"``).
            # Errors raised while resolving names are not parse errors and propagate.
            raise InvalidDefinition(
                _("Failed to parse boolean expression '{}'").format(spec.func)
            ) from err
        if not expression or names_not_found:
            spec.names_not_found = names_not_found
            return

        yield expression.unique_key, lambda: expression

    def search(self, spec: "CallbackSpec"):
        if spec.reference is SpecReference.NAME:
            allow_events = not spec.is_convention
            allow_non_callable = not spec.is_convention
            yield from self.search_name(
                spec.attr_name,
                allow_events=allow_events,
                allow_non_callable=allow_non_callable,
            )
        elif spec.reference is SpecReference.CALLABLE:
            yield from self._search_callable(spec)
        elif spec.reference is SpecReference.PROPERTY:
            yield from self._search_property(spec)
        else:  # never reached here from tests but put an exception for safety. pragma: no cover
            raise ValueError(f"Invalid reference {spec.reference}")

    def _search_property(self, spec):
        # if the attr is a property, we'll try to find the object that has the
        # property on the configs
        attr_name = spec.attr_name
        if attr_name not in self.all_attrs:
            return
        for listener in self.items:
            func = _class_attr(type(listener.obj), attr_name)
            if func is not None and func is spec.func:
                yield (
                    listener.build_key(attr_name),
                    partial(
                        attr_method,
                        attr_name,
                        listener.obj,
                        is_coroutine=returns_coroutine(func.fget),
                    ),
                )
                return

    def _search_callable(self, spec):
        # Objects without __get__ (e.g. Guard, callable instances) are never unbound methods.
        if not spec.is_bounded and hasattr(type(spec.func), "__get__"):
            attr_name = spec.attr_name
            for listener in self.items:
                if listener.overrides is not None and attr_name in listener.overrides:
                    raw = listener.overrides[attr_name]
                    if raw is spec.func:
                        bound = listener.bind_override(raw)
                        yield listener.build_key(attr_name), partial(callable_method, bound)
                        return
                func = getattr(listener.obj, attr_name, None)
                # ``getattr`` may return a non-method that happens to share the name
                # (e.g. a model attribute named like a compiled guard); it is not the
                # unbounded method we are rebinding, so skip it instead of accessing
                # ``__func__`` (which would raise on a plain value).
                if getattr(func, "__func__", None) is spec.func:
                    yield listener.build_key(attr_name), partial(callable_method, func)
                    return

            if spec.bind_to_machine and self.items:
                machine_listener = self.items[0]
                bound = spec.func.__get__(machine_listener.obj, type(machine_listener.obj))
                yield (
                    f"{spec.attr_name}-{id(spec.func)}@{machine_listener.resolver_id}",
                    partial(callable_method, bound),
                )
                return

        yield f"{spec.attr_name}-{id(spec.func)}@None", partial(callable_method, spec.func)

    @staticmethod
    def _classify_listener_attr(
        listener: Listener,
        name: str,
        *,
        allow_events: bool,
        allow_non_callable: bool,
        callable_matches: list[tuple[str, Callable]],
        event_matches: list[tuple[str, Callable]],
        attr_matches: list[tuple[str, Callable]],
    ) -> None:
        key = listener.build_key(name)
        if listener.overrides is not None and name in listener.overrides:
            func = listener.bind_override(listener.overrides[name])
        else:
            if is_async_property(listener.obj, name):
                if allow_non_callable:
                    attr_matches.append(
                        (key, partial(attr_method, name, listener.obj, is_coroutine=True))
                    )
                return
            func = getattr(listener.obj, name)
        if not callable(func):
            if allow_non_callable:
                attr_matches.append((key, partial(attr_method, name, listener.obj)))
        elif isinstance(func, Event):
            if allow_events and func.id == name:
                event_matches.append((key, partial(event_method, func)))
        else:
            callable_matches.append((key, partial(callable_method, func)))

    def search_name(self, name, *, allow_events: bool = True, allow_non_callable: bool = True):
        if name not in self.all_attrs:
            return
        callable_matches: list[tuple[str, Callable]] = []
        event_matches: list[tuple[str, Callable]] = []
        attr_matches: list[tuple[str, Callable]] = []

        for listener in self.items:
            if name in listener.all_attrs:
                self._classify_listener_attr(
                    listener,
                    name,
                    allow_events=allow_events,
                    allow_non_callable=allow_non_callable,
                    callable_matches=callable_matches,
                    event_matches=event_matches,
                    attr_matches=attr_matches,
                )

        yield from callable_matches
        yield from event_matches
        if callable_matches or not event_matches:
            yield from attr_matches


def _is_native_coroutine_fn(fn: Any) -> bool:
    target = fn.__func__ if type(fn) is MethodType else fn
    return type(target) is FunctionType and bool(target.__code__.co_flags & CO_COROUTINE)


def _wrap_awaitable_ctx_invoker(
    invoker: Callable[[Any, Any], Any],
) -> Callable[[Any, Any], Any]:
    def _invoke_ensuring_coroutine(fn: Any, ctx: Any) -> Any:
        val = invoker(fn, ctx)
        if not iscoroutine(val) and isawaitable(val):
            return _await_value(val)
        return val

    return _invoke_ensuring_coroutine


class _CompiledCallback:
    """Callable wrapper backed by a :class:`CompiledContextPlan` for fast engine dispatch."""

    __slots__ = (
        "_fn",
        "_plan",
        "_ctx_invoker",
        "__name__",
        "_doc",
        "is_coroutine",
        "_raw_noargs",
        "unique_key",
    )

    def __init__(self, fn: Callable, plan: CompiledContextPlan, is_coroutine: bool) -> None:
        self._fn = fn
        self._plan = plan
        self._ctx_invoker = (
            _wrap_awaitable_ctx_invoker(plan.ctx_invoker)
            if (is_coroutine and not _is_native_coroutine_fn(fn))
            else plan.ctx_invoker
        )
        meta = fn.func if isinstance(fn, partial) else fn
        self.__name__ = meta.__name__
        self._doc = meta.__doc__
        self.is_coroutine = is_coroutine
        self._raw_noargs: "Callable[[], Any] | None" = (
            fn if plan.is_noargs and not is_coroutine else None
        )
        self.unique_key: str = ""

    @property
    def __doc__(self) -> Any:  # type: ignore[override]
        return self._doc

    def __call__(self, /, *args: Any, **kwargs: Any) -> Any:
        val = self._plan.direct_invoker(self._fn, args, kwargs)
        if self.is_coroutine and not iscoroutine(val) and isawaitable(val):
            return _await_value(val)
        return val


async def _await_value(val: Any) -> Any:
    return await val


def _invoke_attr(cb: "_AttrCallback", _ctx: Any) -> Any:
    return cb._getter(cb._obj)


class _AttrCallback:
    """Callable wrapper reading a bound attribute or property via :func:`operator.attrgetter`."""

    __slots__ = (
        "_getter",
        "_obj",
        "__name__",
        "is_coroutine",
        "unique_key",
    )

    _ctx_invoker = staticmethod(_invoke_attr)

    def __init__(self, attribute: str, obj: Any, is_coroutine: bool = False) -> None:
        self._getter = attrgetter(attribute)
        self._obj = obj
        self.__name__ = attribute
        self.is_coroutine = is_coroutine
        self.unique_key: str = ""

    def __call__(self, /, *args: Any, **kwargs: Any) -> Any:
        return self._getter(self._obj)


def callable_method(a_callable) -> Callable:
    sig = SignatureAdapter.from_callable(a_callable)
    plan = compile_context_plan(sig)
    return _CompiledCallback(a_callable, plan, sig.is_coroutine)


def _class_attr(cls: type, name: str) -> Any:
    for base in cls.__mro__:
        attrs = base.__dict__
        if name in attrs:
            return attrs[name]
    return None


def is_async_property(obj, name: str) -> bool:
    """Whether ``name`` is a property of ``obj`` whose getter returns a coroutine."""
    declared = _class_attr(type(obj), name)
    return isinstance(declared, property) and returns_coroutine(declared.fget)


def attr_method(attribute, obj, is_coroutine: bool = False) -> Callable:
    return _AttrCallback(attribute, obj, is_coroutine=is_coroutine)


def event_method(func) -> Callable:
    def method(*args, **kwargs):
        kwargs.pop("machine", None)
        return func(*args, **kwargs)

    return method


def resolver_factory_from_objects(*objects: tuple[Any, ...]):
    return Listeners.from_listeners(Listener.from_obj(o) for o in objects)
