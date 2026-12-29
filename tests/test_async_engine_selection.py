"""Async engine selection for guards, properties, copy/pickle, invoke, and IO documents."""

import asyncio
import gc
import json
import pickle
from copy import deepcopy
from functools import cached_property
from functools import partial
from functools import partialmethod
from inspect import isawaitable
from inspect import signature
from unittest.mock import AsyncMock

import pytest
from statemachine.engines.async_ import AsyncEngine
from statemachine.engines.sync import SyncEngine
from statemachine.io import load

from statemachine import State
from statemachine import StateChart


class Guards:
    level = 3

    def ready(self):
        return True

    def not_ready(self):
        return False

    async def is_locked(self):
        return True

    async def is_open(self):
        return False

    async def count(self):
        return 1

    @property
    async def is_async_locked(self):
        return True

    @property
    async def is_async_open(self):
        return False

    @staticmethod
    async def static_open():
        return False

    @classmethod
    async def class_open(cls):
        return False

    partial_open = partialmethod(is_open)


class SyncGuards:
    def ready(self):
        return True


@pytest.fixture()
def recwarn(recwarn):
    """Record only the warnings of the test, not those of garbage earlier tests left behind."""
    gc.collect()
    gc.collect()
    recwarn.clear()
    return recwarn


def statechart_with(**guard):
    class Door(StateChart):
        closed = State(initial=True)
        opened = State(final=True)
        go = closed.to(opened, **guard)

    return Door


def document(fmt="yaml", trusted=False, **guard):
    transition = {"event": "go", "target": "opened", **guard}
    states = {"closed": {"initial": True, "transitions": [transition]}, "opened": {}}
    text = json.dumps({"name": "Door", "states": states})
    return load(text, format=fmt, trusted=trusted, validate=True)


def send_go(create, *, running_loop):
    async def run():
        sm = create()
        for step in (sm.activate_initial_state, lambda: sm.send("go")):
            value = step()
            if isawaitable(value):
                await value
        return sm

    if running_loop:
        return asyncio.run(run())
    sm = create()
    sm.send("go")
    return sm


@pytest.fixture(params=[False, True], ids=["sync-caller", "running-loop"])
def running_loop(request):
    return request.param


def assert_guard(create, *, engine, passes, running_loop):
    sm = send_go(create, running_loop=running_loop)
    assert type(sm._engine) is engine
    assert list(sm.configuration_values) == ["opened" if passes else "closed"]


EXPRESSIONS = [
    ("is_locked", True),
    ("is_open", False),
    ("not is_locked", False),
    ("!is_open", True),
    ("ready and not is_locked", False),
    ("not is_locked and ready", False),
    ("not is_locked or not ready", False),
    ("is_open or not_ready", False),
    ("not_ready or is_open", False),
    ("not_ready or is_locked", True),
    ("ready and (not_ready or (ready and not is_locked))", False),
    ("ready and (not_ready or (ready and is_locked))", True),
    ("count == 1", True),
    ("count != 1", False),
    ("level > count", True),
    ("level < count", False),
    ("1 < count <= 3", False),
    ("0 < count <= 3", True),
    ("In('closed') and is_open", False),
    ("True and is_open", False),
    ("is_async_locked", True),
    ("is_async_open", False),
    ("not is_async_locked", False),
]


