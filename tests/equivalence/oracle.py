"""Differential reference oracle comparing SyncEngine fast path, SyncEngine forced
reference microstep, and AsyncEngine step by step."""

from __future__ import annotations

import asyncio
import pickle
import threading
from collections.abc import Callable
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from inspect import isawaitable
from typing import Any
from typing import cast

from statemachine.engines.async_ import AsyncEngine
from statemachine.engines.base import BaseEngine
from statemachine.engines.sync import SyncEngine
from statemachine.event import Event
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import TransitionNotAllowed
from statemachine.statemachine import StateChart

_REFERENCE_PATCH_LOCK = threading.RLock()


class ActionKind(str, Enum):
    SEND = "send"
    ATTR_CALL = "attr_call"
    SEND_ENUM = "send_enum"
    SEND_EVENT = "send_event"
    ADD_LISTENER = "add_listener"
    SWAP_MODEL = "swap_model"
    PICKLE = "pickle"


_MUTATION_KINDS = frozenset((ActionKind.ADD_LISTENER, ActionKind.SWAP_MODEL, ActionKind.PICKLE))


@dataclass(frozen=True)
class StepAction:
    """Single step in a deterministic test program."""

    kind: ActionKind
    event: str = ""
    args: tuple[Any, ...] = ()
    kwargs: tuple[tuple[str, Any], ...] = ()
    tag: str = ""


@dataclass(frozen=True)
class StepSnapshot:
    """Observable state of a state machine after one step."""

    step_index: int
    action: str
    outcome_kind: str  # "value" | "exc"
    outcome: Any
    configuration_values: tuple[Any, ...]
    is_terminated: bool
    history_values: tuple[tuple[str, tuple[str, ...]], ...]
    trace_slice: tuple[Any, ...]


class TraceRecorder:
    """Picklable trace sink shared across callbacks, models, and listeners."""

    def __init__(self) -> None:
        self.entries: list[Any] = []

    def record(self, phase: str, detail: Any, sm: StateChart) -> None:
        self.entries.append((phase, detail, tuple(sm.configuration_values)))


def record_trace(sm: Any, phase: str, detail: Any) -> None:
    """Lazily attach a ``TraceRecorder`` on ``sm`` and record one phase entry."""
    recorder: TraceRecorder | None = getattr(sm, "_trace", None)
    if recorder is None:
        recorder = TraceRecorder()
        object.__setattr__(sm, "_trace", recorder)
    recorder.record(phase, detail, sm)


def _trace_len(sm: StateChart) -> int:
    recorder: TraceRecorder | None = getattr(sm, "_trace", None)
    return len(recorder.entries) if recorder is not None else 0


class AsyncNoopListener:
    """Picklable async no-op listener that selects AsyncEngine without altering traces."""

    async def on_enter_state(self, **_kwargs: Any) -> None:
        return None


class DynamicTraceListener:
    """Picklable listener attached dynamically via ``add_listener``."""

    def __init__(self, tag: str = "dyn") -> None:
        self.tag = tag

    def on_enter_state(self, state: Any, machine: Any) -> None:
        recorder = getattr(machine, "_trace", None)
        if recorder is not None:
            recorder.record(f"dyn_enter:{self.tag}", state.id, machine)

    def after_transition(self, event: Any, machine: Any) -> None:
        recorder = getattr(machine, "_trace", None)
        if recorder is not None:
            recorder.record(f"dyn_after:{self.tag}", str(event), machine)


class DynamicPrepareListener(DynamicTraceListener):
    """Picklable runtime listener that also introduces ``prepare_event`` mid-run."""

    def prepare_event(self) -> dict[str, Any]:
        return {"prepared_dyn": self.tag}


_STR_ENUM_CACHE: dict[str, str] = {}


def make_str_enum_event(event_name: str) -> str:
    """Return a cached ``(str, Enum)`` member whose value equals ``event_name``."""
    cached = _STR_ENUM_CACHE.get(event_name)
    if cached is not None:
        return cached
    enum_factory: Any = Enum
    enum_cls = enum_factory(f"_EvEnum_{len(_STR_ENUM_CACHE)}", {"VAL": event_name}, type=str)
    member = cast(str, enum_cls["VAL"])
    _STR_ENUM_CACHE[event_name] = member
    return member


def _normalize_outcome(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_normalize_outcome(v) for v in value)
    if isinstance(value, dict):
        return tuple(sorted((k, _normalize_outcome(v)) for k, v in value.items()))
    return value


def _snapshot_history(sm: StateChart) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return tuple(sorted((k, tuple(s.id for s in v)) for k, v in sm.history_values.items()))


