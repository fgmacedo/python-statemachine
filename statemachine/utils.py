import asyncio
import threading
from collections.abc import Callable
from typing import Any

_cached_loop = threading.local()
"""Loop that will be used when the SM is running in a synchronous context. One loop per thread."""


def qualname(cls):
    """
    Returns a fully qualified name of the class, to avoid name collisions.
    """
    return ".".join([cls.__module__, cls.__name__])


def ensure_iterable(obj):
    """
    Returns an iterator if obj is not an instance of string or if it
    encounters type error, otherwise it returns a list.
    """
    if isinstance(obj, str):
        return [obj]
    try:
        return iter(obj)
    except TypeError:
        return [obj]


def humanize_id(id: str) -> str:
    """Convert a machine identifier to a human-readable name.

    Splits on ``_`` and ``.`` separators and capitalizes the first word.

    >>> humanize_id("go")
    'Go'
    >>> humanize_id("done_state_parent")
    'Done state parent'
    >>> humanize_id("error.execution")
    'Error execution'
    """
    return id.replace("_", " ").replace(".", " ").strip().capitalize()


def get_running_loop_or_none() -> "asyncio.AbstractEventLoop | None":
    """The event loop running in the current thread, if any."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def is_sync_context_loop(loop: asyncio.AbstractEventLoop) -> bool:
    """Whether ``loop`` is the one :func:`run_async_from_sync` runs in the current thread.

    Such a loop only runs while a call made from synchronous code lasts.
    """
    return getattr(_cached_loop, "loop", None) is loop


def run_in_loop(
    loop: asyncio.AbstractEventLoop, callback: "Callable[..., object]", *args: Any
) -> bool:
    """Run ``callback`` in the thread of ``loop``: now if it is the running loop, otherwise by
    waking it up.

    Returns whether the loop took the callback. A closed loop does not, as it never runs again.
    """
    if get_running_loop_or_none() is loop:
        callback(*args)
        return True
    try:
        loop.call_soon_threadsafe(callback, *args)
    except RuntimeError:
        return False
    return True


def resolve_future(future: "Any | None", result: Any) -> None:
    """Resolve an asyncio or sync future, if present and not yet done."""
    if future is None or future.done():
        return
    get_loop = getattr(future, "get_loop", None)
    if get_loop is not None:
        run_in_loop(get_loop(), _settle, future, future.set_result, result)
    else:
        future._set_result(result)


def reject_future(future: "Any | None", exc: BaseException) -> bool:
    """Reject an asyncio or sync future; returns whether it accepted the rejection."""
    if future is None or future.done():
        return False
    get_loop = getattr(future, "get_loop", None)
    if get_loop is not None:
        return run_in_loop(get_loop(), _settle, future, future.set_exception, exc)
    return bool(future._set_exception(exc))


def _settle(future: "asyncio.Future[Any]", setter: "Callable[[Any], None]", value: Any) -> None:
    if not future.done():
        setter(value)


def run_async_from_sync(coroutine: "Any") -> "Any":
    """
    Compatibility layer to run an async coroutine from a synchronous context.
    """
    global _cached_loop
    try:
        asyncio.get_running_loop()
        return coroutine
    except RuntimeError:
        if not hasattr(_cached_loop, "loop"):
            _cached_loop.loop = asyncio.new_event_loop()
        return _cached_loop.loop.run_until_complete(coroutine)