class TestDeclaredGuards:
    @pytest.mark.parametrize(("expression", "passes"), EXPRESSIONS)
    @pytest.mark.parametrize("slot", ["cond", "unless"])
    def test_expression_with_an_async_part(self, expression, passes, slot, running_loop):
        cls = statechart_with(**{slot: expression})
        assert_guard(
            lambda: cls(Guards()),
            engine=AsyncEngine,
            passes=passes if slot == "cond" else not passes,
            running_loop=running_loop,
        )

    @pytest.mark.parametrize("owner", ["model", "listener", "machine"])
    def test_async_guard_of_each_owner(self, owner, running_loop):
        cls = statechart_with(cond="not is_locked")
        if owner == "machine":
            cls = type("GuardedDoor", (Guards, cls), {})
        kwargs = {"model": {"model": Guards()}, "listener": {"listeners": [Guards()]}}
        assert_guard(
            lambda: cls(**kwargs.get(owner, {})),
            engine=AsyncEngine,
            passes=False,
            running_loop=running_loop,
        )

    def test_same_name_sync_on_model_and_async_on_listener(self, running_loop):
        class AsyncReady:
            async def ready(self):
                return False

        cls = statechart_with(cond="ready")
        assert_guard(
            lambda: cls(SyncGuards(), listeners=[AsyncReady()]),
            engine=AsyncEngine,
            passes=False,
            running_loop=running_loop,
        )

    def test_async_property_given_as_object(self, running_loop):
        class Door(StateChart):
            closed = State(initial=True)
            opened = State(final=True)

            @property
            async def is_open(self):
                return False

            go = closed.to(opened, cond=is_open)

        assert_guard(Door, engine=AsyncEngine, passes=False, running_loop=running_loop)

    def test_async_property_not_called_during_init(self, recwarn):
        reads = []

        class Model:
            @property
            async def is_open(self):
                reads.append("read")
                return False

        sm = statechart_with(cond="is_open")(Model())
        assert type(sm._engine) is AsyncEngine
        assert reads == []
        sm.send("go")
        assert reads == ["read"]
        gc.collect()
        assert [str(w.message) for w in recwarn] == []

    def test_async_property_ignored_for_convention_without_calling_getter(self, recwarn):
        reads = []

        class Model:
            @property
            async def on_enter_opened(self):
                reads.append("read")
                return True

        sm = statechart_with()(Model())
        assert type(sm._engine) is SyncEngine
        sm.send("go")
        assert reads == []
        gc.collect()
        assert [str(w.message) for w in recwarn] == []

    def test_ambiguous_convention_async_property_not_called_during_init(self, recwarn):
        reads = []

        class AmbiguousDoor(StateChart):
            closed = State(initial=True)
            opened = State(final=True)
            enter_opened = closed.to(opened)

            @property
            async def on_enter_opened(self):
                reads.append("machine")
                return True

        class Model:
            @property
            async def on_enter_opened(self):
                reads.append("model")
                return True

        sm = AmbiguousDoor(Model())
        assert type(sm._engine) is SyncEngine
        sm.send("enter_opened")
        assert reads == []
        gc.collect()
        assert [str(w.message) for w in recwarn] == []

    def test_scoped_nested_async_guard(self, running_loop):
        class NestedDoor(StateChart):
            class active(State.Compound):
                closed = State(initial=True)
                opened = State(final=True)
                go = closed.to(opened, cond="not is_locked")

                async def is_locked(self):
                    return True

            done = State(final=True)
            done_state_active = active.to(done)

        sm = send_go(NestedDoor, running_loop=running_loop)
        assert type(sm._engine) is AsyncEngine
        assert "closed" in sm.configuration_values

    @pytest.mark.parametrize(
        "expression", ["ready", "not not_ready", "ready and level > 2", "In('closed')"]
    )
    def test_sync_guards_keep_sync_engine(self, expression, running_loop):
        cls = statechart_with(cond=expression)
        assert_guard(
            lambda: cls(Guards()), engine=SyncEngine, passes=True, running_loop=running_loop
        )


class CopiedDoor(StateChart):
    closed = State(initial=True)
    opened = State(final=True)
    go = closed.to(opened, cond="ready")


class AsyncNotReady:
    async def ready(self):
        return False


@pytest.mark.parametrize(
    "copy", [deepcopy, lambda sm: pickle.loads(pickle.dumps(sm))], ids=["deepcopy", "pickle"]
)
def test_copy_sees_async_guard_of_listener(copy, running_loop):
    assert_guard(
        lambda: copy(CopiedDoor(SyncGuards(), listeners=[AsyncNotReady()])),
        engine=AsyncEngine,
        passes=False,
        running_loop=running_loop,
    )


