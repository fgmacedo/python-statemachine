"""Layer B: Seeded stateful differential equivalence test suite.

Generates deterministic random statechart topologies, flag combinations, DI tiers, fault
injections (across all 5 microstep phases: before/exit/on/enter/after), and 25-35 step
action sequences per seed, asserting step-by-step parity across:
  1. SyncEngine default (fast path)
  2. SyncEngine forced reference microstep
  3. AsyncEngine
"""

from __future__ import annotations

import random
import sys
from dataclasses import dataclass
from inspect import iscoroutine
from typing import Any

import pytest
from statemachine.io import create_machine_class_from_definition
from statemachine.orderedset import OrderedSet

from statemachine import StateChart
from tests.equivalence.builders import ExternalDomainModel
from tests.equivalence.builders import PrepareClassListener
from tests.equivalence.oracle import ActionKind
from tests.equivalence.oracle import AsyncNoopListener
from tests.equivalence.oracle import DynamicTraceListener
from tests.equivalence.oracle import StepAction
from tests.equivalence.oracle import assert_snapshots_equal
from tests.equivalence.oracle import record_trace as _rec
from tests.equivalence.oracle import run_async_sequence
from tests.equivalence.oracle import run_sync_sequence

_MODULE = sys.modules[__name__]
_SEED_CLASS_CACHE: dict[int, tuple[type[StateChart], SeedSpec]] = {}

SEEDS = tuple(range(32))


@dataclass(frozen=True)
class SeedSpec:
    seed: int
    topo_kind: str
    flags: dict[str, bool]
    has_error_handler: bool
    di_mode: str
    use_external_model: bool
    events: tuple[str, ...]
    initial_scalar: str


def _maybe_fail(phase: str, fail_phase: str | None) -> None:
    if fail_phase == phase:
        raise RuntimeError(f"fail_{phase}")


def _raise_internal_safe(sm: Any, event_name: str) -> None:
    res = sm.raise_(event_name)
    if iscoroutine(res):
        res.close()


def _s_cond_allow(self: Any, allow: bool = True) -> bool:
    _rec(self, "cond", allow)
    return bool(allow)


def _s_cond_alt(self: Any, alt: bool = False) -> bool:
    _rec(self, "cond_alt", alt)
    return bool(alt)


def _s_cond_auto(self: Any) -> bool:
    return bool(getattr(self, "_auto_flag", False))


def _s_val_check(self: Any, reject: bool = False) -> None:
    _rec(self, "val", reject)
    if reject:
        raise ValueError("rejected")


def _s_on_err(self: Any, error: Any = None) -> str:
    _rec(self, "err", type(error).__name__ if error is not None else "none")
    return "err_ok"


def _s_on_hist_def(self: Any) -> str:
    _rec(self, "hdef", "default")
    return "hdef"


def _s_before_act(
    self: Any,
    *args: Any,
    event: Any = None,
    source: Any = None,
    fail_phase: str | None = None,
    mid_add: bool = False,
    **kwargs: Any,
) -> str:
    _rec(self, "before", (str(event), source.id if source else None, args, fail_phase))
    if mid_add and not getattr(self, "_mid_added", False):
        object.__setattr__(self, "_mid_added", True)
        self.add_listener(DynamicTraceListener("mid"))
    _maybe_fail("before", fail_phase)
    return f"b:{str(event)}"


def _s_on_act_zero(self: Any) -> str:
    _rec(self, "on0", "ok")
    return "on0"


def _s_on_act_di(
    self: Any,
    source: Any,
    target: Any,
    event: Any,
    model: Any,
    val: int = 0,
    fail_phase: str | None = None,
    raise_ev: str | None = None,
    set_auto: bool = False,
) -> str:
    tgt = target.id if target is not None else None
    _rec(self, "on_di", (source.id, tgt, str(event), getattr(model, "tag", 0), val))
    if set_auto:
        object.__setattr__(self, "_auto_flag", True)
    if raise_ev:
        _raise_internal_safe(self, raise_ev)
    _maybe_fail("on", fail_phase)
    return f"di:{source.id}->{tgt}:{val}"


def _s_on_act_cfg(
    self: Any,
    *args: Any,
    event_data: Any,
    previous_configuration: Any = None,
    new_configuration: Any = None,
    fail_phase: str | None = None,
    raise_ev: str | None = None,
    set_auto: bool = False,
) -> str:
    prev_ids = tuple(s.id for s in previous_configuration) if previous_configuration else ()
    next_ids = tuple(s.id for s in new_configuration) if new_configuration else ()
    _rec(self, "on_cfg", (str(event_data.event), args, prev_ids, next_ids))
    if set_auto:
        object.__setattr__(self, "_auto_flag", True)
    if raise_ev:
        _raise_internal_safe(self, raise_ev)
    _maybe_fail("on", fail_phase)
    return f"cfg:{len(prev_ids)}->{len(next_ids)}"


