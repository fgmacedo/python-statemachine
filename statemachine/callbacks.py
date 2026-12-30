import asyncio
from bisect import insort
from collections.abc import Callable
from enum import IntEnum
from enum import IntFlag
from enum import auto
from functools import partial
from inspect import isawaitable
from inspect import iscoroutine
from inspect import isfunction
from typing import TYPE_CHECKING
from typing import Any

from .exceptions import AttrNotFound
from .i18n import _
from .utils import ensure_iterable

if TYPE_CHECKING:
    from .event_data import DispatchContext


def _invoke_fallback(fn: Callable[..., Any], ctx: "DispatchContext") -> Any:
    return fn(*ctx.args, **ctx.build_extended_kwargs())


def allways_true(*args, **kwargs):
    return True


def is_unbounded_reference(func: Any) -> bool:
    """Whether ``func`` is a function that a `CallbackSpec` holds by object."""
    return isfunction(func) and hasattr(func, "attr_name")


class CallbackPriority(IntEnum):
    GENERIC = 0
    INLINE = 10
    DECORATOR = 20
    NAMING = 30
    AFTER = 40


class SpecReference(IntFlag):
    NAME = auto()
    CALLABLE = auto()
    PROPERTY = auto()


SPECS_ALL = SpecReference.NAME | SpecReference.CALLABLE | SpecReference.PROPERTY
SPECS_SAFE = SpecReference.NAME


class CallbackGroup(IntEnum):
    PREPARE = auto()
    ENTER = auto()
    EXIT = auto()
    INVOKE = auto()
    VALIDATOR = auto()
    BEFORE = auto()
    ON = auto()
    AFTER = auto()
    COND = auto()

    def build_key(self, specs: "CallbackSpecList") -> str:
        return f"{_GROUP_NAMES[self]}@{id(specs)}"


_GROUP_NAMES: dict[int, str] = {group: group.name for group in CallbackGroup}


class CallbackSpec:
    """Specs about callbacks.

    At first, `func` can be a name (string), a property or a callable.

    Names, properties and unbounded callables should be resolved to a callable
    before any real call is performed.
    """

    __slots__ = (
        "func",
        "group",
        "is_convention",
        "is_event",
        "cond",
        "expected_value",
        "priority",
        "reference",
        "attr_name",
        "is_bounded",
        "may_contain_boolean_expression",
        "bind_to_machine",
        "names_not_found",
    )

    def __init__(
        self,
        func,
        group: CallbackGroup,
        is_convention: bool = False,
        is_event: bool = False,
        cond=None,
        priority: CallbackPriority = CallbackPriority.NAMING,
        expected_value=None,
    ):
        if group == CallbackGroup.INVOKE and not is_convention:
            from .invoke import normalize_invoke_callback

            func = normalize_invoke_callback(func)

        self.func = func
        self.group = group
        self.is_convention = is_convention
        self.is_event = is_event
        self.cond = cond
        self.expected_value = expected_value
        self.priority = priority
        self.names_not_found: "set[str] | None" = None
        self.bind_to_machine: bool = False

        if type(func) is str or not (callable(func) or isinstance(func, property)):
            self.reference = SpecReference.NAME
            self.attr_name: str = func
            self.may_contain_boolean_expression = not is_convention and group == CallbackGroup.COND
        elif isinstance(func, property):
            self.reference = SpecReference.PROPERTY
            self.attr_name = func.fget.__name__ if func.fget is not None else ""
            self.may_contain_boolean_expression = False
        else:
            self._init_callable_reference(func, is_event)

    def _init_callable_reference(self, func, is_event: bool) -> None:
        self.reference = SpecReference.CALLABLE
        is_partial = isinstance(func, partial)
        self.is_bounded = is_partial or hasattr(func, "__self__")
        name = func.func.__name__ if is_partial else func.__name__
        self.attr_name = name if not is_event or self.is_bounded else f"_{name}_"
        if not self.is_bounded:
            func.attr_name = self.attr_name  # type: ignore[union-attr]
            func.is_event = is_event  # type: ignore[union-attr]
        self.may_contain_boolean_expression = False

    @classmethod
    def _convention(
        cls,
        func: str,
        group: CallbackGroup,
        priority: CallbackPriority,
        cond: Any = None,
    ) -> "CallbackSpec":
        self = object.__new__(cls)
        self.func = func
        self.group = group
        self.is_convention = True
        self.is_event = False
        self.cond = cond
        self.expected_value = None
        self.priority = priority
        self.names_not_found = None
        self.bind_to_machine = False
        self.reference = SpecReference.NAME
        self.attr_name = func
        self.may_contain_boolean_expression = False
        return self

    def __repr__(self):
        return f"{type(self).__name__}({self.func!r}, is_convention={self.is_convention!r})"

    def __str__(self):
        name = self.attr_name
        if self.expected_value is False:
            name = f"!{name}"
        return name

    def __eq__(self, other):
        return self.func == other.func and self.group == other.group

    def __hash__(self):
        return id(self)