class TestRestrictedDocumentGuards:
    @pytest.mark.parametrize("fmt", ["json", "yaml"])
    @pytest.mark.parametrize("slot", ["cond", "unless"])
    @pytest.mark.parametrize(
        ("expression", "passes"),
        [
            *EXPRESSIONS[:3],
            *EXPRESSIONS[4:],
            ("static_open", False),
            ("class_open", False),
            ("partial_open", False),
            ("count + 1 == 2", True),
            ("1 + count == 3", False),
            ("-count == -1", True),
            ("[0, 7][count] == 7", True),
            ("[count, 2] == [1, 2]", True),
            ("(count, 2) == (1, 2)", True),
            ("{count} == {1}", True),
            ("{'n': count} == {'n': 1}", True),
            ("count.real == 2", False),
        ],
    )
    def test_restricted_async_guard(self, fmt, slot, expression, passes, running_loop):
        cls = document(fmt, **{slot: expression})
        assert_guard(
            lambda: cls(Guards()),
            engine=AsyncEngine,
            passes=passes if slot == "cond" else not passes,
            running_loop=running_loop,
        )

    def test_list_of_guards(self, running_loop):
        cls = document(cond=["level > 2", "is_async_open"])
        assert_guard(
            lambda: cls(Guards()), engine=AsyncEngine, passes=False, running_loop=running_loop
        )

    @pytest.mark.parametrize("name", ["ready", "level", "not _private"])
    def test_restricted_sync_names_keep_sync_engine(self, name, running_loop):
        cls = document(cond=name)
        assert_guard(
            lambda: cls(Guards()),
            engine=SyncEngine,
            passes=name != "not _private",
            running_loop=running_loop,
        )

    def test_trusted_document_keeps_sync_engine_without_async_callback(self, running_loop):
        cls = document(trusted=True, cond="level > 1")
        assert_guard(
            lambda: cls(Guards()), engine=SyncEngine, passes=True, running_loop=running_loop
        )

    def test_callable_without_signature_deferred_until_guard_runs(self):
        class Unreadable:
            __signature__ = "not a signature"

            def __call__(self):
                """Never called."""

        model = Guards()
        model.allowed = Unreadable()
        sm = document(cond="allowed")(model)
        assert type(sm._engine) is SyncEngine
        sm.send("go")
        assert list(sm.configuration_values) == ["closed"]

    def test_payload_name_keeps_sync_engine(self):
        sm = document(cond="amount > 1")(Guards())
        assert type(sm._engine) is SyncEngine
        sm.send("go", amount=2)
        assert list(sm.configuration_values) == ["opened"]

    @pytest.mark.parametrize("decorator", [property, cached_property])
    @pytest.mark.parametrize("stored", [False, True])
    @pytest.mark.parametrize("expression", ["allowed", "allowed and True"])
    def test_property_read_only_when_guard_runs(self, decorator, stored, expression):
        reads = []

        def allowed(self):
            reads.append("read")
            return True

        descriptor = decorator(allowed)
        model_class = type("Model", (), {"allowed": descriptor})
        if decorator is cached_property:
            descriptor.__set_name__(model_class, "allowed")
        model = model_class()
        if stored:
            vars(model)["allowed"] = True

        sm = document(cond=expression)(model)
        assert reads == []
        sm.send("go")
        assert list(sm.configuration_values) == ["opened"]

    def test_error_reading_model_deferred_to_guard(self):
        class NotLoaded(Exception):
            pass

        class Model:
            state = None

            def __getattr__(self, name):
                raise NotLoaded(name) if name == "amount" else AttributeError(name)

        model = Model()
        sm = document(cond="amount > 1")(model)
        assert type(sm._engine) is SyncEngine
        model.amount = 2
        sm.send("go")
        assert list(sm.configuration_values) == ["opened"]

    @pytest.mark.parametrize("expression", ["count_now + 1", "-count_now", "[count_now][0] + 1"])
    def test_value_expression_never_stores_coroutine(self, expression):
        class Model:
            x = 0

            @property
            async def count_now(self):
                return 1

        text = json.dumps(
            {
                "states": {
                    "a": {
                        "initial": True,
                        "transitions": [
                            {
                                "event": "go",
                                "target": "b",
                                "on": [{"assign": {"location": "x", "expr": expression}}],
                            },
                            {"event": "error.execution", "target": "failed"},
                        ],
                    },
                    "b": {"transitions": [{"event": "error.execution", "target": "failed"}]},
                    "failed": {},
                },
            }
        )
        sm = load(text, format="json", validate=True)(Model())
        sm.send("go")
        assert sm.model.x == 0
        assert list(sm.configuration_values) == ["failed"]

    def test_async_callable_behind_getattr_not_called(self, running_loop):
        called = []

        class Target:
            async def is_locked(self):
                called.append(True)
                return True

        class Proxy:
            state = None

            def __getattr__(self, name):
                return getattr(Target(), name)

        cls = document(cond="not is_locked")
        assert_guard(
            lambda: cls(Proxy()), engine=SyncEngine, passes=False, running_loop=running_loop
        )
        assert called == []

    def test_async_property_behind_getattr_no_coroutine_leak(self, running_loop, recwarn):
        class Proxy:
            state = None

            def __getattr__(self, name):
                return getattr(Guards(), name)

        cls = document(cond="not is_async_locked")
        assert_guard(
            lambda: cls(Proxy()), engine=AsyncEngine, passes=False, running_loop=running_loop
        )
        gc.collect()
        assert [str(w.message) for w in recwarn] == []

    def test_partialmethod_wrapping_descriptors(self, running_loop):
        class Model:
            @classmethod
            async def class_check(cls, flag):
                return flag

            @staticmethod
            async def static_check(flag):
                return flag

            async def method_check(self, a, b):
                return a and b

            from_classmethod = partialmethod(class_check, False)
            from_staticmethod = partialmethod(static_check, False)
            nested = partialmethod(partialmethod(method_check, True), False)

        for attr in ("from_classmethod", "from_staticmethod", "nested"):
            cls = document(cond=attr)
            assert_guard(
                lambda cls=cls: cls(Model()),
                engine=AsyncEngine,
                passes=False,
                running_loop=running_loop,
            )

    def test_async_mock_and_same_name_sync_async_classes(self, running_loop):
        def make_model(is_async):
            if is_async:

                class AsyncM:
                    async def allowed(self):
                        return False

                AsyncM.allowed.__qualname__ = "M.allowed"
                return AsyncM()

            class SyncM:
                def allowed(self):
                    return True

            SyncM.allowed.__qualname__ = "M.allowed"
            return SyncM()

        cls = document(cond="allowed")
        assert_guard(
            lambda: cls(make_model(False)),
            engine=SyncEngine,
            passes=True,
            running_loop=running_loop,
        )
        assert_guard(
            lambda: cls(make_model(True)),
            engine=AsyncEngine,
            passes=False,
            running_loop=running_loop,
        )

        class MockModel(Guards):
            allowed = AsyncMock(return_value=False)

        assert_guard(
            lambda: cls(MockModel()),
            engine=AsyncEngine,
            passes=False,
            running_loop=running_loop,
        )

        instance_mock = Guards()
        instance_mock.allowed = AsyncMock(return_value=False)
        assert_guard(
            lambda: cls(instance_mock),
            engine=SyncEngine,
            passes=False,
            running_loop=running_loop,
        )
        instance_mock.allowed.assert_not_called()

    def test_async_callable_instance_in_restricted_guard_and_property(self, running_loop):
        class AsyncCheck:
            __name__ = "async_check"

            async def __call__(self, *args):
                return False

        class Model:
            check = AsyncCheck()
            prop = property(AsyncCheck())

        for expr in ("check", "prop"):
            cls = document(cond=expr)
            assert_guard(
                lambda cls=cls: cls(Model()),
                engine=AsyncEngine,
                passes=False,
                running_loop=running_loop,
            )

    def test_private_and_protected_names_never_inspected_on_model(self):
        probed = []

        class SecretModel:
            state = None

            async def _private(self):
                return False

            async def machine(self):
                return False

            def __getattr__(self, name):
                probed.append(name)
                raise AttributeError(name)

        for expr in ("not _private", "machine"):
            sm = document(cond=expr)(SecretModel())
            assert type(sm._engine) is SyncEngine
        assert probed == []

    def test_slotted_proxy_with_getattr_does_not_crash_at_init(self, recwarn):
        class NotLoaded(Exception):
            pass

        class RaisingSlotted:
            __slots__ = ("state", "unset_slot")

            def __init__(self):
                self.state = None

            def __getattr__(self, name):
                if name.startswith("__"):
                    raise AttributeError(name)
                raise NotLoaded(name)

        class NoneSlotted:
            __slots__ = ("state",)

            def __init__(self):
                self.state = None

            def __getattr__(self, name):
                if name.startswith("__"):
                    raise AttributeError(name)
                return None

        class ForwardingSlotted:
            __slots__ = ("state", "unset_slot")

            def __init__(self):
                self.state = None

            def __getattr__(self, name):
                if name.startswith("__"):
                    raise AttributeError(name)
                return getattr(Guards(), name)

        assert type(document(cond="amount > 1")(RaisingSlotted())._engine) is SyncEngine
        assert type(document(cond="unset_slot")(RaisingSlotted())._engine) is SyncEngine
        assert type(document(cond="amount")(NoneSlotted())._engine) is SyncEngine

        sm = document(cond="not is_async_locked")(ForwardingSlotted())
        assert type(sm._engine) is AsyncEngine
        sm.send("go")
        assert list(sm.configuration_values) == ["closed"]
        gc.collect()
        assert [str(w.message) for w in recwarn] == []

    def test_plain_property_object_in_instance_dict_not_unwrapped(self):
        class Model:
            pass

        model = Model()
        model.prop_val = property(Guards.is_open)
        sm = document(cond="prop_val")(model)
        assert type(sm._engine) is SyncEngine

    def test_repeated_guard_names_deduplicated_across_transitions(self):
        text = json.dumps(
            {
                "states": {
                    "a": {
                        "initial": True,
                        "transitions": [
                            {"event": "go", "target": "b", "cond": "ready and level > 10"},
                            {"event": "go", "target": "c", "cond": "ready and level > 1"},
                            {"event": "go", "target": "d", "cond": "True"},
                        ],
                    },
                    "b": {"final": True},
                    "c": {"final": True},
                    "d": {"final": True},
                }
            }
        )
        sm = load(text, format="json", validate=True)(Guards())
        assert type(sm._engine) is SyncEngine
        sm.send("go")
        assert list(sm.configuration_values) == ["c"]

    def test_scxml_async_guard_with_normalized_operators(self, running_loop):
        scxml = """
        <scxml xmlns="http://www.w3.org/2005/07/scxml" initial="closed" version="1.0">
            <state id="closed">
                <transition
                    event="go"
                    target="opened"
                    cond="ready &amp;&amp; count === 1 &amp;&amp; count &lt; level"
                />
            </state>
            <final id="opened"/>
        </scxml>
        """
        cls = load(scxml, format="scxml")
        assert_guard(
            lambda: cls(Guards()), engine=AsyncEngine, passes=True, running_loop=running_loop
        )

    def test_async_callable_in_slot_not_called(self, running_loop):
        called = []

        class Target:
            async def is_open(self):
                called.append(True)
                return True

        class Slotted:
            __slots__ = ("allowed", "state")

        def model():
            slotted = Slotted()
            slotted.state = None
            slotted.allowed = Target().is_open
            return slotted

        cls = document(cond="allowed")
        assert_guard(
            lambda: cls(model()), engine=SyncEngine, passes=False, running_loop=running_loop
        )
        assert called == []

    @pytest.mark.parametrize("slot", ["cond", "unless"])
    def test_datamodel_variable_shadows_async_callable(self, slot):
        class Model:
            async def limit(self):
                return 0

        text = json.dumps(
            {
                "datamodel": {"limit": "3"},
                "states": {
                    "closed": {
                        "initial": True,
                        "transitions": [{"event": "go", "target": "opened", slot: "limit > 1"}],
                    },
                    "opened": {},
                },
            }
        )
        sm = load(text, format="json", validate=True)(Model())
        assert type(sm._engine) is SyncEngine
        sm.send("go")
        assert list(sm.configuration_values) == ["opened" if slot == "cond" else "closed"]

    def test_if_action_evaluates_sync_cond(self):
        text = json.dumps(
            {
                "datamodel": {"x": "0"},
                "states": {
                    "a": {
                        "initial": True,
                        "transitions": [
                            {
                                "event": "go",
                                "target": "b",
                                "cond": "is_locked",
                                "on": [
                                    {
                                        "if": {
                                            "cond": "level > 1",
                                            "then": [{"assign": {"location": "x", "expr": "1"}}],
                                        }
                                    }
                                ],
                            }
                        ],
                    },
                    "b": {"final": True},
                },
            }
        )
        sm = load(text, format="json", validate=True)(Guards())
        assert type(sm._engine) is AsyncEngine
        sm.send("go")
        assert sm.model.x == 1


