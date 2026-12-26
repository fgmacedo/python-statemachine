"""An instance whose ``__call__`` is ``async def`` is a coroutine function for the engines."""

import functools
import inspect
from types import MethodType

import pytest
from statemachine.engines.async_ import AsyncEngine
from statemachine.signature import SignatureAdapter

from statemachine import State
from statemachine import StateChart


class AsyncCall:
    __name__ = "async_call"

    def __init__(self, result=None):
        self.result = result
        self.calls = 0

    async def __call__(self, user=None):
        self.calls += 1
        return self.result


class InheritedAsyncCall(AsyncCall):
    """Its ``__call__`` comes from the parent class."""


class StaticAsyncCall:
    __name__ = "static_async_call"

    @staticmethod
    async def __call__(user=None):
        """Never awaited."""


class SyncCall:
    __name__ = "sync_call"

    def __call__(self, user=None):
        """Only its signature is used."""


async def async_function(user=None):
    """Never awaited."""


class AsyncMeta(type):
    async def __call__(cls):
        """Never awaited."""


class MadeByAsyncMeta(metaclass=AsyncMeta):
    """Calling it returns a coroutine."""


class CallIsAnInstance:
    __call__ = AsyncCall()


class PartialMethodCall:
    async def method(self, prefix):
        """Never awaited."""

    __call__ = functools.partialmethod(method, "prefix")


class BoundByADescriptor:
    __signature__ = inspect.Signature()

    class Bind:
        def __get__(self, instance, owner):
            return MethodType(async_function, instance)

    __call__ = Bind()


def with_own_call_attribute():
    instance = SyncCall()
    instance.__call__ = async_function  # type: ignore[method-assign]
    return instance


@pytest.mark.parametrize(
    ("func", "expected"),
    [
        (AsyncCall(), True),
        (InheritedAsyncCall(), True),
        (StaticAsyncCall(), True),
        (CallIsAnInstance(), True),
        (PartialMethodCall(), True),
        (BoundByADescriptor(), True),
        (AsyncCall().__call__, True),
        (functools.partial(AsyncCall()), True),
        (functools.partial(AsyncCall().__call__), True),
        (functools.partial(functools.partial(AsyncCall()), user=1), True),
        (MethodType(AsyncCall(), 1), True),
        (MethodType(functools.partial(AsyncCall()), 1), True),
        (functools.partial(async_function), True),
        (functools.update_wrapper(functools.partial(AsyncCall()), async_function), True),
        (MadeByAsyncMeta, True),
        (SyncCall(), False),
        (functools.partial(SyncCall()), False),
        (functools.update_wrapper(SyncCall(), async_function), False),
        (AsyncCall, False),
        (with_own_call_attribute(), False),
        (len, False),
    ],
)
def test_is_coroutine(func, expected):
    SignatureAdapter.from_callable.clear_cache()
    for _ in range(2):
        assert SignatureAdapter.from_callable(func).is_coroutine is expected


WRAPPERS = [lambda func: func, functools.partial]


def by_reference(callback, group):
    class Machine(StateChart):
        a = State(initial=True, **({group: callback} if group == "exit" else {}))
        b = State(final=True, **({group: callback} if group == "enter" else {}))
        go = a.to(b, **({} if group in ("enter", "exit") else {group: callback}))

    return Machine


def by_name(callback, group):
    cls = by_reference("callback", group)
    cls.callback = staticmethod(callback)  # Python 3.14 binds a partial as a method
    return cls


@pytest.mark.parametrize("wrap", WRAPPERS)
@pytest.mark.parametrize("make", [by_reference, by_name])
class TestStatechart:
    @pytest.mark.parametrize(
        ("group", "result", "expected"),
        [
            ("cond", False, {"a"}),
            ("cond", True, {"b"}),
            ("unless", False, {"b"}),
            ("unless", True, {"a"}),
        ],
    )
    async def test_guard(self, make, wrap, group, result, expected):
        sm = make(wrap(AsyncCall(result)), group)()
        await sm.send("go")

        assert sm.configuration_values == expected

    @pytest.mark.parametrize("group", ["before", "on", "after", "enter", "exit"])
    async def test_action(self, make, wrap, group):
        callback = AsyncCall("done")
        sm = make(wrap(callback), group)()
        result = await sm.send("go")

        assert isinstance(sm._engine, AsyncEngine)
        assert callback.calls == 1
        assert result == ("done" if group in ("before", "on") else None)

    def test_without_a_running_loop(self, make, wrap):
        sm = make(wrap(AsyncCall(False)), "cond")()
        sm.send("go")

        assert isinstance(sm._engine, AsyncEngine)
        assert sm.configuration_values == {"a"}
