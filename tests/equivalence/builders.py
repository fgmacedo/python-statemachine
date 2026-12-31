"""Picklable machine builders across frontends, flag profiles, topologies, DI tiers, and
host-Python boundary configurations."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from inspect import iscoroutine
from typing import Any
from typing import cast

from statemachine.io import create_machine_class_from_definition
from statemachine.io import load as io_load
from statemachine.orderedset import OrderedSet

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart
from statemachine import StateMachine
from statemachine import UMLStateMachine
from tests.equivalence.oracle import ActionKind
from tests.equivalence.oracle import AsyncNoopListener
from tests.equivalence.oracle import DynamicTraceListener
from tests.equivalence.oracle import StepAction
from tests.equivalence.oracle import TraceRecorder
from tests.equivalence.oracle import record_trace as _rec

_MODULE = sys.modules[__name__]
_CLASS_CACHE: dict[tuple[str, ...], type[StateChart]] = {}


@dataclass(frozen=True)
class FlagProfile:
    name: str
    base_class: type[StateChart]
    overrides: tuple[tuple[str, bool], ...]
    has_error_handler: bool

    def flag_dict(self) -> dict[str, bool]:
        return dict(self.overrides)

    def effective_flags(self) -> dict[str, bool]:
        base = self.base_class
        result = {
            "allow_event_without_transition": base.allow_event_without_transition,
            "atomic_configuration_update": base.atomic_configuration_update,
            "catch_errors_as_events": base.catch_errors_as_events,
            "allow_empty_regions": base.allow_empty_regions,
            "complete_on_enclosing_target": base.complete_on_enclosing_target,
        }
        result.update(self.overrides)
        return result


FLAG_PROFILES: dict[str, FlagProfile] = {
    "preset_sm": FlagProfile("preset_sm", StateMachine, (), False),
    "preset_sc": FlagProfile("preset_sc", StateChart, (), True),
    "preset_uml": FlagProfile("preset_uml", UMLStateMachine, (), False),
    "custom_strict_sc": FlagProfile(
        "custom_strict_sc",
        StateChart,
        (
            ("allow_event_without_transition", False),
            ("atomic_configuration_update", False),
            ("catch_errors_as_events", True),
            ("allow_empty_regions", True),
            ("complete_on_enclosing_target", False),
        ),
        False,
    ),
    "custom_atomic_catch": FlagProfile(
        "custom_atomic_catch",
        StateChart,
        (
            ("allow_event_without_transition", True),
            ("atomic_configuration_update", True),
            ("catch_errors_as_events", True),
            ("allow_empty_regions", False),
            ("complete_on_enclosing_target", True),
        ),
        True,
    ),
    "custom_strict_uml": FlagProfile(
        "custom_strict_uml",
        UMLStateMachine,
        (
            ("allow_event_without_transition", False),
            ("atomic_configuration_update", True),
            ("catch_errors_as_events", False),
            ("allow_empty_regions", True),
            ("complete_on_enclosing_target", True),
        ),
        False,
    ),
}


class ExternalDomainModel:
    """Picklable external domain model with a custom ``state_field``."""

    def __init__(self, initial_status: Any = None, tag: int = 1) -> None:
        self.status = initial_status
        self.tag = tag


class PrepareClassListener:
    """Picklable class-level listener contributing ``prepare_event`` and generic hooks."""

    def prepare_event(self) -> dict[str, Any]:
        return {"prep_token": "cls_prep"}

    def before_transition(self, event: Any, machine: Any) -> None:
        rec: TraceRecorder | None = getattr(machine, "_trace", None)
        if rec is not None:
            rec.record("cls_lst_before", str(event), machine)

    def after_transition(self, event: Any, machine: Any) -> None:
        rec: TraceRecorder | None = getattr(machine, "_trace", None)
        if rec is not None:
            rec.record("cls_lst_after", str(event), machine)


def _init_trace(self: Any) -> None:
    if not hasattr(self, "_trace"):
        object.__setattr__(self, "_trace", TraceRecorder())
    if not hasattr(self, "_auto_ready"):
        object.__setattr__(self, "_auto_ready", False)
    if not hasattr(self, "_dyn_added"):
        object.__setattr__(self, "_dyn_added", False)
    if not hasattr(self, "_flag_a"):
        object.__setattr__(self, "_flag_a", True)
    if not hasattr(self, "_flag_b"):
        object.__setattr__(self, "_flag_b", False)


def _flag_a(self: Any, allow: bool = True) -> bool:
    _init_trace(self)
    _rec(self, "cond_a", allow)
    return bool(allow) and self._flag_a


def _flag_b(self: Any, block: bool = False) -> bool:
    _init_trace(self)
    _rec(self, "cond_b", block)
    return bool(block) or self._flag_b


def _auto_ready(self: Any) -> bool:
    _init_trace(self)
    return bool(self._auto_ready)


def _validate_ok(self: Any, reject: bool = False) -> None:
    _init_trace(self)
    _rec(self, "val", reject)
    if reject:
        raise ValueError("validator_rejected")


def _boom_before(self: Any, fail_phase: str = "on") -> None:
    _init_trace(self)
    _rec(self, "boom_before", fail_phase)
    if fail_phase == "before":
        raise RuntimeError("boom_before")


def _boom_on(self: Any, fail_phase: str = "on") -> str:
    _init_trace(self)
    _rec(self, "boom_on", fail_phase)
    if fail_phase == "on":
        raise RuntimeError("boom_on")
    return "boom_ok"


def _boom_after(self: Any, fail_phase: str = "on") -> None:
    _init_trace(self)
    _rec(self, "boom_after", fail_phase)
    if fail_phase == "after":
        raise RuntimeError("boom_after")


def _on_hist_default(self: Any) -> str:
    _init_trace(self)
    _rec(self, "hist_default", "dh")
    return "hist_def"


def _do_kick(self: Any, mode: str = "auto") -> str:
    _init_trace(self)
    _rec(self, "kick", mode)
    if mode == "auto":
        object.__setattr__(self, "_auto_ready", True)
    elif mode == "raise":
        object.__setattr__(self, "_auto_ready", False)
        res = self.raise_("internal_hop")
        if iscoroutine(res):
            res.close()
    return f"kicked:{mode}"


def _on_enter_chained(self: Any) -> None:
    _init_trace(self)
    _rec(self, "enter_chained", self._auto_ready)
    object.__setattr__(self, "_auto_ready", False)
    res = self.raise_("internal_hop")
    if iscoroutine(res):
        res.close()


def _on_error_handler(self: Any, error: Any = None) -> str:
    _init_trace(self)
    _rec(self, "err_handled", type(error).__name__ if error is not None else "none")
    return "recovered_err"


def _common_helpers() -> dict[str, Any]:
    """Shared picklable helper methods attached to every built chart class."""
    return {
        "_init_trace": _init_trace,
        "flag_a": _flag_a,
        "flag_b": _flag_b,
        "auto_ready": _auto_ready,
        "validate_ok": _validate_ok,
        "boom_before": _boom_before,
        "boom_on": _boom_on,
        "boom_after": _boom_after,
        "on_hist_default": _on_hist_default,
        "do_kick": _do_kick,
        "on_enter_chained": _on_enter_chained,
        "on_error_handler": _on_error_handler,
    }


def _z_enter_state(self: Any) -> None:
    _rec(self, "enter_0", "state")


def _z_exit_state(self: Any) -> None:
    _rec(self, "exit_0", "state")


def _z_enter_s1(self: Any) -> None:
    _rec(self, "conv_enter_s1", "s1")


def _z_exit_s1(self: Any) -> None:
    _rec(self, "conv_exit_s1", "s1")


def _z_before_go(self: Any) -> str:
    _rec(self, "conv_before_go", "go")
    return "conv_b"


def _z_on_go(self: Any) -> str:
    _rec(self, "conv_on_go", "go")
    return "conv_o"


def _z_after_go(self: Any) -> None:
    _rec(self, "conv_after_go", "go")


def _z_enter_leaf_a(self: Any) -> None:
    _rec(self, "conv_enter_leaf_a", "leaf_a")


def _z_enter_a1(self: Any) -> None:
    _rec(self, "conv_enter_a1", "a1")


def _z_before_cb(self: Any) -> str:
    _rec(self, "before_0", "ev")
    return "b0"


def _z_on_cb(self: Any) -> str:
    _rec(self, "on_0", "ev")
    return "o0"


def _z_after_cb(self: Any) -> None:
    _rec(self, "after_0", "ev")


def _zero_arg_callbacks() -> dict[str, Any]:
    return {
        "on_enter_state": _z_enter_state,
        "on_exit_state": _z_exit_state,
        "on_enter_s1": _z_enter_s1,
        "on_exit_s1": _z_exit_s1,
        "before_go": _z_before_go,
        "on_go": _z_on_go,
        "after_go": _z_after_go,
        "on_enter_leaf_a": _z_enter_leaf_a,
        "on_enter_a1": _z_enter_a1,
        "before_cb": _z_before_cb,
        "on_cb": _z_on_cb,
        "after_cb": _z_after_cb,
    }


def _di_attrs_callbacks() -> dict[str, Any]:
    def on_enter_state(self: Any, state: Any, model: Any) -> None:
        _rec(self, "enter_di", (state.id, getattr(model, "tag", 0)))

    def on_exit_state(self: Any, state: Any, source: Any) -> None:
        _rec(self, "exit_di", (state.id, source.id))

    def before_cb(self: Any, event: Any, source: Any, machine: Any) -> str:
        _rec(self, "before_di", (str(event), source.id, machine is self))
        return f"b:{source.id}"

    def on_cb(self: Any, source: Any, target: Any, event: Any, model: Any, val: int = 1) -> str:
        tgt_id = target.id if target is not None else None
        tag = getattr(model, "tag", 0)
        _rec(self, "on_di", (source.id, tgt_id, str(event), tag, val))
        return f"o:{source.id}->{tgt_id}:{val}:{tag}"

    def after_cb(self: Any, state: Any, event: Any) -> None:
        _rec(self, "after_di", (state.id if state is not None else None, str(event)))

    return {
        "on_enter_state": on_enter_state,
        "on_exit_state": on_exit_state,
        "before_cb": before_cb,
        "on_cb": on_cb,
        "after_cb": after_cb,
    }


def _event_data_cfg_callbacks() -> dict[str, Any]:
    def on_enter_state(self: Any, state: Any, event_data: Any) -> None:
        _rec(self, "enter_ed", (state.id, str(event_data.event)))

    def on_exit_state(self: Any, state: Any, event_data: Any) -> None:
        _rec(self, "exit_ed", (state.id, str(event_data.event)))

    def before_cb(self: Any, *args: Any, bonus: int = 10) -> str:
        _rec(self, "before_ed", (args, bonus))
        return f"bed:{len(args)}:{bonus}"

    def on_cb(
        self: Any,
        *args: Any,
        event_data: Any,
        previous_configuration: Any = None,
        new_configuration: Any = None,
        bonus: int = 10,
    ) -> str:
        prev_ids = tuple(s.id for s in previous_configuration) if previous_configuration else ()
        next_ids = tuple(s.id for s in new_configuration) if new_configuration else ()
        _rec(self, "on_ed", (str(event_data.event), args, bonus, prev_ids, next_ids))
        return f"oed:{bonus}:{len(next_ids)}"

    def after_cb(self: Any, event_data: Any, bonus: int = 10) -> None:
        _rec(self, "after_ed", (str(event_data.event), bonus))

    return {
        "on_enter_state": on_enter_state,
        "on_exit_state": on_exit_state,
        "before_cb": before_cb,
        "on_cb": on_cb,
        "after_cb": after_cb,
    }


def _listener_kwargs_prepare_callbacks() -> dict[str, Any]:
    def on_enter_state(self: Any, **kwargs: Any) -> None:
        _rec(self, "enter_kw", (kwargs["state"].id, kwargs.get("prep_token")))

    def on_exit_state(self: Any, **kwargs: Any) -> None:
        _rec(self, "exit_kw", (kwargs["state"].id, kwargs.get("prep_token")))

    def before_cb(self: Any, **kwargs: Any) -> str:
        _rec(self, "before_kw", (str(kwargs["event"]), kwargs.get("prep_token")))
        return f"bkw:{kwargs.get('prep_token')}"

    def on_cb(self: Any, **kwargs: Any) -> str:
        prev_cfg = kwargs.get("previous_configuration")
        next_cfg = kwargs.get("new_configuration")
        _rec(
            self,
            "on_kw",
            (
                str(kwargs["event"]),
                kwargs.get("prep_token"),
                kwargs.get("val", 0),
                len(prev_cfg) if prev_cfg is not None else -1,
                len(next_cfg) if next_cfg is not None else -1,
            ),
        )
        return f"okw:{kwargs.get('prep_token')}:{kwargs.get('val', 0)}"

    def after_cb(self: Any, **kwargs: Any) -> None:
        _rec(self, "after_kw", (str(kwargs["event"]), kwargs.get("prep_token")))

    return {
        "listeners": [PrepareClassListener],
        "on_enter_state": on_enter_state,
        "on_exit_state": on_exit_state,
        "before_cb": before_cb,
        "on_cb": on_cb,
        "after_cb": after_cb,
    }


def _runtime_add_listener_callbacks() -> dict[str, Any]:
    def on_enter_state(self: Any, state: Any) -> None:
        _rec(self, "enter_rt", state.id)

    def on_exit_state(self: Any, state: Any) -> None:
        _rec(self, "exit_rt", state.id)

    def before_cb(self: Any, event: Any) -> str:
        _rec(self, "before_rt", str(event))
        if not getattr(self, "_dyn_added", False):
            object.__setattr__(self, "_dyn_added", True)
            self.add_listener(DynamicTraceListener("mid_cb"))
        return "brt"

    def on_cb(self: Any, event: Any) -> str:
        _rec(self, "on_rt", str(event))
        return "ort"

    def after_cb(self: Any, event: Any) -> None:
        _rec(self, "after_rt", str(event))

    return {
        "on_enter_state": on_enter_state,
        "on_exit_state": on_exit_state,
        "before_cb": before_cb,
        "on_cb": on_cb,
        "after_cb": after_cb,
    }


CALLBACK_TIER_FACTORIES: dict[str, Callable[[], dict[str, Any]]] = {
    "zero_arg_conv": _zero_arg_callbacks,
    "inline_di_attrs": _di_attrs_callbacks,
    "decorator_event_data_cfg": _event_data_cfg_callbacks,
    "listener_kwargs_prepare": _listener_kwargs_prepare_callbacks,
    "runtime_add_listener": _runtime_add_listener_callbacks,
}


def _register_picklable_class(cls: type[StateChart], name: str) -> type[StateChart]:
    cls.__name__ = name
    cls.__qualname__ = name
    cls.__module__ = __name__
    setattr(_MODULE, name, cls)
    return cls


def _make_base_with_flags_and_cbs(profile: FlagProfile, callback_tier: str) -> type[StateChart]:
    base_name = f"_Base_{profile.name}_{callback_tier}"
    existing = getattr(_MODULE, base_name, None)
    if existing is not None:
        return cast(type[StateChart], existing)
    attrs: dict[str, Any] = {
        **profile.flag_dict(),
        **_common_helpers(),
        **CALLBACK_TIER_FACTORIES[callback_tier](),
    }
    base_cls: type[StateChart] = type(base_name, (profile.base_class,), attrs)
    return _register_picklable_class(base_cls, base_name)


# --- Declarative Dict Topology Specs (also used for IO parity) ---


def _dict_flat_self(has_error_handler: bool) -> dict[str, Any]:
    s1_on: dict[str, Any] = {
        "go": [
            {
                "target": "s2",
                "validators": "validate_ok",
                "cond": "flag_a and not flag_b",
                "before": "before_cb",
                "on": "on_cb",
                "after": "after_cb",
            }
        ],
        "self_ext": [{"target": "s1", "on": "on_cb"}],
        "self_int": [{"target": "s1", "internal": True, "on": "on_cb"}],
        "noop_tl": [{"target": None, "before": "before_cb", "on": "on_cb", "after": "after_cb"}],
        "boom": [
            {"target": "s2", "before": "boom_before", "on": "boom_on", "after": "boom_after"}
        ],
        "finish": [{"target": "done"}],
    }
    s2_on: dict[str, Any] = {
        "go": [{"target": "s1", "before": "before_cb", "on": "on_cb", "after": "after_cb"}],
        "finish": [{"target": "done"}],
    }
    if has_error_handler:
        s1_on["error_execution"] = [{"target": "err", "on": "on_error_handler"}]
        s2_on["error_execution"] = [{"target": "err", "on": "on_error_handler"}]
    states: dict[str, Any] = {
        "s1": {"initial": True, "on": s1_on},
        "s2": {"on": s2_on},
        "done": {"final": True},
    }
    if has_error_handler:
        states["err"] = {"on": {"finish": [{"target": "done"}]}}
    return states


def _dict_compound_deep(has_error_handler: bool) -> dict[str, Any]:
    outer_on: dict[str, Any] = {
        "leave_outer": [{"target": "outside", "on": "on_cb"}],
        "finish": [{"target": "top_done"}],
    }
    outside_on: dict[str, Any] = {
        "enter_deep": [{"target": "leaf_b", "on": "on_cb"}],
        "finish": [{"target": "top_done"}],
    }
    if has_error_handler:
        outer_on["error_execution"] = [{"target": "err", "on": "on_error_handler"}]
        outside_on["error_execution"] = [{"target": "err", "on": "on_error_handler"}]
    states: dict[str, Any] = {
        "outer": {
            "initial": True,
            "on": outer_on,
            "states": {
                "inner": {
                    "initial": True,
                    "on": {"done_state_inner": [{"target": "sibling", "on": "on_cb"}]},
                    "states": {
                        "leaf_a": {
                            "initial": True,
                            "on": {
                                "step": [
                                    {
                                        "target": "leaf_b",
                                        "validators": "validate_ok",
                                        "cond": "flag_a and not flag_b",
                                        "before": "before_cb",
                                        "on": "on_cb",
                                        "after": "after_cb",
                                    }
                                ],
                                "to_empty": [{"target": "empty_box", "on": "on_cb"}],
                                "boom": [
                                    {
                                        "target": "leaf_b",
                                        "before": "boom_before",
                                        "on": "boom_on",
                                        "after": "boom_after",
                                    }
                                ],
                            },
                        },
                        "leaf_b": {
                            "on": {
                                "step": [{"target": "leaf_a", "on": "on_cb"}],
                                "to_enclosing": [{"target": "inner", "on": "on_cb"}],
                                "finish_inner": [{"target": "inner_done"}],
                            }
                        },
                        "inner_done": {"final": True},
                    },
                },
                "empty_box": {
                    "on": {"done_state_empty_box": [{"target": "sibling", "on": "on_cb"}]},
                    "states": {"eb_child": {"on": {"back_inner": [{"target": "inner"}]}}},
                },
                "sibling": {
                    "on": {
                        "to_empty": [{"target": "empty_box", "on": "on_cb"}],
                        "enter_eb": [{"target": "eb_child"}],
                        "back_inner": [{"target": "inner", "on": "on_cb"}],
                        "boom": [{"target": "outside", "on": "boom_on"}],
                    }
                },
            },
        },
        "outside": {"on": outside_on},
        "top_done": {"final": True},
    }
    if has_error_handler:
        states["err"] = {"on": {"finish": [{"target": "top_done"}]}}
    return states


def _dict_parallel_regions(has_error_handler: bool) -> dict[str, Any]:
    active_on: dict[str, Any] = {
        "pause": [{"target": "idle", "on": "on_cb"}],
        "done_state_active": [{"target": "all_done", "on": "on_cb"}],
    }
    idle_on: dict[str, Any] = {
        "resume": [{"target": "active", "on": "on_cb"}],
        "finish": [{"target": "all_done"}],
        "boom": [{"target": "active", "on": "boom_on"}],
    }
    if has_error_handler:
        active_on["error_execution"] = [{"target": "err", "on": "on_error_handler"}]
        idle_on["error_execution"] = [{"target": "err", "on": "on_error_handler"}]
    states: dict[str, Any] = {
        "active": {
            "initial": True,
            "parallel": True,
            "on": active_on,
            "states": {
                "r1": {
                    "states": {
                        "a1": {
                            "initial": True,
                            "on": {
                                "step_r1": [
                                    {
                                        "target": "a2",
                                        "validators": "validate_ok",
                                        "cond": "flag_a and not flag_b",
                                        "before": "before_cb",
                                        "on": "on_cb",
                                        "after": "after_cb",
                                    }
                                ],
                                "step_both": [{"target": "a2", "on": "on_cb"}],
                                "fin_r1": [{"target": "a_done"}],
                                "boom": [{"target": "a2", "on": "boom_on"}],
                            },
                        },
                        "a2": {
                            "on": {
                                "step_r1": [{"target": "a1", "on": "on_cb"}],
                                "step_both": [{"target": "a1", "on": "on_cb"}],
                                "to_enclosing_p": [{"target": "active", "on": "on_cb"}],
                                "fin_r1": [{"target": "a_done"}],
                            }
                        },
                        "a_done": {"final": True},
                    }
                },
                "r2": {
                    "states": {
                        "b1": {
                            "initial": True,
                            "on": {
                                "step_both": [{"target": "b2", "on": "on_cb"}],
                                "fin_r2": [{"target": "b_done"}],
                            },
                        },
                        "b2": {
                            "on": {
                                "step_both": [{"target": "b1", "on": "on_cb"}],
                                "fin_r2": [{"target": "b_done"}],
                            }
                        },
                        "b_done": {"final": True},
                    }
                },
            },
        },
        "idle": {"on": idle_on},
        "all_done": {"final": True},
    }
    if has_error_handler:
        states["err"] = {"on": {"finish": [{"target": "all_done"}]}}
    return states


def _dict_history_shallow_deep(has_error_handler: bool) -> dict[str, Any]:
    lobby_on: dict[str, Any] = {
        "enter_dh": [{"target": "dh", "before": "before_cb", "on": "on_cb", "after": "after_cb"}],
        "enter_sh": [{"target": "sh", "on": "on_cb"}],
        "finish": [{"target": "done"}],
    }
    outer_on: dict[str, Any] = {
        "park": [{"target": "lobby", "on": "on_cb"}],
        "finish": [{"target": "done"}],
    }
    if has_error_handler:
        lobby_on["error_execution"] = [{"target": "err", "on": "on_error_handler"}]
        outer_on["error_execution"] = [{"target": "err", "on": "on_error_handler"}]
    states: dict[str, Any] = {
        "lobby": {"initial": True, "on": lobby_on},
        "outer": {
            "on": outer_on,
            "history": {
                "dh": {
                    "type": "deep",
                    "transitions": [{"target": "alt", "on": "on_hist_default"}],
                }
            },
            "states": {
                "inner": {
                    "initial": True,
                    "history": {"sh": {"type": "shallow"}},
                    "states": {
                        "s1": {
                            "initial": True,
                            "on": {
                                "step": [
                                    {
                                        "target": "s2",
                                        "validators": "validate_ok",
                                        "cond": "flag_a and not flag_b",
                                        "before": "before_cb",
                                        "on": "on_cb",
                                        "after": "after_cb",
                                    }
                                ],
                                "boom": [{"target": "s2", "on": "boom_on"}],
                            },
                        },
                        "s2": {
                            "on": {
                                "step": [{"target": "s1", "on": "on_cb"}],
                                "hop": [{"target": "alt", "on": "on_cb"}],
                            }
                        },
                    },
                },
                "alt": {
                    "on": {
                        "go_inner": [{"target": "inner", "on": "on_cb"}],
                        "restore_sh": [{"target": "sh", "on": "on_cb"}],
                    }
                },
            },
        },
        "done": {"final": True},
    }
    if has_error_handler:
        states["err"] = {"on": {"finish": [{"target": "done"}]}}
    return states


def _dict_eventless_internal_wildcard(has_error_handler: bool) -> dict[str, Any]:
    start_on: dict[str, Any] = {
        "kick": [
            {
                "target": "gate",
                "validators": "validate_ok",
                "cond": "flag_a and not flag_b",
                "before": "before_cb",
                "on": "do_kick",
                "after": "after_cb",
            }
        ],
        "boom": [{"target": "gate", "on": "boom_on"}],
        "finish": [{"target": "done"}],
    }
    recovered_on: dict[str, Any] = {
        "sig.*": [{"target": "start", "on": "on_cb"}],
        "boom": [{"target": "gate", "on": "boom_on"}],
        "finish": [{"target": "done"}],
    }
    if has_error_handler:
        start_on["error"] = [{"target": "err", "on": "on_error_handler"}]
        recovered_on["error"] = [{"target": "err", "on": "on_error_handler"}]
    states: dict[str, Any] = {
        "start": {"initial": True, "on": start_on},
        "gate": {
            "transitions": [{"target": "chained", "cond": "auto_ready", "on": "on_cb"}],
            "on": {"internal_hop": [{"target": "chained", "on": "on_cb"}]},
        },
        "chained": {
            "on": {
                "internal_hop": [{"target": "recovered", "on": "on_cb"}],
                "finish": [{"target": "done"}],
            }
        },
        "recovered": {"on": recovered_on},
        "done": {"final": True},
    }
    if has_error_handler:
        states["err"] = {"on": {"finish": [{"target": "done"}]}}
    return states


def _dict_compound_parallel_mix(has_error_handler: bool) -> dict[str, Any]:
    wrapper_on: dict[str, Any] = {
        "go_offline": [{"target": "offline", "on": "on_cb"}],
        "finish": [{"target": "done"}],
    }
    offline_on: dict[str, Any] = {
        "restore_wh": [{"target": "wh", "on": "on_cb"}],
        "finish": [{"target": "done"}],
    }
    if has_error_handler:
        wrapper_on["error_execution"] = [{"target": "err", "on": "on_error_handler"}]
        offline_on["error_execution"] = [{"target": "err", "on": "on_error_handler"}]
    states: dict[str, Any] = {
        "wrapper": {
            "initial": True,
            "on": wrapper_on,
            "history": {"wh": {"type": "deep"}},
            "states": {
                "work": {
                    "initial": True,
                    "parallel": True,
                    "on": {
                        "to_standby": [{"target": "standby", "on": "on_cb"}],
                        "done_state_work": [{"target": "standby", "on": "on_cb"}],
                    },
                    "states": {
                        "lane_a": {
                            "states": {
                                "a1": {
                                    "initial": True,
                                    "on": {
                                        "advance": [
                                            {
                                                "target": "a2",
                                                "validators": "validate_ok",
                                                "cond": "flag_a and not flag_b",
                                                "before": "before_cb",
                                                "on": "on_cb",
                                                "after": "after_cb",
                                            }
                                        ],
                                        "fin_lanes": [{"target": "a_fin"}],
                                        "boom": [{"target": "a2", "on": "boom_on"}],
                                    },
                                },
                                "a2": {
                                    "on": {
                                        "to_wrapper": [{"target": "wrapper", "on": "on_cb"}],
                                        "fin_lanes": [{"target": "a_fin"}],
                                    }
                                },
                                "a_fin": {"final": True},
                            }
                        },
                        "lane_b": {
                            "states": {
                                "b1": {
                                    "initial": True,
                                    "on": {
                                        "advance": [{"target": "b2", "on": "on_cb"}],
                                        "fin_lanes": [{"target": "b_fin"}],
                                    },
                                },
                                "b2": {"on": {"fin_lanes": [{"target": "b_fin"}]}},
                                "b_fin": {"final": True},
                            }
                        },
                    },
                },
                "standby": {"on": {"boom": [{"target": "offline", "on": "boom_on"}]}},
            },
        },
        "offline": {"on": offline_on},
        "done": {"final": True},
    }
    if has_error_handler:
        states["err"] = {"on": {"finish": [{"target": "done"}]}}
    return states


DICT_TOPOLOGIES: dict[str, Callable[[bool], dict[str, Any]]] = {
    "flat_self": _dict_flat_self,
    "compound_deep": _dict_compound_deep,
    "parallel_regions": _dict_parallel_regions,
    "history_shallow_deep": _dict_history_shallow_deep,
    "eventless_internal_wildcard": _dict_eventless_internal_wildcard,
    "compound_parallel_mix": _dict_compound_parallel_mix,
}


def _dec_enter_cb(self: Any, state: Any) -> None:
    _rec(self, "dec_enter", state.id)


def _dec_on_cb(self: Any, event: Any) -> None:
    _rec(self, "dec_on", str(event))


# --- Python Class DSL Topology Builders ---


def _dsl_flat_self(base_cls: type[StateChart], has_err: bool, use_dec: bool) -> type[StateChart]:
    class FlatSelfChart(base_cls):  # type: ignore[valid-type, misc]
        s1 = State(initial=True)
        s2 = State()
        done = State(final=True)

        go = s1.to(
            s2,
            validators="validate_ok",
            cond="flag_a and not flag_b",
            before="before_cb",
            on="on_cb",
            after="after_cb",
        ) | s2.to(s1, before="before_cb", on="on_cb", after="after_cb")
        self_ext = s1.to.itself(on="on_cb")
        self_int = s1.to.itself(internal=True, on="on_cb")
        noop_tl = s1.to(None, before="before_cb", on="on_cb", after="after_cb")
        boom = s1.to(s2, before="boom_before", on="boom_on", after="boom_after")
        if has_err:
            err = State()
            finish = s1.to(done) | s2.to(done) | err.to(done)
            error_execution = s1.to(err, on="on_error_handler") | s2.to(err, on="on_error_handler")
        else:
            finish = s1.to(done) | s2.to(done)
        if use_dec:
            s2.enter(_dec_enter_cb)
            self_int.on(_dec_on_cb)

    return FlatSelfChart


def _dsl_compound_deep(
    base_cls: type[StateChart], has_err: bool, use_dec: bool
) -> type[StateChart]:
    class CompoundDeepChart(base_cls):  # type: ignore[valid-type, misc]
        class outer(State.Compound, initial=True):
            class inner(State.Compound, initial=True):
                leaf_a = State(initial=True)
                leaf_b = State()
                inner_done = State(final=True)

                step = leaf_a.to(
                    leaf_b,
                    validators="validate_ok",
                    cond="flag_a and not flag_b",
                    before="before_cb",
                    on="on_cb",
                    after="after_cb",
                ) | leaf_b.to(leaf_a, on="on_cb")
                finish_inner = leaf_b.to(inner_done)
                boom = leaf_a.to(leaf_b, before="boom_before", on="boom_on", after="boom_after")

            class empty_box(State.Compound):
                eb_child = State()

            sibling = State()

            to_enclosing = inner.leaf_b.to(inner, on="on_cb")
            to_empty = inner.leaf_a.to(empty_box, on="on_cb") | sibling.to(empty_box, on="on_cb")
            enter_eb = sibling.to(empty_box.eb_child)
            done_state_empty_box = empty_box.to(sibling, on="on_cb")
            done_state_inner = inner.to(sibling, on="on_cb")
            back_inner = empty_box.eb_child.to(inner) | sibling.to(inner, on="on_cb")

        outside = State()
        top_done = State(final=True)

        leave_outer = outer.to(outside, on="on_cb")
        enter_deep = outside.to(outer.inner.leaf_b, on="on_cb")
        boom_sib = Event(outer.sibling.to(outside, on="boom_on"), id="boom")
        if has_err:
            err = State()
            finish = outer.to(top_done) | outside.to(top_done) | err.to(top_done)
            error_execution = outer.to(err, on="on_error_handler") | outside.to(
                err, on="on_error_handler"
            )
        else:
            finish = outer.to(top_done) | outside.to(top_done)
        if use_dec:
            outer.sibling.enter(_dec_enter_cb)

    return CompoundDeepChart


def _dsl_parallel_regions(
    base_cls: type[StateChart], has_err: bool, use_dec: bool
) -> type[StateChart]:
    class ParallelRegionsChart(base_cls):  # type: ignore[valid-type, misc]
        class active(State.Parallel, initial=True):
            class r1(State.Compound):
                a1 = State(initial=True)
                a2 = State()
                a_done = State(final=True)

                step_r1 = a1.to(
                    a2,
                    validators="validate_ok",
                    cond="flag_a and not flag_b",
                    before="before_cb",
                    on="on_cb",
                    after="after_cb",
                ) | a2.to(a1, on="on_cb")
                step_both = a1.to(a2, on="on_cb") | a2.to(a1, on="on_cb")
                fin_r1 = a1.to(a_done) | a2.to(a_done)
                boom = a1.to(a2, on="boom_on")

            class r2(State.Compound):
                b1 = State(initial=True)
                b2 = State()
                b_done = State(final=True)

                step_both = b1.to(b2, on="on_cb") | b2.to(b1, on="on_cb")
                fin_r2 = b1.to(b_done) | b2.to(b_done)

        idle = State()
        all_done = State(final=True)

        to_enclosing_p = active.r1.a2.to(active, on="on_cb")
        pause = active.to(idle, on="on_cb")
        resume = idle.to(active, on="on_cb")
        done_state_active = active.to(all_done, on="on_cb")
        boom_idle = Event(idle.to(active, on="boom_on"), id="boom")
        if has_err:
            err = State()
            finish = idle.to(all_done) | err.to(all_done)
            error_execution = active.to(err, on="on_error_handler") | idle.to(
                err, on="on_error_handler"
            )
        else:
            finish = idle.to(all_done)
        if use_dec:
            idle.enter(_dec_enter_cb)

    return ParallelRegionsChart


def _dsl_history_shallow_deep(
    base_cls: type[StateChart], has_err: bool, use_dec: bool
) -> type[StateChart]:
    class HistoryChart(base_cls):  # type: ignore[valid-type, misc]
        lobby = State(initial=True)

        class outer(State.Compound):
            class inner(State.Compound, initial=True):
                s1 = State(initial=True)
                s2 = State()
                sh = HistoryState()

                step = s1.to(
                    s2,
                    validators="validate_ok",
                    cond="flag_a and not flag_b",
                    before="before_cb",
                    on="on_cb",
                    after="after_cb",
                ) | s2.to(s1, on="on_cb")
                boom = s1.to(s2, on="boom_on")

            alt = State()
            dh = HistoryState(type="deep")
            dh.to(alt, on="on_hist_default")

            hop = inner.s2.to(alt, on="on_cb")
            go_inner = alt.to(inner, on="on_cb")
            restore_sh = alt.to(inner.sh, on="on_cb")

        done = State(final=True)

        enter_dh = lobby.to(outer.dh, before="before_cb", on="on_cb", after="after_cb")
        enter_sh = lobby.to(outer.inner.sh, on="on_cb")
        park = outer.to(lobby, on="on_cb")
        if has_err:
            err = State()
            finish = lobby.to(done) | outer.to(done) | err.to(done)
            error_execution = lobby.to(err, on="on_error_handler") | outer.to(
                err, on="on_error_handler"
            )
        else:
            finish = lobby.to(done) | outer.to(done)
        if use_dec:
            outer.alt.enter(_dec_enter_cb)

    return HistoryChart


def _dsl_eventless_internal_wildcard(
    base_cls: type[StateChart], has_err: bool, use_dec: bool
) -> type[StateChart]:
    class EventlessWildcardChart(base_cls):  # type: ignore[valid-type, misc]
        start = State(initial=True)
        gate = State()
        chained = State()
        recovered = State()
        done = State(final=True)

        kick = start.to(
            gate,
            validators="validate_ok",
            cond="flag_a and not flag_b",
            before="before_cb",
            on="do_kick",
            after="after_cb",
        )
        gate.to(chained, cond="auto_ready", on="on_cb")
        internal_hop = gate.to(chained, on="on_cb") | chained.to(recovered, on="on_cb")
        sig_reset = Event(recovered.to(start, on="on_cb"), id="sig.*")
        boom = start.to(gate, on="boom_on") | recovered.to(gate, on="boom_on")
        if has_err:
            err = State()
            finish = start.to(done) | chained.to(done) | recovered.to(done) | err.to(done)
            error = start.to(err, on="on_error_handler") | recovered.to(err, on="on_error_handler")
        else:
            finish = start.to(done) | chained.to(done) | recovered.to(done)
        if use_dec:
            recovered.enter(_dec_enter_cb)

    return EventlessWildcardChart


def _dsl_compound_parallel_mix(
    base_cls: type[StateChart], has_err: bool, use_dec: bool
) -> type[StateChart]:
    class CompoundParallelMixChart(base_cls):  # type: ignore[valid-type, misc]
        class wrapper(State.Compound, initial=True):
            class work(State.Parallel, initial=True):
                class lane_a(State.Compound):
                    a1 = State(initial=True)
                    a2 = State()
                    a_fin = State(final=True)

                    advance = a1.to(
                        a2,
                        validators="validate_ok",
                        cond="flag_a and not flag_b",
                        before="before_cb",
                        on="on_cb",
                        after="after_cb",
                    )
                    fin_lanes = a1.to(a_fin) | a2.to(a_fin)
                    boom = a1.to(a2, on="boom_on")

                class lane_b(State.Compound):
                    b1 = State(initial=True)
                    b2 = State()
                    b_fin = State(final=True)

                    advance = b1.to(b2, on="on_cb")
                    fin_lanes = b1.to(b_fin) | b2.to(b_fin)

            standby = State()
            wh = HistoryState(type="deep")

            to_standby = work.to(standby, on="on_cb")
            done_state_work = work.to(standby, on="on_cb")

        offline = State()
        done = State(final=True)

        to_wrapper = wrapper.work.lane_a.a2.to(wrapper, on="on_cb")
        go_offline = wrapper.to(offline, on="on_cb")
        restore_wh = offline.to(wrapper.wh, on="on_cb")
        boom_st = Event(wrapper.standby.to(offline, on="boom_on"), id="boom")
        if has_err:
            err = State()
            finish = wrapper.to(done) | offline.to(done) | err.to(done)
            error_execution = wrapper.to(err, on="on_error_handler") | offline.to(
                err, on="on_error_handler"
            )
        else:
            finish = wrapper.to(done) | offline.to(done)
        if use_dec:
            offline.enter(_dec_enter_cb)

    return CompoundParallelMixChart


DSL_TOPOLOGIES: dict[str, Callable[[type[StateChart], bool, bool], type[StateChart]]] = {
    "flat_self": _dsl_flat_self,
    "compound_deep": _dsl_compound_deep,
    "parallel_regions": _dsl_parallel_regions,
    "history_shallow_deep": _dsl_history_shallow_deep,
    "eventless_internal_wildcard": _dsl_eventless_internal_wildcard,
    "compound_parallel_mix": _dsl_compound_parallel_mix,
}


def build_chart_class(
    frontend: str,
    topology: str,
    flags_name: str,
    callback_tier: str,
) -> type[StateChart]:
    """Build (and cache for picklability) a chart class for the given axis combination."""
    cache_key = (frontend, topology, flags_name, callback_tier)
    cached = _CLASS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    profile = FLAG_PROFILES[flags_name]
    cls_name = f"Chart_{frontend}_{topology}_{flags_name}_{callback_tier}"
    use_dec = callback_tier == "decorator_event_data_cfg" and frontend in ("dsl", "subclass_mro")

    if frontend == "io_dict":
        extra: dict[str, Any] = {
            **profile.flag_dict(),
            **_common_helpers(),
            **CALLBACK_TIER_FACTORIES[callback_tier](),
        }
        cls = create_machine_class_from_definition(
            cls_name,
            states=DICT_TOPOLOGIES[topology](profile.has_error_handler),
            base_class=profile.base_class,
            **extra,
        )
    else:
        base_cls = _make_base_with_flags_and_cbs(profile, callback_tier)
        cls = DSL_TOPOLOGIES[topology](base_cls, profile.has_error_handler, use_dec)
        if frontend == "subclass_mro":
            parent = _register_picklable_class(cls, f"Parent_{cls_name}")

            class SubChart(parent):  # type: ignore[valid-type, misc]
                def after_cb(self, *args: Any, **kwargs: Any) -> None:
                    _rec(self, "sub_after", "mro")

            cls = SubChart

    _register_picklable_class(cls, cls_name)
    _CLASS_CACHE[cache_key] = cls
    return cls


# --- Action sequences & initial external model states per topology ---


TOPOLOGY_INITIAL_SCALAR: dict[str, str] = {
    "flat_self": "s1",
    "compound_deep": "leaf_a",
    "parallel_regions": "a1",
    "history_shallow_deep": "lobby",
    "eventless_internal_wildcard": "start",
    "compound_parallel_mix": "a1",
}

TOPOLOGY_INITIAL_SET: dict[str, tuple[str, ...]] = {
    "flat_self": ("s1",),
    "compound_deep": ("outer", "inner", "leaf_a"),
    "parallel_regions": ("active", "r1", "a1", "r2", "b1"),
    "history_shallow_deep": ("lobby",),
    "eventless_internal_wildcard": ("start",),
    "compound_parallel_mix": ("wrapper", "work", "lane_a", "a1", "lane_b", "b1"),
}


def build_action_sequence(topology: str, boundary: str) -> list[StepAction]:
    """Return a deterministic event/mutation sequence for ``topology`` + ``boundary``."""
    base_events = _base_events_for_topology(topology)
    actions: list[StepAction] = []
    for idx, (ev, args, kw) in enumerate(base_events):
        kind = _pick_dispatch_kind(boundary, idx)
        actions.append(StepAction(kind=kind, event=ev, args=args, kwargs=kw))

    if boundary == "ext_model_scalar":
        actions.insert(2, StepAction(kind=ActionKind.SWAP_MODEL, tag="swap2"))
    elif boundary == "pickle_mid_run":
        mid = max(2, len(actions) // 2)
        actions.insert(mid, StepAction(kind=ActionKind.PICKLE, tag="mid"))
        actions.append(StepAction(kind=ActionKind.PICKLE, tag="end"))
    elif boundary == "strenum_and_event":
        actions.insert(3, StepAction(kind=ActionKind.ADD_LISTENER, tag="prep_late"))

    return actions


def _pick_dispatch_kind(boundary: str, idx: int) -> ActionKind:
    if boundary == "strenum_and_event":
        return (ActionKind.SEND_ENUM, ActionKind.SEND_EVENT, ActionKind.ATTR_CALL)[idx % 3]
    if idx % 2 == 0:
        return ActionKind.ATTR_CALL
    return ActionKind.SEND


def _base_events_for_topology(
    topology: str,
) -> list[tuple[str, tuple[Any, ...], tuple[tuple[str, Any], ...]]]:
    if topology == "flat_self":
        return [
            ("go", (), (("allow", False),)),
            ("self_int", (), ()),
            ("noop_tl", ("pos1",), (("bonus", 7),)),
            ("self_ext", (), ()),
            ("go", (), (("allow", True), ("val", 3))),
            ("unknown_ev", (), ()),
            ("go", (), (("allow", True), ("val", 4))),
            ("boom", (), (("fail_phase", "on"),)),
            ("finish", (), ()),
            ("go", (), ()),
        ]
    if topology == "compound_deep":
        return [
            ("step", (), (("allow", False),)),
            ("step", (), (("allow", True), ("val", 2))),
            ("to_enclosing", (), ()),
            ("to_empty", (), ()),
            ("back_inner", (), ()),
            ("leave_outer", (), ()),
            ("enter_deep", (), ()),
            ("finish_inner", (), ()),
            ("boom", (), (("fail_phase", "on"),)),
            ("finish", (), ()),
        ]
    if topology == "parallel_regions":
        return [
            ("step_r1", (), (("allow", False),)),
            ("step_r1", (), (("allow", True), ("val", 5))),
            ("to_enclosing_p", (), ()),
            ("step_both", (), ()),
            ("pause", (), ()),
            ("resume", (), ()),
            ("boom", (), (("fail_phase", "on"),)),
            ("fin_r1", (), ()),
            ("fin_r2", (), ()),
            ("finish", (), ()),
        ]
    if topology == "history_shallow_deep":
        return [
            ("enter_dh", (), ()),
            ("park", (), ()),
            ("enter_sh", (), ()),
            ("step", (), (("allow", False),)),
            ("step", (), (("allow", True), ("val", 6))),
            ("park", (), ()),
            ("enter_dh", (), ()),
            ("hop", (), ()),
            ("restore_sh", (), ()),
            ("boom", (), (("fail_phase", "on"),)),
            ("finish", (), ()),
        ]
    if topology == "eventless_internal_wildcard":
        return [
            ("kick", (), (("allow", False),)),
            ("kick", (), (("allow", True), ("mode", "auto"))),
            ("sig.reset", (), ()),
            ("kick", (), (("allow", True), ("mode", "raise"))),
            ("unknown_ev", (), ()),
            ("boom", (), (("fail_phase", "on"),)),
            ("finish", (), ()),
        ]
    if topology == "compound_parallel_mix":
        return [
            ("advance", (), (("allow", False),)),
            ("advance", (), (("allow", True), ("val", 9))),
            ("to_wrapper", (), ()),
            ("go_offline", (), ()),
            ("restore_wh", (), ()),
            ("fin_lanes", (), ()),
            ("boom", (), (("fail_phase", "on"),)),
            ("finish", (), ()),
        ]
    raise ValueError(f"Unknown topology: {topology}")


def make_instance_factory(
    cls: type[StateChart],
    topology: str,
    boundary: str,
    *,
    async_mode: bool,
) -> tuple[Callable[[], StateChart], Callable[[StateChart], Any] | None]:
    """Return ``(make_sm, swap_model_factory)`` for the requested boundary mode."""
    listeners: list[object] = [AsyncNoopListener()] if async_mode else []

    if boundary == "ext_model_scalar":
        init_val = TOPOLOGY_INITIAL_SCALAR[topology]

        def make_scalar() -> StateChart:
            model = ExternalDomainModel(initial_status=init_val, tag=1)
            return cls(model=model, state_field="status", listeners=list(listeners))

        def swap_model(sm: StateChart) -> ExternalDomainModel:
            current = sm.current_state_value
            copied = OrderedSet(current) if isinstance(current, OrderedSet) else current
            return ExternalDomainModel(initial_status=copied, tag=2)

        return make_scalar, swap_model

    if boundary == "ext_model_set":
        init_tuple = TOPOLOGY_INITIAL_SET[topology]

        def make_set() -> StateChart:
            raw: Any = set(init_tuple) if len(init_tuple) > 1 else init_tuple[0]
            model = ExternalDomainModel(initial_status=raw, tag=3)
            return cls(model=model, state_field="status", listeners=list(listeners))

        return make_set, None

    def make_default() -> StateChart:
        return cls(listeners=list(listeners))

    return make_default, None


# --- Schema-validated native JSON IO document builder for frontend equivalence ---


def build_native_json_document(topology: str, profile: FlagProfile) -> str:
    """Build a schema-valid native JSON document matching the declarative topology."""
    states = _native_states_for_topology(topology, profile.has_error_handler)
    doc = {
        "name": f"Json_{topology}_{profile.name}",
        "options": profile.effective_flags(),
        "states": states,
    }
    return json.dumps(doc)


def _native_states_for_topology(topology: str, has_err: bool) -> dict[str, Any]:
    if topology == "flat_self":
        s1_t: list[dict[str, Any]] = [
            {"event": "go", "target": "s2", "on": "record_on"},
            {"event": "self_ext", "target": "s1", "on": "record_on"},
            {"event": "self_int", "target": "s1", "internal": True, "on": "record_on"},
            {"event": "noop_tl", "on": "record_on"},
            {"event": "finish", "target": "done"},
        ]
        s2_t: list[dict[str, Any]] = [
            {"event": "go", "target": "s1", "on": "record_on"},
            {"event": "finish", "target": "done"},
        ]
        if has_err:
            s1_t.append({"event": "error.execution", "target": "err", "on": "record_err"})
            s2_t.append({"event": "error.execution", "target": "err", "on": "record_err"})
        states: dict[str, Any] = {
            "s1": {
                "initial": True,
                "enter": "record_enter",
                "exit": "record_exit",
                "transitions": s1_t,
            },
            "s2": {"enter": "record_enter", "exit": "record_exit", "transitions": s2_t},
            "done": {"final": True, "enter": "record_enter"},
        }
        if has_err:
            states["err"] = {
                "enter": "record_enter",
                "transitions": [{"event": "finish", "target": "done"}],
            }
        return states
    if topology == "compound_deep":
        return {
            "outer": {
                "initial": True,
                "enter": "record_enter",
                "exit": "record_exit",
                "transitions": [
                    {"event": "leave_outer", "target": "outside", "on": "record_on"},
                    {"event": "finish", "target": "top_done"},
                ],
                "states": {
                    "inner": {
                        "initial": True,
                        "enter": "record_enter",
                        "exit": "record_exit",
                        "transitions": [
                            {"event": "done.state.inner", "target": "sibling", "on": "record_on"}
                        ],
                        "states": {
                            "leaf_a": {
                                "initial": True,
                                "enter": "record_enter",
                                "exit": "record_exit",
                                "transitions": [
                                    {"event": "step", "target": "leaf_b", "on": "record_on"},
                                    {
                                        "event": "to_empty",
                                        "target": "empty_box",
                                        "on": "record_on",
                                    },
                                ],
                            },
                            "leaf_b": {
                                "enter": "record_enter",
                                "exit": "record_exit",
                                "transitions": [
                                    {"event": "step", "target": "leaf_a", "on": "record_on"},
                                    {
                                        "event": "to_enclosing",
                                        "target": "inner",
                                        "on": "record_on",
                                    },
                                    {"event": "finish_inner", "target": "inner_done"},
                                ],
                            },
                            "inner_done": {"final": True, "enter": "record_enter"},
                        },
                    },
                    "empty_box": {
                        "enter": "record_enter",
                        "exit": "record_exit",
                        "transitions": [
                            {
                                "event": "done.state.empty_box",
                                "target": "sibling",
                                "on": "record_on",
                            }
                        ],
                        "states": {
                            "eb_child": {
                                "enter": "record_enter",
                                "transitions": [{"event": "back_inner", "target": "inner"}],
                            }
                        },
                    },
                    "sibling": {
                        "enter": "record_enter",
                        "transitions": [
                            {"event": "enter_eb", "target": "eb_child"},
                            {"event": "back_inner", "target": "inner", "on": "record_on"},
                        ],
                    },
                },
            },
            "outside": {
                "enter": "record_enter",
                "transitions": [
                    {"event": "enter_deep", "target": "leaf_b", "on": "record_on"},
                    {"event": "finish", "target": "top_done"},
                ],
            },
            "top_done": {"final": True, "enter": "record_enter"},
        }
    if topology == "parallel_regions":
        return {
            "active": {
                "initial": True,
                "parallel": True,
                "enter": "record_enter",
                "exit": "record_exit",
                "transitions": [
                    {"event": "pause", "target": "idle", "on": "record_on"},
                    {"event": "done.state.active", "target": "all_done", "on": "record_on"},
                ],
                "states": {
                    "r1": {
                        "states": {
                            "a1": {
                                "initial": True,
                                "enter": "record_enter",
                                "transitions": [
                                    {"event": "step_both", "target": "a2", "on": "record_on"},
                                    {"event": "fin_r1", "target": "a_done"},
                                ],
                            },
                            "a2": {
                                "enter": "record_enter",
                                "transitions": [
                                    {"event": "step_both", "target": "a1", "on": "record_on"},
                                    {
                                        "event": "to_enclosing_p",
                                        "target": "active",
                                        "on": "record_on",
                                    },
                                    {"event": "fin_r1", "target": "a_done"},
                                ],
                            },
                            "a_done": {"final": True, "enter": "record_enter"},
                        }
                    },
                    "r2": {
                        "states": {
                            "b1": {
                                "initial": True,
                                "enter": "record_enter",
                                "transitions": [
                                    {"event": "step_both", "target": "b2", "on": "record_on"},
                                    {"event": "fin_r2", "target": "b_done"},
                                ],
                            },
                            "b2": {
                                "enter": "record_enter",
                                "transitions": [
                                    {"event": "step_both", "target": "b1", "on": "record_on"},
                                    {"event": "fin_r2", "target": "b_done"},
                                ],
                            },
                            "b_done": {"final": True, "enter": "record_enter"},
                        }
                    },
                },
            },
            "idle": {
                "enter": "record_enter",
                "transitions": [
                    {"event": "resume", "target": "active", "on": "record_on"},
                    {"event": "finish", "target": "all_done"},
                ],
            },
            "all_done": {"final": True, "enter": "record_enter"},
        }
    raise ValueError(f"Unsupported native JSON topology: {topology}")


def load_validated_json_chart(topology: str, profile: FlagProfile) -> type[StateChart]:
    """Load a schema-validated JSON chart via ``statemachine.io.load(..., validate=True)``."""
    raw = build_native_json_document(topology, profile)
    return io_load(raw, format="json", validate=True)