def _format_exc(exc: Exception) -> str:
    if isinstance(exc, (TransitionNotAllowed, InvalidDefinition)):
        return type(exc).__name__
    return f"{type(exc).__name__}:{exc}"


def _make_snapshot(
    index: int,
    action_label: str,
    outcome_kind: str,
    outcome: Any,
    sm: StateChart,
    trace_start: int,
) -> StepSnapshot:
    recorder: TraceRecorder | None = getattr(sm, "_trace", None)
    entries = tuple(recorder.entries[trace_start:]) if recorder is not None else ()
    return StepSnapshot(
        step_index=index,
        action=action_label,
        outcome_kind=outcome_kind,
        outcome=outcome,
        configuration_values=tuple(sm.configuration_values),
        is_terminated=sm.is_terminated,
        history_values=_snapshot_history(sm),
        trace_slice=entries,
    )


@contextmanager
def force_reference_sync_engine():
    """Bypass direct dispatch, fast initial entry, and static transition plans."""
    with _REFERENCE_PATCH_LOCK:
        orig_dispatch = SyncEngine.dispatch_external
        orig_fast_init = SyncEngine._fast_initial_entry_states
        orig_plan = BaseEngine._transition_plan

        def _ref_dispatch(self: SyncEngine, bound_event: Event, args=(), kwargs=None):
            kw = {} if kwargs is None else kwargs
            bound_event.put(*args, **kw)
            return self.processing_loop()

        def _no_fast_init(self: SyncEngine, kwargs: dict[str, Any]):
            return None

        def _no_static_plan(self: BaseEngine, transition: Any):
            return None

        SyncEngine.dispatch_external = _ref_dispatch  # type: ignore[method-assign]
        SyncEngine._fast_initial_entry_states = _no_fast_init  # type: ignore[method-assign]
        BaseEngine._transition_plan = _no_static_plan  # type: ignore[method-assign]
        try:
            yield
        finally:
            SyncEngine.dispatch_external = orig_dispatch  # type: ignore[method-assign]
            SyncEngine._fast_initial_entry_states = orig_fast_init  # type: ignore[method-assign]
            BaseEngine._transition_plan = orig_plan  # type: ignore[method-assign]


def _call_event_action(sm: StateChart, action: StepAction) -> Any:
    kw = dict(action.kwargs)
    if action.kind is ActionKind.SEND:
        return sm.send(action.event, *action.args, **kw)
    if action.kind is ActionKind.ATTR_CALL:
        event_fn = getattr(sm, action.event, None)
        if callable(event_fn):
            return event_fn(*action.args, **kw)
        return sm.send(action.event, *action.args, **kw)
    if action.kind is ActionKind.SEND_ENUM:
        return sm.send(make_str_enum_event(action.event), *action.args, **kw)
    if action.kind is ActionKind.SEND_EVENT:
        return sm.send(Event(action.event), *action.args, **kw)
    raise ValueError(f"Unsupported event action kind: {action.kind}")


def _apply_mutation(
    sm: StateChart,
    action: StepAction,
    swap_model_factory: Callable[[StateChart], Any] | None,
) -> tuple[StateChart, Any]:
    if action.kind is ActionKind.ADD_LISTENER:
        listener: DynamicTraceListener = (
            DynamicPrepareListener(action.tag)
            if action.tag.startswith("prep")
            else DynamicTraceListener(action.tag)
        )
        sm.add_listener(listener)
        return sm, "added"
    if action.kind is ActionKind.SWAP_MODEL:
        assert swap_model_factory is not None
        new_model = swap_model_factory(sm)
        sm.model = new_model
        sm._config._model = new_model
        return sm, "swapped"
    if action.kind is ActionKind.PICKLE:
        sm = pickle.loads(pickle.dumps(sm))
        return sm, "pickled"
    raise ValueError(f"Unsupported mutation action kind: {action.kind}")


def _action_label(action: StepAction) -> str:
    if action.event:
        return f"{action.kind.value}:{action.event}{action.args}{dict(action.kwargs)}"
    return f"{action.kind.value}:{action.tag}"


def _exec_step_sync(
    sm: StateChart,
    idx: int,
    action: StepAction,
    swap_model_factory: Callable[[StateChart], Any] | None,
) -> tuple[StateChart, StepSnapshot]:
    trace_start = _trace_len(sm)
    label = _action_label(action)
    if action.kind in _MUTATION_KINDS:
        sm, res = _apply_mutation(sm, action, swap_model_factory)
        if action.kind is ActionKind.PICKLE:
            trace_start = _trace_len(sm)
        return sm, _make_snapshot(idx, label, "value", res, sm, trace_start)
    try:
        raw = _call_event_action(sm, action)
        return sm, _make_snapshot(idx, label, "value", _normalize_outcome(raw), sm, trace_start)
    except Exception as exc:
        return sm, _make_snapshot(idx, label, "exc", _format_exc(exc), sm, trace_start)