def _s_on_act_kw(self: Any, **kwargs: Any) -> str:
    _rec(
        self,
        "on_kw",
        (str(kwargs["event"]), kwargs.get("prep_token"), kwargs.get("val", 0)),
    )
    if kwargs.get("set_auto"):
        object.__setattr__(self, "_auto_flag", True)
    raise_ev = kwargs.get("raise_ev")
    if raise_ev:
        _raise_internal_safe(self, raise_ev)
    _maybe_fail("on", kwargs.get("fail_phase"))
    return f"kw:{kwargs.get('prep_token')}:{kwargs.get('val', 0)}"


def _s_after_act(
    self: Any, state: Any = None, event: Any = None, fail_phase: str | None = None
) -> None:
    _rec(self, "after", (state.id if state is not None else None, str(event)))
    _maybe_fail("after", fail_phase)


def _s_on_exit_state(self: Any, state: Any, fail_phase: str | None = None) -> None:
    _rec(self, "exit", state.id)
    _maybe_fail("exit", fail_phase)


def _s_on_enter_state(self: Any, state: Any, fail_phase: str | None = None) -> None:
    _rec(self, "enter", state.id)
    if state.id == "auto_tgt":
        object.__setattr__(self, "_auto_flag", False)
    _maybe_fail("enter", fail_phase)


_SEED_ON_BY_MODE: dict[str, Any] = {
    "zero": _s_on_act_zero,
    "di": _s_on_act_di,
    "cfg": _s_on_act_cfg,
    "kw_prep": _s_on_act_kw,
}


def _seed_callbacks(di_mode: str) -> dict[str, Any]:
    """Return picklable callbacks with fault injection across all 5 microstep phases."""
    attrs: dict[str, Any] = {
        "cond_allow": _s_cond_allow,
        "cond_alt": _s_cond_alt,
        "cond_auto": _s_cond_auto,
        "val_check": _s_val_check,
        "on_err": _s_on_err,
        "on_hist_def": _s_on_hist_def,
        "before_act": _s_before_act,
        "on_act": _SEED_ON_BY_MODE[di_mode],
        "after_act": _s_after_act,
        "on_exit_state": _s_on_exit_state,
        "on_enter_state": _s_on_enter_state,
    }
    if di_mode == "kw_prep":
        attrs["listeners"] = [PrepareClassListener]
    return attrs


def _gen_flat_states(
    rng: random.Random, has_err: bool, with_eventless: bool
) -> tuple[dict[str, Any], tuple[str, ...], str]:
    n_states = rng.randint(3, 4)
    names = [f"s{i}" for i in range(n_states)]
    events = ["e0", "e1", "e2", "e_self", "e_int", "e_tl", "e_fin"]
    states: dict[str, Any] = {}
    for idx, sid in enumerate(names):
        nxt = names[(idx + 1) % n_states]
        alt = names[(idx + 2) % n_states]
        on_map: dict[str, Any] = {
            "e0": [
                {
                    "target": alt,
                    "cond": "cond_alt",
                    "before": "before_act",
                    "on": "on_act",
                    "after": "after_act",
                },
                {
                    "target": nxt,
                    "validators": "val_check",
                    "cond": "cond_allow",
                    "before": "before_act",
                    "on": "on_act",
                    "after": "after_act",
                },
            ],
            "e1": [{"target": nxt, "on": "on_act", "after": "after_act"}],
            "e2": [{"target": alt, "before": "before_act", "on": "on_act"}],
            "e_self": [{"target": sid, "on": "on_act"}],
            "e_int": [{"target": sid, "internal": True, "on": "on_act"}],
            "e_tl": [
                {"target": None, "before": "before_act", "on": "on_act", "after": "after_act"}
            ],
            "e_fin": [{"target": "done"}],
        }
        if has_err:
            on_map["error_execution"] = [{"target": "err", "on": "on_err"}]
        sdef: dict[str, Any] = {"on": on_map}
        if idx == 0:
            sdef["initial"] = True
        if with_eventless and idx == 1:
            sdef["transitions"] = [{"target": "auto_tgt", "cond": "cond_auto", "on": "on_act"}]
        states[sid] = sdef

    if with_eventless:
        auto_on: dict[str, Any] = {
            "e0": [{"target": "s0", "on": "on_act"}],
            "e1": [{"target": "s0", "on": "on_act"}],
            "e_fin": [{"target": "done"}],
        }
        if has_err:
            auto_on["error_execution"] = [{"target": "err", "on": "on_err"}]
        states["auto_tgt"] = {"on": auto_on}

    if has_err:
        states["err"] = {
            "on": {
                "e0": [{"target": "s0", "on": "on_act"}],
                "e_fin": [{"target": "done"}],
            }
        }
    states["done"] = {"final": True}
    return states, tuple(events), "s0"


