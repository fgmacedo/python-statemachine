"""Thread-safe result handle for delayed events on the synchronous engine."""

import logging
import threading
from collections.abc import Callable
from concurrent.futures import CancelledError
from typing import Any
from typing import Generic
from typing import TypeVar
from typing import cast

from .exceptions import StateMachineError
from .i18n import _

logger = logging.getLogger(__name__)

T = TypeVar("T")

_PENDING = "PENDING"
_RUNNING = "RUNNING"
_CANCELLED = "CANCELLED"
_FINISHED = "FINISHED"


class EventFuture(Generic[T]):
    """Result handle for a delayed event scheduled on
    :class:`~statemachine.engines.sync.SyncEngine`.

    Implements the standard ``Future`` protocol (``result()``, ``exception()``, ``cancel()``,
    ``cancelled()``, ``done()``, ``running()``, ``add_done_callback()``) with two safeguards
    for synchronous state machines:

    - Calling ``result()`` or ``exception()`` before completion raises
      :class:`~statemachine.exceptions.StateMachineError` instead of deadlocking when
      ``sync_delay_mode="defer"`` or when called reentrantly from a callback of the same
      machine.
    - If settled with an exception that is never retrieved via ``result()`` or ``exception()``,
      the exception is forwarded to :func:`threading.excepthook` on finalization rather than
      being silently dropped.
    """

    def __init__(
        self,
        *,
        on_cancel: "Callable[[], None] | None" = None,
        is_reentrant: "Callable[[], bool] | None" = None,
        can_wait: bool = True,
    ):
        self._lock = threading.Lock()
        self._done_event = threading.Event()
        self._state: str = _PENDING
        self._result: Any = None
        self._exception: "BaseException | None" = None
        self._exception_retrieved: bool = False
        self._callbacks: "list[Callable[[EventFuture[T]], Any]]" = []
        self._on_cancel = on_cancel
        self._is_reentrant = is_reentrant
        self._can_wait = can_wait

    def done(self) -> bool:
        """Return ``True`` if the delayed event was cancelled or finished running."""
        return self._done_event.is_set()

    def cancelled(self) -> bool:
        """Return ``True`` if the delayed event was cancelled via :meth:`cancel`."""
        with self._lock:
            return self._state == _CANCELLED

    def running(self) -> bool:
        """Return ``True`` if the delayed event is currently executing."""
        with self._lock:
            return self._state == _RUNNING

    def cancel(self) -> bool:
        """Attempt to cancel the pending delayed event before it runs.

        Returns ``True`` if the event was cancelled (or already cancelled), ``False`` if it
        has already started running or finished.
        """
        with self._lock:
            if self._state == _CANCELLED:
                return True
            if self._state != _PENDING:
                return False
            on_cancel = self._on_cancel
            callbacks = self._finish_locked(_CANCELLED)

        if on_cancel is not None:
            on_cancel()
        self._invoke_callbacks(callbacks)
        return True

    def add_done_callback(self, fn: "Callable[[EventFuture[T]], Any]") -> None:
        """Attach a callable invoked with this future when it finishes or is cancelled."""
        with self._lock:
            if self._state not in (_CANCELLED, _FINISHED):
                self._callbacks.append(fn)
                return
        self._invoke_callbacks([fn])

    def result(self, timeout: "float | None" = None) -> T:
        """Return the callback result of the delayed event, waiting if needed."""
        self._wait_for_settlement(timeout)
        with self._lock:
            if self._state == _CANCELLED:
                raise CancelledError()
            if self._exception is not None:
                self._exception_retrieved = True
                raise self._exception
            return cast(T, self._result)

    def exception(self, timeout: "float | None" = None) -> "BaseException | None":
        """Return the exception raised by the delayed event, or ``None`` if it succeeded."""
        self._wait_for_settlement(timeout)
        with self._lock:
            if self._state == _CANCELLED:
                raise CancelledError()
            if self._exception is not None:
                self._exception_retrieved = True
            return self._exception

    def _wait_for_settlement(self, timeout: "float | None") -> None:
        if self._done_event.is_set():
            return
        if not self._can_wait:
            raise StateMachineError(
                _(
                    "Cannot wait for a deferred event when sync_delay_mode='defer'; "
                    "call sm.process_due_events() first."
                )
            )
        is_reentrant = self._is_reentrant
        if is_reentrant is not None and is_reentrant():
            raise StateMachineError(
                _(
                    "Cannot wait for an EventFuture from inside a callback of the same "
                    "state machine, as it would deadlock."
                )
            )
        if not self._done_event.wait(timeout=timeout):
            raise TimeoutError(_("Timed out waiting for delayed event to complete."))

    def _set_running(self) -> bool:
        """Atomically claim a pending event for execution; returns ``False`` if cancelled."""
        with self._lock:
            if self._state != _PENDING:
                return False
            self._state = _RUNNING
            self._on_cancel = None
            return True

    def _finish_locked(self, state: str) -> "list[Callable[[EventFuture[T]], Any]]":
        self._state = state
        self._on_cancel = None
        self._is_reentrant = None
        callbacks = self._callbacks
        self._callbacks = []
        self._done_event.set()
        return callbacks

    def _set_result(self, result: T) -> None:
        with self._lock:
            if self._state in (_CANCELLED, _FINISHED):
                return
            self._result = result
            callbacks = self._finish_locked(_FINISHED)
        self._invoke_callbacks(callbacks)

    def _set_exception(self, exc: BaseException) -> bool:
        with self._lock:
            if self._state in (_CANCELLED, _FINISHED):
                return False
            self._exception = exc
            callbacks = self._finish_locked(_FINISHED)
        self._invoke_callbacks(callbacks)
        return True

    def _invoke_callbacks(self, callbacks: "list[Callable[[EventFuture[T]], Any]]") -> None:
        for fn in callbacks:
            try:
                fn(self)
            except Exception:
                logger.exception("Exception calling EventFuture done callback %r", fn)

    def __del__(self) -> None:
        exc = self._exception
        if exc is not None and not self._exception_retrieved:
            try:
                args = threading.ExceptHookArgs(
                    (type(exc), exc, exc.__traceback__, threading.current_thread())
                )
                threading.excepthook(args)
            except Exception:  # pragma: no cover - defensive during interpreter shutdown
                pass

    def __repr__(self) -> str:
        with self._lock:
            state = self._state
            if state == _FINISHED:
                if self._exception is not None:
                    return f"<EventFuture state={state} raised {type(self._exception).__name__}>"
                return f"<EventFuture state={state} returned {self._result!r}>"
            return f"<EventFuture state={state}>"