async def _exec_step_async(
    sm: StateChart,
    idx: int,
    action: StepAction,
    swap_model_factory: Callable[[StateChart], Any] | None,
) -> tuple[StateChart, StepSnapshot]:
    trace_start = _trace_len(sm)
    label = _action_label(action)
    if action.kind in _MUTATION_KINDS:
        sm, res = _apply_mutation(sm, action, swap_model_factory)
        if action.kind is ActionKind.PICKLE:
            assert isinstance(sm._engine, AsyncEngine)
            # Capture trace_start before activate_initial_state() so spurious re-entries surface.
            trace_start = _trace_len(sm)
            act = sm.activate_initial_state()
            if isawaitable(act):
                await act
        return sm, _make_snapshot(idx, label, "value", res, sm, trace_start)
    try:
        raw = _call_event_action(sm, action)
        if isawaitable(raw):
            raw = await raw
        return sm, _make_snapshot(idx, label, "value", _normalize_outcome(raw), sm, trace_start)
    except Exception as exc:
        return sm, _make_snapshot(idx, label, "exc", _format_exc(exc), sm, trace_start)


def run_sync_sequence(
    make_sm: Callable[[], StateChart],
    actions: Sequence[StepAction],
    *,
    reference_mode: bool = False,
    swap_model_factory: Callable[[StateChart], Any] | None = None,
) -> list[StepSnapshot]:
    """Execute ``actions`` synchronously and return per-step observable snapshots."""
    snapshots: list[StepSnapshot] = []
    cm = force_reference_sync_engine() if reference_mode else _noop_cm()
    with cm:
        sm = make_sm()
        assert isinstance(sm._engine, SyncEngine)
        snapshots.append(_make_snapshot(0, "init", "value", None, sm, 0))
        for idx, action in enumerate(actions, start=1):
            sm, snap = _exec_step_sync(sm, idx, action, swap_model_factory)
            snapshots.append(snap)
    return snapshots


async def _run_async_sequence_coro(
    make_sm: Callable[[], StateChart],
    actions: Sequence[StepAction],
    *,
    swap_model_factory: Callable[[StateChart], Any] | None = None,
) -> list[StepSnapshot]:
    snapshots: list[StepSnapshot] = []
    sm = make_sm()
    assert isinstance(sm._engine, AsyncEngine)
    init_res = sm.activate_initial_state()
    if isawaitable(init_res):
        await init_res
    snapshots.append(_make_snapshot(0, "init", "value", None, sm, 0))
    for idx, action in enumerate(actions, start=1):
        sm, snap = await _exec_step_async(sm, idx, action, swap_model_factory)
        snapshots.append(snap)
    return snapshots


def run_async_sequence(
    make_sm: Callable[[], StateChart],
    actions: Sequence[StepAction],
    *,
    swap_model_factory: Callable[[StateChart], Any] | None = None,
) -> list[StepSnapshot]:
    """Execute ``actions`` on ``AsyncEngine`` and return per-step observable snapshots."""
    return asyncio.run(
        _run_async_sequence_coro(make_sm, actions, swap_model_factory=swap_model_factory)
    )


@contextmanager
def _noop_cm():
    yield


def assert_snapshots_equal(
    left_label: str,
    left: Sequence[StepSnapshot],
    right_label: str,
    right: Sequence[StepSnapshot],
    *,
    context: str = "",
) -> None:
    """Assert exact step-by-step parity with a focused diff message on mismatch."""
    assert len(left) == len(right), (
        f"{context}: length mismatch {left_label}={len(left)} vs {right_label}={len(right)}"
    )
    for l_snap, r_snap in zip(left, right, strict=True):
        if l_snap != r_snap:
            lines = [
                f"Parity mismatch ({context}) at step {l_snap.step_index} ({l_snap.action}):",
                f"  {left_label}:",
                f"    outcome = ({l_snap.outcome_kind}, {l_snap.outcome!r})",
                f"    config  = {l_snap.configuration_values!r}",
                f"    term    = {l_snap.is_terminated!r}",
                f"    history = {l_snap.history_values!r}",
                f"    trace   = {l_snap.trace_slice!r}",
                f"  {right_label}:",
                f"    outcome = ({r_snap.outcome_kind}, {r_snap.outcome!r})",
                f"    config  = {r_snap.configuration_values!r}",
                f"    term    = {r_snap.is_terminated!r}",
                f"    history = {r_snap.history_values!r}",
                f"    trace   = {r_snap.trace_slice!r}",
            ]
            raise AssertionError("\n".join(lines))
