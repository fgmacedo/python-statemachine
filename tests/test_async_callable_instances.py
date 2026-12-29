"""Callables that return a coroutine without being an ``async def`` function themselves."""

import asyncio
import functools
import inspect
from pathlib import Path
from types import MethodType

import pytest
from statemachine.engines.async_ import AsyncEngine
from statemachine.signature import SignatureAdapter
from statemachine.signature import returns_coroutine

import statemachine
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine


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


def sync_function(user=None):
    """Only its signature is used."""


def run_to_completion(func):
    """Makes a sync function out of an async one that never suspends."""

    @functools.wraps(func)
    def wrapper(user=None):
        try:
            func().send(None)
        except StopIteration as result:
            return result.value

    return wrapper


class WithPartialMethods:
    over_instance = functools.partialmethod(AsyncCall())
    over_static_function = functools.partialmethod(staticmethod(async_function))
    over_sync_instance = functools.partialmethod(SyncCall())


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


class ClassWithWrapped:
    """Calling it returns an instance."""

    __wrapped__ = async_function


class AsyncPartial(functools.partial):
    async def __call__(self, *args, **kwargs):
        return super().__call__(*args, **kwargs)


class PlainPartialSubclass(functools.partial):
    """Inherits partial.__call__ without overriding it."""


class NonCallableWithWrapped:
    __wrapped__ = async_function


def cyclic_wrapped():
    wrapper = functools.lru_cache(sync_function)
    wrapper.__wrapped__ = wrapper
    return wrapper


def cyclic_call():
    class Loop:
        pass

    Loop.__call__ = Loop()  # type: ignore[method-assign]
    return Loop()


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
        (staticmethod(async_function), True),
        (functools.lru_cache(async_function), True),
        (functools.lru_cache(staticmethod(async_function)), True),
        (functools.lru_cache(functools.partial(async_function)), True),
        (functools.partial(functools.lru_cache(async_function)), True),
        (MethodType(functools.lru_cache(async_function), 1), True),
        (WithPartialMethods().over_instance, True),
        (WithPartialMethods().over_static_function, True),
        (functools.partial(WithPartialMethods().over_instance), True),
        (WithPartialMethods().over_sync_instance, False),
        (AsyncPartial(sync_function), True),
        (PlainPartialSubclass(async_function), True),
        (PlainPartialSubclass(sync_function), False),
        (staticmethod(sync_function), False),
        (functools.lru_cache(sync_function), False),
        (run_to_completion(async_function), False),
        (functools.lru_cache(run_to_completion(async_function)), False),
        (ClassWithWrapped, False),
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


@pytest.mark.parametrize(
    "obj",
    [
        NonCallableWithWrapped(),
        classmethod(async_function),
        cyclic_wrapped(),
        cyclic_call(),
    ],
)
def test_returns_coroutine_false_for_non_callables_and_cycles(obj):
    assert returns_coroutine(obj) is False


WRAPPERS = [lambda func: func, functools.partial, staticmethod, functools.lru_cache]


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


def by_name_on_the_model(callback, group):
    class Model:
        """Holds the callback and the state."""

    model = Model()
    model.callback = callback
    return functools.partial(by_reference("callback", group), model)


def test_function_that_runs_the_coroutine_stays_sync():
    sm = by_reference(run_to_completion(AsyncCall(False)), "cond")()
    sm.send("go")

    assert not isinstance(sm._engine, AsyncEngine)
    assert sm.configuration_values == {"a"}


@pytest.mark.parametrize("wrap", WRAPPERS)
@pytest.mark.parametrize("make", [by_reference, by_name, by_name_on_the_model])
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


async def _async_result(value, ctx=None):
    return value


INVOKE_CALLABLES = [
    pytest.param(lambda value: AsyncCall(value), id="instance"),
    pytest.param(lambda value: functools.partial(AsyncCall(value)), id="partial-instance"),
    pytest.param(
        lambda value: staticmethod(functools.partial(_async_result, value)),
        id="staticmethod",
    ),
]


def _handler_class(run):
    # Python 3.14 binds a partial that is a class attribute as a method.
    if isinstance(run, functools.partial):
        run = staticmethod(run)
    return type("Handler", (), {"run": run})


def _handler_instance(run):
    handler = _handler_class(None)()
    handler.run = run
    return handler


@pytest.mark.parametrize("make_callable", INVOKE_CALLABLES)
@pytest.mark.parametrize("result", [False, True])
@pytest.mark.parametrize("make_handler", [_handler_class, _handler_instance])
async def test_run_of_an_invoke_handler(make_callable, result, make_handler):
    received = []

    class Job(StateChart):
        loading = State(initial=True, invoke=make_handler(make_callable(result)))
        ready = State(final=True)
        done_invoke_loading = loading.to(ready, on="receive")

        async def receive(self, data=None):
            received.append(data)

    sm = Job()
    await sm.activate_initial_state()
    for _ in range(100):
        if sm.is_terminated:
            break
        await asyncio.sleep(0.01)

    assert received == [result]


@pytest.mark.parametrize("make_callable", INVOKE_CALLABLES)
@pytest.mark.parametrize("make_handler", [_handler_class, _handler_instance])
async def test_run_of_an_invoke_handler_selects_the_async_engine(make_callable, make_handler):
    received = []

    class Job(StateMachine):
        loading = State(initial=True, invoke=make_handler(make_callable(True)))
        ready = State(final=True)
        done_invoke_loading = loading.to(ready, on="receive")

        def receive(self, data=None):
            received.append(data)

    sm = Job()
    assert type(sm._engine) is AsyncEngine
    await sm.activate_initial_state()
    for _ in range(100):
        if sm.is_terminated:
            break
        await asyncio.sleep(0.01)

    assert received == [True]


def test_only_the_signature_module_asks_inspect_about_coroutine_functions():
    modules = Path(statemachine.__file__).parent.rglob("*.py")
    assert [m.name for m in modules if "iscoroutinefunction" in m.read_text("utf-8")] == [
        "signature.py"
    ]