def _gen_compound_states(
    rng: random.Random, has_err: bool
) -> tuple[dict[str, Any], tuple[str, ...], str]:
    hist_type = rng.choice(["shallow", "deep"])
    with_hist_default = rng.choice([True, False])
    hist_def: dict[str, Any] = {"type": hist_type}
    if with_hist_default:
        hist_def["transitions"] = [{"target": "c2", "on": "on_hist_def"}]

    outer_on: dict[str, Any] = {
        "e_leave": [
            {"target": "outside", "before": "before_act", "on": "on_act", "after": "after_act"}
        ],
        "e_fin": [{"target": "done"}],
    }
    outside_on: dict[str, Any] = {
        "e_hist": [{"target": "h", "before": "before_act", "on": "on_act", "after": "after_act"}],
        "e_enter": [{"target": "c1", "on": "on_act"}],
        "e_fin": [{"target": "done"}],
    }
    if has_err:
        outer_on["error_execution"] = [{"target": "err", "on": "on_err"}]
        outside_on["error_execution"] = [{"target": "err", "on": "on_err"}]

    states: dict[str, Any] = {
        "outside": {"initial": True, "on": outside_on},
        "outer": {
            "on": outer_on,
            "history": {"h": hist_def},
            "states": {
                "sub": {
                    "initial": True,
                    "on": {"done_state_sub": [{"target": "c2", "on": "on_act"}]},
                    "states": {
                        "c0": {
                            "initial": True,
                            "on": {
                                "e0": [
                                    {
                                        "target": "c1",
                                        "validators": "val_check",
                                        "cond": "cond_allow",
                                        "before": "before_act",
                                        "on": "on_act",
                                        "after": "after_act",
                                    }
                                ],
                                "e_int": [{"target": "c0", "internal": True, "on": "on_act"}],
                                "e_empty": [{"target": "empty_sub", "on": "on_act"}],
                            },
                        },
                        "c1": {
                            "on": {
                                "e0": [{"target": "c0", "on": "on_act"}],
                                "e_enc": [{"target": "sub", "on": "on_act"}],
                                "e_sub_fin": [{"target": "sub_fin"}],
                            }
                        },
                        "sub_fin": {"final": True},
                    },
                },
                "empty_sub": {
                    "on": {"done_state_empty_sub": [{"target": "c2", "on": "on_act"}]},
                    "states": {"es0": {"on": {"e0": [{"target": "c2", "on": "on_act"}]}}},
                },
                "c2": {
                    "on": {
                        "e0": [{"target": "sub", "on": "on_act"}],
                        "e_es": [{"target": "es0", "on": "on_act"}],
                        "e_enc": [{"target": "outer", "on": "on_act"}],
                    }
                },
            },
        },
        "done": {"final": True},
    }
    if has_err:
        states["err"] = {
            "on": {
                "e_enter": [{"target": "outside", "on": "on_act"}],
                "e_fin": [{"target": "done"}],
            }
        }
    events = (
        "e_hist",
        "e_enter",
        "e0",
        "e_int",
        "e_enc",
        "e_empty",
        "e_es",
        "e_sub_fin",
        "e_leave",
        "e_fin",
    )
    return states, events, "outside"