_GENERIC_ENTER_STATE = CallbackSpec._convention(
    "on_enter_state", CallbackGroup.ENTER, CallbackPriority.GENERIC
)
_GENERIC_EXIT_STATE = CallbackSpec._convention(
    "on_exit_state", CallbackGroup.EXIT, CallbackPriority.GENERIC
)
_GENERIC_INVOKE_STATE = CallbackSpec._convention(
    "on_invoke_state", CallbackGroup.INVOKE, CallbackPriority.GENERIC
)
_GENERIC_BEFORE_TRANSITION = CallbackSpec._convention(
    "before_transition", CallbackGroup.BEFORE, CallbackPriority.GENERIC
)
_GENERIC_ON_TRANSITION = CallbackSpec._convention(
    "on_transition", CallbackGroup.ON, CallbackPriority.GENERIC
)
_GENERIC_AFTER_TRANSITION = CallbackSpec._convention(
    "after_transition", CallbackGroup.AFTER, CallbackPriority.AFTER
)


class SpecListGrouper:
    __slots__ = ("list", "group", "key")

    def __init__(self, list: "CallbackSpecList", group: CallbackGroup) -> None:
        self.list = list
        self.group = group
        self.key = group.build_key(list)

    def add(self, callbacks, **kwargs):
        if self.list._sealed:
            if callbacks is None:
                return self
            from ._body_scope import CallbackAttachment
            from ._body_scope import current_body_scope

            scope = current_body_scope()
            if scope is None or self.list._owner is None:
                from .exceptions import InvalidDefinition

                raise InvalidDefinition(
                    _("Cannot attach callback to a sealed state outside a class body.")
                )
            priority = kwargs.get("priority", CallbackPriority.INLINE)
            expected_value = kwargs.get("expected_value")
            for callback in ensure_iterable(callbacks):
                scope.record_callback(
                    CallbackAttachment(
                        target=self.list._owner,
                        group=self.group,
                        func=callback,
                        priority=priority,
                        expected_value=expected_value,
                    )
                )
            return self
        self.list.add(callbacks, group=self.group, **kwargs)
        return self

    def __call__(self, callback):
        if self.list._sealed:
            from ._body_scope import CallbackAttachment
            from ._body_scope import current_body_scope

            scope = current_body_scope()
            if scope is None or self.list._owner is None:
                from .exceptions import InvalidDefinition

                raise InvalidDefinition(
                    _("Cannot attach decorator callback to a sealed state outside a class body.")
                )
            scope.record_callback(
                CallbackAttachment(
                    target=self.list._owner,
                    group=self.group,
                    func=callback,
                    priority=CallbackPriority.DECORATOR,
                )
            )
            return callback
        return self.list._add_unbounded_callback(callback, group=self.group)

    def _add_unbounded_callback(self, func, is_event=False, transitions=None, **kwargs):
        self.list._add_unbounded_callback(
            func,
            is_event=is_event,
            transitions=transitions,
            group=self.group,
            **kwargs,
        )

    def __iter__(self):
        return (item for item in self.list if item.group == self.group)


