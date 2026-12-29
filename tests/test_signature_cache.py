"""Two callables share a cached ``SignatureAdapter`` only when both are called the same way."""

import functools
import gc
import inspect
import sys
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from types import MethodType

import pytest
from statemachine.dispatcher import callable_method
from statemachine.io import load
from statemachine.signature import SignatureAdapter

from statemachine import State
from statemachine import StateChart
from statemachine import registry
from statemachine import signature


@pytest.fixture(autouse=True)
def _clear_cache():
    SignatureAdapter.from_callable.clear_cache()


def call(func, *args, **kwargs):
    return callable_method(func)(*args, **kwargs)


def make_statechart(is_async):
    if is_async:

        async def prepare_event(self):
            return {"value": 1}
    else:

        def prepare_event(self):  # type: ignore[misc]
            return {"value": 1}

    a = State(initial=True)
    b = State(final=True)

    def on_go(self, value=0):
        return value

    namespace = {
        "a": a,
        "b": b,
        "go": a.to(b),
        "on_go": on_go,
        "prepare_event": prepare_event,
        "catch_errors_as_events": False,
    }
    return type("Machine", (StateChart,), namespace)


def make_coroutine_pair():
    def variant(is_async):
        if is_async:

            async def callback(self):
                return 1
        else:

            def callback(self):  # type: ignore[misc]
                return 1

        return callback

    return variant(False), variant(True)


class TestSameNameDifferentCallable:
    @pytest.mark.parametrize("order", [(False, True), (True, False)], ids=["sync", "async"])
    async def test_statecharts_with_sync_and_async_callback(self, order):
        for is_async in order:
            result = make_statechart(is_async)().send("go")
            assert (await result if inspect.isawaitable(result) else result) == 1

    @pytest.mark.parametrize("first", [0, 1])
    @pytest.mark.parametrize("bound", [False, True])
    def test_coroutine_ness(self, first, bound):
        pair = make_coroutine_pair()
        for index in (first, 1 - first):
            func = MethodType(pair[index], object()) if bound else pair[index]
            assert SignatureAdapter.from_callable(func).is_coroutine is bool(index)

    @pytest.mark.parametrize("first", [0, 1])
    def test_parameter_kinds(self, first):
        lambdas = [lambda a, b=0: (a, b), lambda a, *, b=0: (a, b)]

        for index in (first, 1 - first):
            assert call(lambdas[index], 1, 2) == [(1, 2), (1, 0)][index]

    def test_positional_only(self):
        plain, positional_only = [lambda event: event, lambda event, /: event]

        assert call(plain, event="go") == "go"
        assert call(positional_only, "content", event="go") == "content"

    def test_local_variable_is_not_a_parameter(self):
        def variant(is_parameter):
            if is_parameter:

                def callback(a, b=0):
                    return a, b
            else:

                def callback(a):  # type: ignore[misc]
                    b = 9
                    return a, b

            return callback

        assert call(variant(True), 1, 2) == (1, 2)
        assert call(variant(False), 1, 2) == (1, 9)

    def test_star_args_is_not_a_plain_parameter(self):
        plain, variadic = [lambda items: items, lambda *items: items]

        assert call(plain, 1, 2) == 1
        assert call(variadic, 1, 2) == (1, 2)

    def test_functions_behind_the_same_decorator(self):
        def decorator(func):
            @functools.wraps(func)
            def wrapper(*args, **kwargs):
                return func(*args, **kwargs)

            return wrapper

        def variant(name):
            if name == "source":

                @decorator
                def callback(source):
                    return source
            else:

                @decorator
                def callback(target):
                    return target

            return callback

        assert call(variant("source"), source="a", target="b") == "a"
        assert call(variant("target"), source="a", target="b") == "b"

    def test_sync_wrapper_around_a_coroutine_function(self):
        async def callback(a):
            """Never awaited: the wrapper replaces it."""

        @functools.wraps(callback)
        def wrapper(a):
            return a

        assert SignatureAdapter.from_callable(callback).is_coroutine is True
        assert SignatureAdapter.from_callable(wrapper).is_coroutine is False
        assert call(wrapper, 1) == 1

    def test_partial_does_not_share_with_its_function(self):
        def callback(a, b=0):
            return a, b

        assert call(callback, 1, 2) == (1, 2)
        assert call(functools.partial(callback, 5), 6) == (5, 6)
        assert call(functools.partial(callback, a=5), 6) == (5, 0)
        assert call(callback, 1, 2) == (1, 2)

    def test_explicit_signature(self):
        def variant(name):
            def callback(**kwargs):
                return kwargs

            parameter = inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY)
            callback.__signature__ = inspect.Signature([parameter])
            return callback

        assert call(variant("source"), source="a", target="b") == {"source": "a"}
        assert call(variant("target"), source="a", target="b") == {"target": "b"}

    def test_explicit_signature_on_bound_method_strips_self(self):
        class Model:
            def method(self, a):
                return a

        Model.method.__signature__ = inspect.signature(Model.method)

        assert list(SignatureAdapter.from_callable(Model().method).parameters) == ["a"]
        assert call(Model().method, 1, 2) == 1
        assert call(Model().method, 1, a=2) == 2

    def test_none_signature_and_non_callable_with_signature(self):
        def callback(a):
            return a

        callback.__signature__ = None  # type: ignore[attr-defined]
        assert list(SignatureAdapter.from_callable(callback).parameters) == ["a"]
        assert call(callback, 42) == 42

        class NotCallable:
            __signature__ = inspect.Signature()

        with pytest.raises(TypeError, match="not a callable"):
            SignatureAdapter.from_callable(NotCallable())

    def test_replaced_code_is_noticed(self):
        """Hot reload tools update a function in place by replacing its code."""

        def callback(a):
            return a

        def reloaded(b, c):
            return b, c

        part = functools.partial(callback)
        wrapped = functools.update_wrapper(functools.partial(callback), callback)
        assert call(callback, 1) == 1
        assert call(part, 1) == 1
        assert call(wrapped, 1) == 1
        callback.__code__ = reloaded.__code__
        assert call(callback, 1, 2) == (1, 2)
        assert call(part, 1, 2) == (1, 2)
        assert call(wrapped, 1, 2) == (1, 2)