class ClassLevelExpression:
    def __get__(self, instance, owner):
        if instance is None:
            raise TypeError("Boolean value of this clause is not defined")
        return True


@pytest.mark.parametrize(
    "create",
    [statechart_with, document, partial(document, trusted=True)],
    ids=["class", "restricted", "trusted"],
)
def test_descriptor_never_read_on_class(create):
    class Model:
        solvent = ClassLevelExpression()

    sm = create(cond="solvent")(Model())
    assert type(sm._engine) is SyncEngine
    sm.send("go")
    assert list(sm.configuration_values) == ["opened"]


def test_callback_object_with_catchall_getattr_keeps_sync_engine():
    class Recorder:
        __name__ = "recorder"
        __code__ = (lambda: None).__code__
        __signature__ = signature(lambda: None)

        def __init__(self):
            self.__qualname__ = "recorder"

        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            return lambda *args: True

        def __call__(self):
            return None

    assert type(statechart_with(on=Recorder())()._engine) is SyncEngine


@pytest.mark.parametrize(
    "create",
    [
        lambda: statechart_with(cond="task"),
        lambda: document(cond="task"),
        lambda: document(trusted=True, cond="task"),
    ],
    ids=["class", "restricted", "trusted"],
)
def test_future_held_by_model_is_a_value(create):
    loop = asyncio.new_event_loop()
    try:
        model = Guards()
        model.task = None
        sm = create()(model)
        assert type(sm._engine) is SyncEngine
        sm.send("go")
        assert list(sm.configuration_values) == ["closed"]

        model.task = loop.create_future()
        sm.send("go")
        assert list(sm.configuration_values) == ["opened"]
    finally:
        loop.close()