class CallbackSpecList:
    """List of {ref}`CallbackSpec` instances"""

    __slots__ = (
        "_items",
        "_conventional_specs",
        "_groupers",
        "factory",
        "_sealed",
        "_owner",
        "_pending_setup",
    )

    def __init__(self, factory=CallbackSpec):
        self._items: list[CallbackSpec] = []
        self._conventional_specs: "set[str] | None" = None
        self._groupers: "dict[CallbackGroup, SpecListGrouper] | None" = None
        self.factory = factory
        self._sealed: bool = False
        self._owner: Any = None
        self._pending_setup: "Callable[[], None] | None" = None

    @classmethod
    def _empty(cls) -> "CallbackSpecList":
        self = object.__new__(cls)
        self._items = []
        self._conventional_specs = None
        self._groupers = None
        self.factory = CallbackSpec
        self._sealed = False
        self._owner = None
        self._pending_setup = None
        return self

    def _materialize(self) -> None:
        setup = self._pending_setup
        if setup is not None:
            self._pending_setup = None
            setup()

    @property
    def items(self) -> list[CallbackSpec]:
        if self._pending_setup is not None:
            self._materialize()
        return self._items

    @property
    def conventional_specs(self) -> set[str]:
        if self._pending_setup is not None:
            self._materialize()
        if self._conventional_specs is None:
            self._conventional_specs = set()
        return self._conventional_specs

    def _record_convention_name(self, name: str) -> None:
        conv = self._conventional_specs
        if conv is None:
            self._conventional_specs = {name}
        else:
            conv.add(name)

    def __repr__(self):
        return f"{type(self).__name__}({self.items!r}, factory={self.factory!r})"

    def _add_unbounded_callback(self, func, transitions=None, **kwargs):
        """This list was a target for adding a func using decorator
        `@<state|event>[.on|before|after|enter|exit]` syntax.

        If we assign ``func`` directly as callable on the ``items`` list,
        this will result in an `unbounded method error`, with `func` expecting a parameter
        ``self`` not defined.

        The implemented solution is to resolve the collision giving the func a reference method.
        To update It's callback when the name is resolved on the
        :func:`StateMachineMetaclass.add_from_attributes`.
        If the ``func`` is bounded It will be used directly, if not, it's ref will be replaced
        by the given attr name and on `statemachine._setup()` the dynamic name will be resolved
        properly.

        Args:
            func (callable): The decorated method to add on the transitions occurs.
            is_event (bool): If the func is also an event, we'll create a trigger and link the
                event name to the transitions.
            transitions (TransitionList): If ``is_event``, the transitions to be attached to the
                event.

        """
        self._add(func, **kwargs)
        func._transitions = transitions

        return func

    def __iter__(self):
        return iter(self.items)

    def clear(self):
        self._pending_setup = None
        self._items = []

    def grouper(self, group: CallbackGroup) -> SpecListGrouper:
        groupers = self._groupers
        if groupers is None:
            groupers = {}
            self._groupers = groupers
        grouper = groupers.get(group)
        if grouper is None:
            grouper = SpecListGrouper(self, group)
            groupers[group] = grouper
        return grouper

    def _add(self, func, group: CallbackGroup, **kwargs):
        if isinstance(func, CallbackSpec):
            spec = func
        else:
            spec = self.factory(func, group, **kwargs)

        if spec in self._items:
            return

        self._items.append(spec)
        if spec.is_convention:
            self._record_convention_name(spec.func)
        return spec

    def _add_convention_spec(self, spec: CallbackSpec) -> None:
        func = spec.func
        group = spec.group
        for item in self._items:
            if item.func == func and item.group == group:
                return
        self._items.append(spec)
        self._record_convention_name(func)

    def _add_convention(
        self,
        func: str,
        group: CallbackGroup,
        priority: CallbackPriority,
        cond: Any = None,
    ) -> None:
        """Fast path for adding a single convention callback spec (always a string name)."""
        items = self._items
        if items:
            for item in items:
                if item.func == func and item.group == group:
                    return
        items.append(CallbackSpec._convention(func, group, priority, cond))
        self._record_convention_name(func)

    def _add_conventions_unchecked(
        self,
        specs: tuple[CallbackSpec, ...],
        names: tuple[str, ...],
    ) -> None:
        """Append pre-validated distinct convention specs when ``self._items`` is empty."""
        self._items.extend(specs)
        self._conventional_specs = set(names)

    def add(self, callbacks, group: CallbackGroup, **kwargs):
        if callbacks is None:
            return self

        unprepared = ensure_iterable(callbacks)
        for func in unprepared:
            self._add(func, group=group, **kwargs)

        return self