def make_scxml_statechart():
    return load(
        """
        <scxml xmlns="http://www.w3.org/2005/07/scxml" version="1.0" datamodel="python">
          <datamodel><data id="x" expr="1"/></datamodel>
          <state id="a">
            <onentry><log expr="x"/></onentry>
            <transition event="go" cond="x == 1" target="b"/>
          </state>
          <state id="b"/>
        </scxml>
        """,
        format="scxml",
    )


def make_invoke_statechart():
    class Handler:
        def run(self, ctx):
            """Finishes at once."""

    class Machine(StateChart):
        a = State(initial=True, invoke=[Handler])
        b = State()
        go = a.to(b) | b.to(a)

    return Machine


def make_partialmethod_statechart():
    class Machine(StateChart):
        a = State(initial=True)
        b = State()
        go = a.to(b) | b.to(a)

        def log(self, prefix, event):
            """Only its signature is used."""

        on_go = functools.partialmethod(log, "prefix")

    return Machine


class TestReuse:
    def test_methods_of_every_instance_share_one_adapter(self):
        class Model:
            __slots__ = ()

            def method(self, a):
                """Only its signature is used."""

        adapter = SignatureAdapter.from_callable(Model().method)

        assert SignatureAdapter.from_callable(Model().method) is adapter
        assert list(adapter.parameters) == ["a"]
        assert list(SignatureAdapter.from_callable(Model.method).parameters) == ["self", "a"]

    def test_partials_created_on_every_access(self):
        class Model:
            def method(self, a, b, c=0):
                return a, b, c

            method_with_a = functools.partialmethod(method, 1)

        model = Model()
        adapter = SignatureAdapter.from_callable(model.method_with_a)

        assert SignatureAdapter.from_callable(Model().method_with_a) is adapter
        assert SignatureAdapter.from_callable(functools.partial(model.method, 9)) is adapter
        assert SignatureAdapter.from_callable(functools.partial(model.method, a=9)) is not adapter
        assert call(model.method_with_a, 2, 3) == (1, 2, 3)
        assert call(functools.partial(model.method, b=5), a=1, c=3) == (1, 5, 3)
        assert call(functools.partial(model.method, c=5), a=1, b=3) == (1, 3, 5)
        assert call(functools.partial(model.method, c=5), 1, 3) == (1, 3, 5)

    @pytest.mark.skipif(not hasattr(functools, "Placeholder"), reason="Python 3.14+")
    def test_partial_with_a_placeholder(self):
        def callback(a, b):
            return a, b

        assert call(functools.partial(callback, 1, 2), 3) == (1, 2)
        part = functools.partial(callback, functools.Placeholder, 2)
        assert call(part, 3) == (3, 2)

    def test_partial_updated_from_its_function(self):
        def callback(a, b=0):
            return a, b

        part = functools.partial(callback, 1)
        functools.update_wrapper(part, callback)

        assert list(SignatureAdapter.from_callable(functools.partial(callback, 1)).parameters) == [
            "b"
        ]
        adapter = SignatureAdapter.from_callable(part)
        assert list(adapter.parameters) == list(inspect.signature(part).parameters) == ["a", "b"]
        assert SignatureAdapter.from_callable(part) is adapter

    def test_instances_of_a_callable_class(self):
        adapter = SignatureAdapter.from_callable(Greeter())

        assert SignatureAdapter.from_callable(Greeter()) is adapter
        assert SignatureAdapter.from_callable(Greeter().__call__) is not adapter

    def test_partial_of_a_function_and_of_its_method(self):
        unbound = functools.partial(Greeter.__call__)
        bound = functools.partial(Greeter().__call__)

        assert adapted(unbound) == inspected(unbound)
        assert adapted(bound) == inspected(bound)
        assert adapted(unbound) == inspected(unbound)

    def test_partial_subclass_with_a_call_method(self):
        def callback(a, b, c):
            """Only its signature is used."""

        for func in (PartialGreeter(callback, 1), PartialGreeter(callback, 1, 2)):
            assert adapted(func) == inspected(func)

    @pytest.mark.parametrize(
        "make_class",
        [make_scxml_statechart, make_invoke_statechart, make_partialmethod_statechart],
    )
    def test_second_machine_inspects_nothing(self, make_class, monkeypatch):
        inspected = []
        original = signature.returns_coroutine

        def spy(func):
            inspected.append(func)
            return original(func)

        cls = make_class()
        monkeypatch.setattr(signature, "returns_coroutine", spy)
        cls()
        assert inspected
        inspected.clear()
        cls()

        assert inspected == []