def _gen_parallel_states(has_err: bool) -> tuple[dict[str, Any], tuple[str, ...], str]:
    par_on: dict[str, Any] = {
        "e_pause": [
            {"target": "idle", "before": "before_act", "on": "on_act", "after": "after_act"}
        ],
        "e_conflict": [{"target": "idle", "on": "on_act"}],
        "done_state_par": [{"target": "done", "on": "on_act"}],
    }
    idle_on: dict[str, Any] = {
        "e_resume": [
            {"target": "par", "before": "before_act", "on": "on_act", "after": "after_act"}
        ],
        "e_fin": [{"target": "done"}],
    }
    if has_err:
        par_on["error_execution"] = [{"target": "err", "on": "on_err"}]
        idle_on["error_execution"] = [{"target": "err", "on": "on_err"}]

    states: dict[str, Any] = {
        "par": {
            "initial": True,
            "parallel": True,
            "on": par_on,
            "states": {
                "r1": {
                    "states": {
                        "a0": {
                            "initial": True,
                            "on": {
                                "e_r1": [
                                    {
                                        "target": "a1",
                                        "validators": "val_check",
                                        "cond": "cond_allow",
                                        "before": "before_act",
                                        "on": "on_act",
                                        "after": "after_act",
                                    }
                                ],
                                "e_both": [{"target": "a1", "on": "on_act"}],
                                "e_conflict": [{"target": "a1", "on": "on_act"}],
                                "e_fin_r1": [{"target": "a_fin"}],
                            },
                        },
                        "a1": {
                            "on": {
                                "e_r1": [{"target": "a0", "on": "on_act"}],
                                "e_both": [{"target": "a0", "on": "on_act"}],
                                "e_enc": [{"target": "par", "on": "on_act"}],
                                "e_fin_r1": [{"target": "a_fin"}],
                            }
                        },
                        "a_fin": {"final": True},
                    }
                },
                "r2": {
                    "states": {
                        "b0": {
                            "initial": True,
                            "on": {
                                "e_both": [{"target": "b1", "on": "on_act"}],
                                "e_r2": [{"target": "b1", "on": "on_act"}],
                                "e_fin_r2": [{"target": "b_fin"}],
                            },
                        },
                        "b1": {
                            "on": {
                                "e_both": [{"target": "b0", "on": "on_act"}],
                                "e_r2": [{"target": "b0", "on": "on_act"}],
                                "e_fin_r2": [{"target": "b_fin"}],
                            }
                        },
                        "b_fin": {"final": True},
                    }
                },
            },
        },
        "idle": {"on": idle_on},
        "done": {"final": True},
    }
    if has_err:
        states["err"] = {
            "on": {
                "e_resume": [{"target": "par", "on": "on_act"}],
                "e_fin": [{"target": "done"}],
            }
        }
    events = (
        "e_r1",
        "e_r2",
        "e_both",
        "e_conflict",
        "e_enc",
        "e_pause",
        "e_resume",
        "e_fin_r1",
        "e_fin_r2",
        "e_fin",
    )
    return states, events, "a0"


def _build_seeded_machine(seed: int) -> tuple[type[StateChart], SeedSpec]:
    cached = _SEED_CLASS_CACHE.get(seed)
    if cached is not None:
        return cached

    rng = random.Random(seed)
    topo_kind = ("flat", "compound", "parallel")[seed % 3]
    flags = {
        "allow_event_without_transition": rng.choice([True, False]),
        "atomic_configuration_update": rng.choice([True, False]),
        "catch_errors_as_events": rng.choice([True, False]),
        "allow_empty_regions": rng.choice([True, False]),
        "complete_on_enclosing_target": rng.choice([True, False]),
    }
    has_err = flags["catch_errors_as_events"] and rng.choice([True, False])
    di_mode = ("zero", "di", "cfg", "kw_prep")[seed % 4]
    use_external_model = rng.choice([True, False])

    if topo_kind == "flat":
        states, events, init_scalar = _gen_flat_states(
            rng, has_err, with_eventless=rng.choice([True, False])
        )
    elif topo_kind == "compound":
        states, events, init_scalar = _gen_compound_states(rng, has_err)
    else:
        states, events, init_scalar = _gen_parallel_states(has_err)

    cls_name = f"SeedChart_{seed}_{topo_kind}_{di_mode}"
    cls = create_machine_class_from_definition(
        cls_name,
        states=states,
        base_class=StateChart,
        **flags,
        **_seed_callbacks(di_mode),
    )
    cls.__name__ = cls_name
    cls.__qualname__ = cls_name
    cls.__module__ = __name__
    setattr(_MODULE, cls_name, cls)

    spec = SeedSpec(
        seed=seed,
        topo_kind=topo_kind,
        flags=flags,
        has_error_handler=has_err,
        di_mode=di_mode,
        use_external_model=use_external_model,
        events=events,
        initial_scalar=init_scalar,
    )
    _SEED_CLASS_CACHE[seed] = (cls, spec)
    return cls, spec