class CallbackWrapper:
    __slots__ = (
        "_callback",
        "_fn",
        "_ctx_invoker",
        "_needs_event_data",
        "_needs_configurations",
        "_raw_noargs",
        "_raw_async_noargs",
        "_iscoro",
        "condition",
        "_is_unconditional",
        "_event_cond",
        "meta",
        "unique_key",
        "expected_value",
    )

    def __init__(
        self,
        callback: Callable,
        condition: Callable,
        meta: "CallbackSpec",
        unique_key: str,
    ) -> None:
        self._callback = callback
        plan = getattr(callback, "_plan", None)
        if plan is not None:
            self._fn: Any = callback._fn  # type: ignore[attr-defined]
            self._ctx_invoker: Callable[[Any, "DispatchContext"], Any] = plan.ctx_invoker
            self._needs_event_data: bool = plan.needs_event_data
            self._needs_configurations: bool = plan.needs_configurations
        else:
            invoker = getattr(callback, "_ctx_invoker", None)
            if invoker is not None:
                self._fn = callback
                self._ctx_invoker = invoker
                self._needs_event_data = False
                self._needs_configurations = False
            else:
                self._fn = callback
                self._ctx_invoker = _invoke_fallback
                self._needs_event_data = True
                self._needs_configurations = True
        self._raw_noargs: "Callable[[], Any] | None" = getattr(callback, "_raw_noargs", None)
        self._raw_async_noargs: "Callable[[], Any] | None" = getattr(
            callback, "_raw_async_noargs", None
        )
        self._iscoro = getattr(callback, "is_coroutine", False)
        self.condition = condition
        if condition is allways_true:
            self._is_unconditional = True
            self._event_cond: "str | None" = None
        else:
            self._is_unconditional = False
            cond_self = getattr(condition, "__self__", None)
            self._event_cond = (
                str(cond_self)
                if isinstance(cond_self, str)
                and getattr(condition, "__name__", None) == "is_same_event"
                else None
            )
        self.meta = meta
        self.unique_key = unique_key
        self.expected_value = self.meta.expected_value

    def __repr__(self):
        return f"{type(self).__name__}({self.unique_key})"

    def __str__(self):
        return str(self.meta)

    def __lt__(self, other):
        return self.meta.priority < other.meta.priority

    async def __call__(self, *args, **kwargs):
        value = self._callback(*args, **kwargs)
        if iscoroutine(value) if self.meta.group == CallbackGroup.COND else isawaitable(value):
            value = await value

        if self.expected_value is not None:
            return bool(value) == self.expected_value
        return value

    def call(self, *args, **kwargs):
        value = self._callback(*args, **kwargs)
        if self.expected_value is not None:
            return bool(value) == self.expected_value
        return value


