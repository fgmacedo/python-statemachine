"""Deterministic pairwise and targeted t-way covering-array generator.

Pure stdlib implementation used to explore combinations of orthogonal statechart axes
without exponential test explosion.
"""

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from itertools import combinations
from itertools import product

Row = dict[str, str]
InteractionTuple = tuple[tuple[str, str], ...]
ConstraintFn = Callable[[Row], bool]


def _build_target_tuples(
    factors: Mapping[str, Sequence[str]],
    strength: int,
    extra_interactions: Sequence[tuple[str, ...]],
    is_valid: ConstraintFn | None,
) -> list[InteractionTuple]:
    names = list(factors.keys())
    groups: list[tuple[str, ...]] = list(combinations(names, strength))
    seen_groups = set(groups)
    for group in extra_interactions:
        canonical = tuple(sorted(group, key=names.index))
        if canonical not in seen_groups:
            seen_groups.add(canonical)
            groups.append(canonical)

    targets: list[InteractionTuple] = []
    for group in groups:
        domains = [factors[name] for name in group]
        for values in product(*domains):
            pair = tuple(zip(group, values, strict=True))
            if is_valid is None or is_valid(dict(pair)):
                targets.append(pair)
    return targets


def _row_covers(row: Row, target: InteractionTuple) -> bool:
    return all(row.get(k) == v for k, v in target)


def _score_candidate(
    partial: Row,
    factor: str,
    value: str,
    uncovered_by_factor: dict[tuple[str, str], list[InteractionTuple]],
    uncovered: set[InteractionTuple],
) -> int:
    trial = {**partial, factor: value}
    score = 0
    for target in uncovered_by_factor.get((factor, value), ()):
        if target in uncovered and all(k in trial and trial[k] == v for k, v in target):
            score += 1
    return score


def _complete_row(
    seed: InteractionTuple,
    factor_names: list[str],
    factors: Mapping[str, Sequence[str]],
    uncovered_by_factor: dict[tuple[str, str], list[InteractionTuple]],
    uncovered: set[InteractionTuple],
    is_valid: ConstraintFn | None,
) -> Row:
    row: Row = dict(seed)
    for factor in factor_names:
        if factor in row:
            continue
        best_val: str | None = None
        best_score = -1
        for value in factors[factor]:
            candidate = {**row, factor: value}
            if is_valid is not None and not is_valid(candidate):
                continue
            score = _score_candidate(row, factor, value, uncovered_by_factor, uncovered)
            if score > best_score:
                best_score = score
                best_val = value
        if best_val is None:
            raise ValueError(f"No valid assignment for factor {factor!r} given {row!r}")
        row[factor] = best_val
    return row


def generate_covering_array(
    factors: Mapping[str, Sequence[str]],
    *,
    strength: int = 2,
    extra_interactions: Sequence[tuple[str, ...]] = (),
    is_valid: ConstraintFn | None = None,
) -> tuple[Row, ...]:
    """Generate a compact deterministic covering array covering all ``strength``-way tuples
    and any additional higher-order ``extra_interactions``."""
    factor_names = list(factors.keys())
    target_list = _build_target_tuples(factors, strength, extra_interactions, is_valid)
    uncovered = set(target_list)

    uncovered_by_factor: dict[tuple[str, str], list[InteractionTuple]] = {}
    for target in target_list:
        for kv in target:
            uncovered_by_factor.setdefault(kv, []).append(target)

    rows: list[Row] = []
    for seed in target_list:
        if seed not in uncovered:
            continue
        row = _complete_row(seed, factor_names, factors, uncovered_by_factor, uncovered, is_valid)
        rows.append(row)
        covered_now = [t for t in uncovered if _row_covers(row, t)]
        uncovered.difference_update(covered_now)

    return tuple(rows)


def verify_coverage(
    rows: Sequence[Row],
    factors: Mapping[str, Sequence[str]],
    *,
    strength: int = 2,
    extra_interactions: Sequence[tuple[str, ...]] = (),
    is_valid: ConstraintFn | None = None,
) -> list[InteractionTuple]:
    """Return any required interaction tuples missing from ``rows``."""
    targets = _build_target_tuples(factors, strength, extra_interactions, is_valid)
    return [t for t in targets if not any(_row_covers(row, t) for row in rows)]