def test_falsy_awaitable_on_sync_engine_uses_bool_value():
    class FalsyAwaitable:
        def __bool__(self):
            return False

        def __await__(self):  # pragma: no cover
            yield

    model = Guards()
    model.token = FalsyAwaitable()
    sm = document(cond="token")(model)
    assert type(sm._engine) is SyncEngine
    sm.send("go")
    assert list(sm.configuration_values) == ["closed"]


def test_future_inside_restricted_value_node_not_awaited():
    loop = asyncio.new_event_loop()
    try:
        model = Guards()
        future = loop.create_future()
        model.task = future
        sm = document(cond="is_locked and [task][0] != None")(model)
        assert type(sm._engine) is AsyncEngine
        sm.send("go")
        assert list(sm.configuration_values) == ["opened"]
    finally:
        loop.close()


@pytest.mark.parametrize("create", [statechart_with, document], ids=["class", "restricted"])
@pytest.mark.parametrize("expr", ["not task", "task == None", "task and not_ready"])
def test_future_in_boolean_and_comparison_ops_on_sync_engine(create, expr, recwarn):
    loop = asyncio.new_event_loop()
    try:
        model = Guards()
        model.task = loop.create_future()
        sm = create(cond=expr)(model)
        assert type(sm._engine) is SyncEngine
        sm.send("go")
        assert list(sm.configuration_values) == ["closed"]
        gc.collect()
        assert [str(w.message) for w in recwarn] == []
    finally:
        loop.close()