class CallbacksExecutor:
    """A list of callbacks that can be executed in order."""

    __slots__ = (
        "items",
        "items_already_seen",
        "can_call_noargs",
        "can_async_call_noargs",
        "needs_event_data",
        "needs_configurations",
        "_registry_ref",
    )

    def __init__(self):
        self.items: list[CallbackWrapper] = []
        self.items_already_seen: set[str] = set()
        self.can_call_noargs: bool = True
        self.can_async_call_noargs: bool = True
        self.needs_event_data: bool = False
        self.needs_configurations: bool = False
        self._registry_ref: "CallbacksRegistry | None" = None

    def __bool__(self) -> bool:
        return bool(self.items)

    def __iter__(self):
        return iter(self.items)

    def __repr__(self):
        return f"{type(self).__name__}({self.items!r})"

    def __str__(self):
        return ", ".join(str(c) for c in self)

    def add(self, key: str, spec: CallbackSpec, builder: Callable[[], Callable]):
        if key in self.items_already_seen:
            return

        self.items_already_seen.add(key)

        condition = spec.cond if spec.cond is not None else allways_true
        wrapper = CallbackWrapper(
            callback=builder(),
            condition=condition,
            meta=spec,
            unique_key=key,
        )

        insort(self.items, wrapper)
        simple_cond = wrapper._is_unconditional or wrapper._event_cond is not None
        if wrapper._raw_noargs is None or not simple_cond:
            self.can_call_noargs = False
        if (wrapper._raw_noargs is None and wrapper._raw_async_noargs is None) or not simple_cond:
            self.can_async_call_noargs = False
        if wrapper._needs_event_data:
            self.needs_event_data = True
        if wrapper._needs_configurations:
            self.needs_configurations = True
        if self._registry_ref is not None:
            self._registry_ref._version += 1

    @staticmethod
    def _matches_ctx(cb: CallbackWrapper, event_str: "str | None", ctx: "DispatchContext") -> bool:
        if cb._is_unconditional:
            return True
        if cb._event_cond is not None:
            return cb._event_cond == event_str
        return bool(cb.condition(*ctx.args, **ctx.build_extended_kwargs()))

    def call_ctx(
        self,
        ctx: "DispatchContext",
        on_error: "Callable[[Exception], None] | None" = None,
    ) -> list[Any]:
        results: list[Any] = []
        event_str = ctx.event_str
        for cb in self.items:
            if not self._matches_ctx(cb, event_str, ctx):
                continue
            if on_error is None:
                results.append(cb._ctx_invoker(cb._fn, ctx))
            else:
                try:
                    results.append(cb._ctx_invoker(cb._fn, ctx))
                except Exception as e:
                    on_error(e)
        return results

    def all_ctx(
        self,
        ctx: "DispatchContext",
        on_error: "Callable[[Exception], None] | None" = None,
    ) -> bool:
        for cb in self.items:
            try:
                val = cb._ctx_invoker(cb._fn, ctx)
                expected = cb.expected_value
                matched = val if expected is None else (bool(val) == expected)
                if not matched:
                    return False
            except Exception as e:
                if on_error is not None:
                    on_error(e)
                    return False
                raise
        return True

    @staticmethod
    async def _invoke_one_async_ctx(cb: CallbackWrapper, ctx: "DispatchContext") -> Any:
        val = cb._ctx_invoker(cb._fn, ctx)
        if iscoroutine(val) if cb.meta.group == CallbackGroup.COND else isawaitable(val):
            val = await val
        if cb.expected_value is not None:
            return bool(val) == cb.expected_value
        return val

    async def async_call_ctx(
        self,
        ctx: "DispatchContext",
        on_error: "Callable[[Exception], None] | None" = None,
    ) -> list[Any]:
        event_str = ctx.event_str
        if on_error is None:
            matching = [cb for cb in self.items if self._matches_ctx(cb, event_str, ctx)]
            if not matching:
                return []
            if len(matching) == 1:
                return [await self._invoke_one_async_ctx(matching[0], ctx)]
            return await asyncio.gather(*(self._invoke_one_async_ctx(cb, ctx) for cb in matching))

        results: list[Any] = []
        for cb in self.items:
            if not self._matches_ctx(cb, event_str, ctx):
                continue
            try:
                results.append(await self._invoke_one_async_ctx(cb, ctx))
            except Exception as e:
                on_error(e)
        return results

    async def async_all_ctx(
        self,
        ctx: "DispatchContext",
        on_error: "Callable[[Exception], None] | None" = None,
    ) -> bool:
        for cb in self.items:
            try:
                if not await self._invoke_one_async_ctx(cb, ctx):
                    return False
            except Exception as e:
                if on_error is not None:
                    on_error(e)
                    return False
                raise
        return True

    def call_noargs(
        self,
        event_str: "str | None",
        on_error: "Callable[[Exception], None] | None" = None,
    ) -> list[Any]:
        results = []
        for cb in self.items:
            if cb._is_unconditional or cb._event_cond == event_str:
                fn = cb._raw_noargs
                assert fn is not None
                if on_error is None:
                    results.append(fn())
                else:
                    try:
                        results.append(fn())
                    except Exception as e:
                        on_error(e)
        return results

    def all_noargs(
        self,
        event_str: "str | None",
        on_error: "Callable[[Exception], None] | None" = None,
    ) -> bool:
        for cb in self.items:
            fn = cb._raw_noargs
            assert fn is not None
            try:
                val = fn()
                expected = cb.expected_value
                matched = val if expected is None else (bool(val) == expected)
                if not matched:
                    return False
            except Exception as e:
                if on_error is not None:
                    on_error(e)
                    return False
                raise
        return True

    async def async_call_noargs(
        self,
        event_str: "str | None",
        on_error: "Callable[[Exception], None] | None" = None,
    ) -> list[Any]:
        if on_error is None:
            matching = [
                cb for cb in self.items if cb._is_unconditional or cb._event_cond == event_str
            ]
            if not matching:
                return []
            if len(matching) == 1:
                return [await self._invoke_one_async_noargs(matching[0])]
            return await asyncio.gather(*(self._invoke_one_async_noargs(cb) for cb in matching))

        results = []
        for cb in self.items:
            if cb._is_unconditional or cb._event_cond == event_str:  # pragma: no branch
                try:
                    results.append(await self._invoke_one_async_noargs(cb))
                except Exception as e:
                    on_error(e)
        return results

    @staticmethod
    async def _invoke_one_async_noargs(cb: CallbackWrapper) -> Any:
        async_fn = cb._raw_async_noargs
        if async_fn is not None:
            val = await async_fn()
        else:
            sync_fn = cb._raw_noargs
            assert sync_fn is not None
            val = sync_fn()
            if iscoroutine(val) if cb.meta.group == CallbackGroup.COND else isawaitable(val):
                val = await val
        if cb.expected_value is not None:
            return bool(val) == cb.expected_value
        return val

    async def async_all_noargs(
        self,
        event_str: "str | None",
        on_error: "Callable[[Exception], None] | None" = None,
    ) -> bool:
        for cb in self.items:
            try:
                if not await self._invoke_one_async_noargs(cb):
                    return False
            except Exception as e:
                if on_error is not None:
                    on_error(e)
                    return False
                raise
        return True

    async def async_call(
        self, *args, on_error: "Callable[[Exception], None] | None" = None, **kwargs
    ) -> list[Any]:
        if on_error is None:
            matching = [callback for callback in self.items if callback.condition(*args, **kwargs)]
            if not matching:
                return []
            if len(matching) == 1:
                return [await matching[0](*args, **kwargs)]
            return await asyncio.gather(*(callback(*args, **kwargs) for callback in matching))

        results = []
        for callback in self.items:
            if callback.condition(*args, **kwargs):  # pragma: no branch
                try:
                    results.append(await callback(*args, **kwargs))
                except Exception as e:
                    on_error(e)
        return results

    async def async_all(
        self, *args, on_error: "Callable[[Exception], None] | None" = None, **kwargs
    ) -> bool:
        for callback in self:
            try:
                if not await callback(*args, **kwargs):
                    return False
            except Exception as e:
                if on_error is not None:
                    on_error(e)
                    return False
                raise
        return True

    def call(
        self, *args, on_error: "Callable[[Exception], None] | None" = None, **kwargs
    ) -> list[Any]:
        if on_error is None:
            return [
                callback.call(*args, **kwargs)
                for callback in self
                if callback.condition(*args, **kwargs)
            ]

        results = []
        for callback in self:
            if callback.condition(*args, **kwargs):  # pragma: no branch
                try:
                    results.append(callback.call(*args, **kwargs))
                except Exception as e:
                    on_error(e)
        return results

    def all(self, *args, on_error: "Callable[[Exception], None] | None" = None, **kwargs) -> bool:
        for condition in self:
            try:
                if not condition.call(*args, **kwargs):
                    return False
            except Exception as e:
                if on_error is not None:
                    on_error(e)
                    return False
                raise
        return True

    def visit(self, visitor_fn, *args, **kwargs):
        """Like call() but delegates execution to visitor_fn for each matching callback."""
        for callback in self:
            if callback.condition(*args, **kwargs):
                visitor_fn(callback, *args, **kwargs)

    async def async_visit(self, visitor_fn, *args, **kwargs):
        """Async variant of visit()."""
        for callback in self:
            if callback.condition(*args, **kwargs):
                result = visitor_fn(callback, *args, **kwargs)
                if isawaitable(result):
                    await result