def _gen_action_kwargs(
    rng: random.Random, spec: SeedSpec, non_fin: list[str]
) -> tuple[tuple[str, Any], ...]:
    kw: list[tuple[str, Any]] = []
    if rng.random() < 0.25:
        kw.append(("allow", False))
    elif rng.random() < 0.15:
        kw.append(("alt", True))
    if rng.random() < 0.1:
        kw.append(("reject", True))
    if rng.random() < 0.25:
        kw.append(("val", rng.randint(1, 5)))
    if rng.random() < 0.18:
        kw.append(("fail_phase", rng.choice(("before", "exit", "on", "enter", "after"))))
    if rng.random() < 0.12:
        kw.append(("mid_add", True))
    if rng.random() < 0.15 and spec.topo_kind == "flat":
        kw.append(("set_auto", True))
    if rng.random() < 0.15 and len(non_fin) >= 2:
        kw.append(("raise_ev", rng.choice(non_fin)))
    return tuple(kw)


def _gen_step_action(rng: random.Random, spec: SeedSpec, step_idx: int) -> StepAction:
    roll = rng.random()
    if step_idx == 10 and roll < 0.7:
        tag = "prep_dyn" if rng.random() < 0.5 else "plain_dyn"
        return StepAction(kind=ActionKind.ADD_LISTENER, tag=tag)
    if step_idx == 15:
        return StepAction(kind=ActionKind.PICKLE, tag="mid_pickle")
    if step_idx == 18 and spec.use_external_model:
        return StepAction(kind=ActionKind.SWAP_MODEL, tag="swap")

    # Bias against e_fin until late in the sequence so the run stays active longer.
    non_fin = [e for e in spec.events if e != "e_fin"]
    if roll < 0.12:
        event = "unknown_ghost"
    elif step_idx >= 24 and roll < 0.35:
        event = "e_fin"
    else:
        event = rng.choice(non_fin)

    kind = rng.choice(
        (ActionKind.SEND, ActionKind.ATTR_CALL, ActionKind.SEND_ENUM, ActionKind.SEND_EVENT)
    )
    kw = _gen_action_kwargs(rng, spec, non_fin)
    args: tuple[Any, ...] = (f"p{step_idx}",) if rng.random() < 0.2 else ()
    return StepAction(kind=kind, event=event, args=args, kwargs=kw)


def _generate_program(spec: SeedSpec) -> list[StepAction]:
    rng = random.Random(spec.seed * 7919 + 17)
    n_steps = rng.randint(25, 32)
    return [_gen_step_action(rng, spec, i) for i in range(n_steps)]


class TestSeededStatefulDifferentialEquivalence:
    @pytest.mark.parametrize("seed", SEEDS, ids=[f"seed-{s:02d}" for s in SEEDS])
    def test_seeded_stateful_program_parity(self, seed: int):
        cls, spec = _build_seeded_machine(seed)
        actions = _generate_program(spec)

        def make_sm(async_mode: bool) -> StateChart:
            listeners: list[object] = [AsyncNoopListener()] if async_mode else []
            if spec.use_external_model:
                model = ExternalDomainModel(initial_status=spec.initial_scalar, tag=1)
                return cls(model=model, state_field="status", listeners=listeners)
            return cls(listeners=listeners)

        def swap_model(sm: StateChart) -> ExternalDomainModel:
            cur = sm.current_state_value
            copied = OrderedSet(cur) if isinstance(cur, OrderedSet) else cur
            return ExternalDomainModel(initial_status=copied, tag=2)

        swap_fn = swap_model if spec.use_external_model else None
        ctx = (
            f"seed={seed} topo={spec.topo_kind} di={spec.di_mode} "
            f"ext={spec.use_external_model} flags={spec.flags} err={spec.has_error_handler}"
        )

        fast_snaps = run_sync_sequence(
            lambda: make_sm(False), actions, reference_mode=False, swap_model_factory=swap_fn
        )
        ref_snaps = run_sync_sequence(
            lambda: make_sm(False), actions, reference_mode=True, swap_model_factory=swap_fn
        )
        async_snaps = run_async_sequence(
            lambda: make_sm(True), actions, swap_model_factory=swap_fn
        )

        try:
            assert_snapshots_equal("sync_fast", fast_snaps, "sync_ref", ref_snaps, context=ctx)
            assert_snapshots_equal(
                "sync_fast", fast_snaps, "async_engine", async_snaps, context=ctx
            )
        except AssertionError as exc:
            trace_lines = "\n".join(
                f"  step {i:02d}: {a.kind.value} ev={a.event!r} "
                f"args={a.args!r} kw={dict(a.kwargs)!r}"
                for i, a in enumerate(actions, start=1)
            )
            raise AssertionError(
                f"{exc}\n\nReproducible action sequence ({ctx}):\n{trace_lines}"
            ) from None