class Greeter:
    def __call__(self, name):
        return name


class SignedGreeter(Greeter):
    def __init__(self, name):
        self.__signature__ = inspect.Signature(
            [inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY)]
        )


class StaticGreeter:
    @staticmethod
    def __call__(name, greeting="hi"):
        return greeting, name


class PartialGreeter(functools.partial):
    def __call__(self, *args, **kwargs):
        return super().__call__(*args, **kwargs)


class UnhashableGreeter(Greeter):
    __slots__ = ()
    __hash__ = None  # type: ignore[assignment]

    def __eq__(self, other):
        return self is other

    def method(self, name):
        return name


class TestKindsOfCallable:
    @pytest.mark.parametrize(
        "func",
        [
            Greeter(),
            SignedGreeter("other"),
            StaticGreeter(),
            PartialGreeter(lambda a, b: a, 1),
            UnhashableGreeter(),
            UnhashableGreeter().method,
            MethodType(Greeter(), "name"),
            [].append,
            len,
            Greeter,
        ],
        ids=lambda func: type(func).__name__,
    )
    def test_same_parameters_as_inspect(self, func):
        for _ in range(2):
            adapter = SignatureAdapter.from_callable(func)
            assert list(adapter.parameters) == list(inspect.signature(func).parameters)
            assert adapter.is_coroutine is False

    def test_equal_instances_do_not_share(self):
        class Equal:
            def __eq__(self, other):
                return isinstance(other, Equal)

            def __hash__(self):
                return 1

        class First(Equal):
            def __call__(self, a):
                """Only its signature is used."""

        class Second(Equal):
            def __call__(self, b):
                """Only its signature is used."""

        assert First() == Second()
        assert hash(First()) == hash(Second())
        assert list(SignatureAdapter.from_callable(First()).parameters) == ["a"]
        assert list(SignatureAdapter.from_callable(Second()).parameters) == ["b"]


def signed(instance):
    instance.__signature__ = inspect.Signature(
        [inspect.Parameter("other", inspect.Parameter.KEYWORD_ONLY)]
    )
    return instance


def wrapping(instance):
    return functools.update_wrapper(instance, lambda other: other)


def function_like(instance):
    def like(other, another=1):
        """Only its signature is used."""

    for name in ("__name__", "__code__", "__defaults__", "__kwdefaults__", "__annotations__"):
        setattr(instance, name, getattr(like, name))
    return instance


def with_own_call(instance):
    instance.__call__ = FirstOther().method
    return instance


def with_partialmethod(instance):
    name = "__partialmethod__" if sys.version_info >= (3, 13) else "_partialmethod"
    setattr(instance, name, functools.partialmethod(lambda self, a, b: a, 1))
    return instance


class FirstOther:
    def method(self, other):
        """Only its signature is used."""


class StaticCall(Greeter):
    __call__ = staticmethod(Greeter.__call__)  # type: ignore[assignment]


def inspected(func):
    parameters = inspect.signature(func).parameters.values()
    return [(p.name, p.kind) for p in parameters], inspect.iscoroutinefunction(func)