class CallbacksRegistry:
    __slots__ = ("_registry", "has_async_callbacks", "_version")

    def __init__(self) -> None:
        self._registry: dict[str, CallbacksExecutor] = {}
        self.has_async_callbacks: bool = False
        self._version: int = 0

    def __getitem__(self, key: str) -> CallbacksExecutor:
        executor = self._registry.get(key)
        if executor is None:
            executor = CallbacksExecutor()
            executor._registry_ref = self
            self._registry[key] = executor
        return executor

    def __contains__(self, key: str) -> bool:
        return bool(self._registry.get(key))

    def check(self, specs: CallbackSpecList):
        for meta in specs.items:
            if meta.is_convention:
                continue
            self.check_spec(meta, meta.group.build_key(specs))

    def check_spec(self, meta: CallbackSpec, executor_key: str) -> None:
        executor = self._registry.get(executor_key)
        if executor is not None and any(callback.meta == meta for callback in executor.items):
            return

        if meta.names_not_found:
            raise AttrNotFound(
                _("Did not found name '{}' from model or statemachine").format(
                    ", ".join(meta.names_not_found)
                ),
            )
        raise AttrNotFound(
            _("Did not found name '{}' from model or statemachine").format(meta.func)
        )

    def async_or_sync(self, model: Any):
        checked: set[str] = set()
        for executor in self._registry.values():
            for callback in executor.items:
                if callback._iscoro:
                    self.has_async_callbacks = True
                    return
                is_async_for = getattr(type(callback.meta.func), "is_async_for", None)
                if is_async_for is not None and is_async_for(callback.meta.func, model, checked):
                    self.has_async_callbacks = True
                    return
        self.has_async_callbacks = False

    def call(
        self,
        key: str,
        *args,
        on_error: "Callable[[Exception], None] | None" = None,
        **kwargs,
    ) -> list[Any]:
        executor = self._registry.get(key)
        if executor is None:
            return []
        return executor.call(*args, on_error=on_error, **kwargs)

    async def async_call(
        self,
        key: str,
        *args,
        on_error: "Callable[[Exception], None] | None" = None,
        **kwargs,
    ) -> list[Any]:
        executor = self._registry.get(key)
        if executor is None:
            return []
        return await executor.async_call(*args, on_error=on_error, **kwargs)

    def all(
        self,
        key: str,
        *args,
        on_error: "Callable[[Exception], None] | None" = None,
        **kwargs,
    ):
        executor = self._registry.get(key)
        if executor is None:
            return True
        return executor.all(*args, on_error=on_error, **kwargs)

    async def async_all(
        self,
        key: str,
        *args,
        on_error: "Callable[[Exception], None] | None" = None,
        **kwargs,
    ):
        executor = self._registry.get(key)
        if executor is None:
            return True
        return await executor.async_all(*args, on_error=on_error, **kwargs)

    def visit(self, key: str, visitor_fn, *args, **kwargs):
        executor = self._registry.get(key)
        if executor is None:
            return
        executor.visit(visitor_fn, *args, **kwargs)

    async def async_visit(self, key: str, visitor_fn, *args, **kwargs):
        executor = self._registry.get(key)
        if executor is None:
            return
        await executor.async_visit(visitor_fn, *args, **kwargs)

    def str(self, key: str) -> str:
        executor = self._registry.get(key)
        if executor is None:
            return ""
        return str(executor)