@pytest.mark.parametrize("create", [statechart_with, document], ids=["class", "restricted"])
@pytest.mark.parametrize("expr", ["is_locked and token", "token and is_locked"])
def test_falsy_awaitable_on_async_engine_uses_bool_value(create, expr):
    class FalsyAwaitable:
        def __bool__(self):
            return False

        def __await__(self):  # pragma: no cover
            raise AssertionError("should not be awaited")
            yield

    model = Guards()
    model.token = FalsyAwaitable()
    sm = create(cond=expr)(model)
    assert type(sm._engine) is AsyncEngine
    sm.send("go")
    assert list(sm.configuration_values) == ["closed"]


@pytest.mark.parametrize("create", [statechart_with, document], ids=["class", "restricted"])
def test_pending_future_short_circuit_on_async_engine(create):
    loop = asyncio.new_event_loop()
    try:
        model = Guards()
        model.task = loop.create_future()
        sm = create(cond="task or is_locked")(model)
        assert type(sm._engine) is AsyncEngine
        sm.send("go")
        assert list(sm.configuration_values) == ["opened"]
    finally:
        loop.close()


class TestOrderOfEvaluation:
    @pytest.mark.parametrize("create", [statechart_with, document], ids=["class", "restricted"])
    @pytest.mark.parametrize(
        ("expression", "steps"),
        [
            ("first == second", ["first:start", "first:end", "second:start", "second:end"]),
            ("sync_first == second", ["sync_first", "second:start", "second:end"]),
            ("first == sync_second", ["first:start", "first:end", "sync_second"]),
        ],
    )
    def test_comparison_order(self, create, expression, steps, running_loop):
        trace = []

        class Model:
            async def first(self):
                trace.append("first:start")
                await asyncio.sleep(0)
                trace.append("first:end")
                return 1

            async def second(self):
                trace.append("second:start")
                await asyncio.sleep(0)
                trace.append("second:end")
                return 1

            def sync_first(self):
                trace.append("sync_first")
                return 1

            def sync_second(self):
                trace.append("sync_second")
                return 1

        cls = create(cond=expression)
        assert_guard(
            lambda: cls(Model()), engine=AsyncEngine, passes=True, running_loop=running_loop
        )
        assert trace == steps

    def test_restricted_value_nodes_order(self, running_loop):
        trace = []

        class Model:
            async def first(self):
                trace.append("first:start")
                await asyncio.sleep(0)
                trace.append("first:end")
                return 1

            async def second(self):
                trace.append("second:start")
                await asyncio.sleep(0)
                trace.append("second:end")
                return 2

            def sync_first(self):
                trace.append("sync_first")
                return 1

        cls = document(cond="[sync_first, first, second] == [1, 1, 2]")
        assert_guard(
            lambda: cls(Model()), engine=AsyncEngine, passes=True, running_loop=running_loop
        )
        assert trace == ["sync_first", "first:start", "first:end", "second:start", "second:end"]