def adapted(func):
    adapter = SignatureAdapter.from_callable(func)
    return [(p.name, p.kind) for p in adapter.parameters.values()], adapter.is_coroutine


class TestInstancesThatShareTheirCallMethod:
    @pytest.mark.parametrize("wrap", [lambda func: func, functools.partial])
    @pytest.mark.parametrize(
        "customize",
        [
            signed,
            wrapping,
            function_like,
            with_own_call,
            with_partialmethod,
            lambda instance: StaticCall(),
        ],
    )
    def test_same_as_inspect_after_another_instance(self, customize, wrap):
        plain, custom = wrap(Greeter()), wrap(customize(Greeter()))

        assert adapted(plain) == inspected(plain)
        assert adapted(custom) == inspected(custom)
        assert adapted(plain) == inspected(plain)

    def test_call_attribute_of_the_instance_is_not_its_call_method(self):
        class Alias:
            __call__ = FirstOther.method

        for func in (with_own_call(Greeter()), Alias()):
            assert adapted(func) == inspected(func)

    def test_descriptor_is_not_taken_for_its_parent_class(self):
        class Descriptor(Greeter):
            def __get__(self, instance, owner):
                """Its presence changes how `inspect` reads the instance."""

        descriptor = Descriptor()
        SignatureAdapter.from_callable(Greeter())
        try:
            expected = inspected(descriptor)
        except ValueError:
            with pytest.raises(ValueError, match="signature"):
                SignatureAdapter.from_callable(descriptor)
        else:  # pragma: no cover
            assert adapted(descriptor) == expected

    @pytest.mark.skipif(not hasattr(inspect, "markcoroutinefunction"), reason="Python 3.12+")
    @pytest.mark.parametrize("order", [(False, True), (True, False)], ids=["sync", "async"])
    async def test_guard_marked_as_coroutine_function(self, order):
        class Middleware:
            __name__ = "middleware"

            def __init__(self, inner):
                self.inner = inner
                if inspect.iscoroutinefunction(inner):
                    inspect.markcoroutinefunction(self)

            def __call__(self, x):
                return self.inner(x)

        def guard(x):
            return x == 1

        async def async_guard(x):
            return x == 1

        for is_async in order:

            class Machine(StateChart):
                a = State(initial=True)
                b = State(final=True)
                go = a.to(b, cond=Middleware(async_guard if is_async else guard))

            sm = Machine()
            for x, expected in ((2, {"a"}), (1, {"b"})):
                result = sm.send("go", x=x)
                if inspect.isawaitable(result):
                    await result
                assert sm.configuration_values == expected


class TestCacheDoesNotKeepObjectsAlive:
    def test_dropped_statecharts_are_collected(self, monkeypatch):
        # The registry of statecharts keeps the last class of each qualified name.
        monkeypatch.setattr(registry, "_REGISTRY", {})

        refs = []
        for _ in range(50):
            cls = make_statechart(is_async=False)

            def callback(self, klass: cls = cls, *, other=cls) -> cls:
                """Its default values and annotations refer to its own class."""

            callback.__signature__ = inspect.signature(callback)
            cls.callback = callback
            SignatureAdapter.from_callable(cls.callback)
            SignatureAdapter.from_callable(cls.__new__(cls).callback)
            SignatureAdapter.from_callable(functools.partial(callback, None))
            assert cls().send("go") == 1
            refs.extend([weakref.ref(cls), weakref.ref(callback), weakref.ref(cls.on_go)])

        del cls, callback
        registry._REGISTRY.clear()
        gc.collect()

        assert [ref for ref in refs if ref() is not None] == []

    def test_adapters_go_away_with_the_function(self):
        def callback(a):
            """Only its signature is used."""

        refs = [
            weakref.ref(SignatureAdapter.from_callable(callback)),
            weakref.ref(SignatureAdapter.from_callable(MethodType(callback, object()))),
        ]
        assert None not in [ref() for ref in refs]

        del callback
        gc.collect()

        assert [ref() for ref in refs] == [None, None]


def test_concurrent_use_while_functions_are_dropped():
    barrier = threading.Barrier(8)

    def shared(a):
        """Only its signature is used."""

    def wrong_adapters(index):
        barrier.wait(timeout=5)
        wrong = []
        for i in range(300):
            name = f"p{index}_{i}"
            func = eval(f"lambda {name}: {name}")
            for callback, expected in ((func, [name]), (shared, ["a"])):
                parameters = list(SignatureAdapter.from_callable(callback).parameters)
                if parameters != expected:  # pragma: no cover
                    wrong.append((expected, parameters))
        return wrong

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(wrong_adapters, index) for index in range(8)]
        results = [future.result(timeout=30) for future in futures]

    assert results == [[]] * 8