class TestInvokeEngineSelection:
    def test_async_handler_in_list_and_non_initial_state(self, running_loop):
        class AsyncHandler:
            async def run(self, ctx):
                return "done"

        def sync_fn():
            return "sync"

        class SM(StateChart):
            idle = State(initial=True)
            working = State(invoke=[sync_fn, AsyncHandler])
            done = State(final=True)
            start = idle.to(working)
            finish = working.to(done)

        sm = SM()
        assert type(sm._engine) is AsyncEngine

    def test_async_handler_inherited_in_subclass(self):
        class AsyncHandler:
            async def run(self, ctx):
                return "done"

        class Base(StateChart):
            loading = State(initial=True, invoke=AsyncHandler)
            ready = State(final=True)
            done_invoke_loading = loading.to(ready)

        class Sub(Base):
            pass

        sm = Sub()
        assert type(sm._engine) is AsyncEngine

    def test_sync_handler_keeps_sync_engine(self):
        class SyncHandler:
            def run(self, ctx):
                return "ok"

        class SM(StateChart):
            idle = State(initial=True)
            working = State(invoke=SyncHandler)
            done = State(final=True)
            go = idle.to(working)
            finish = working.to(done)

        assert type(SM()._engine) is SyncEngine

    def test_async_handler_added_via_grouper_add(self):
        class AsyncHandler:
            async def run(self, ctx):
                return "added"

        class Base(StateChart):
            loading = State(initial=True)
            ready = State(final=True)
            done_invoke_loading = loading.to(ready)

        class Direct(StateChart):
            loading = State(initial=True)
            ready = State(final=True)
            done_invoke_loading = loading.to(ready)
            loading.invoke.add(AsyncHandler)

        class Sub(Base):
            Base.loading.invoke.add(AsyncHandler())

        assert type(Direct()._engine) is AsyncEngine
        assert type(Sub()._engine) is AsyncEngine

    def test_async_handler_decorated_with_state_invoke(self):
        class Base(StateChart):
            loading = State(initial=True)
            ready = State(final=True)
            done_invoke_loading = loading.to(ready)

        class Direct(StateChart):
            loading = State(initial=True)
            ready = State(final=True)
            done_invoke_loading = loading.to(ready)

            @loading.invoke
            class AsyncHandler:
                async def run(self, ctx):
                    return "decorated"

        class Sub(Base):
            @Base.loading.invoke
            class AsyncHandler:
                async def run(self, ctx):
                    return "sub_decorated"

        assert type(Direct()._engine) is AsyncEngine
        assert type(Sub()._engine) is AsyncEngine

    def test_child_statechart_with_async_method_named_run_keeps_sync_engine(self):
        class Child(StateChart):
            s = State(initial=True, final=True)

            async def run(self):
                return "event"

        class Parent(StateChart):
            idle = State(initial=True)
            working = State(invoke=Child)
            done = State(final=True)
            go = idle.to(working)
            finish = working.to(done)

        assert type(Parent()._engine) is SyncEngine
