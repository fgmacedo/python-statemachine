"""Compare two pytest-benchmark JSON reports and flag latency regressions."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any


def _load_medians(path: Path) -> dict[str, float]:
    data = json.loads(path.read_text(encoding="utf-8"))
    results: dict[str, float] = {}
    for entry in data.get("benchmarks", []):
        raw_name = entry.get("fullname") or entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError(f"Benchmark entry in {path} is missing 'fullname'/'name'")
        stats: dict[str, Any] = entry["stats"]
        results[raw_name] = float(stats["median"])
    return results


def _format_duration(seconds: float) -> str:
    us = seconds * 1e6
    if us >= 1000.0:
        return f"{us / 1000.0:.2f} ms"
    return f"{us:.2f} us"


def _compute_ratio(b_med: float, h_med: float) -> float:
    if b_med <= 0.0:
        return 1.0 if h_med <= 0.0 else math.inf
    return h_med / b_med


def _format_ratio(ratio: float) -> str:
    return "inf" if math.isinf(ratio) else f"{ratio:.2f}x"


def _format_speedup(b_med: float, h_med: float) -> str:
    if h_med <= 0.0:
        return "1.00x" if b_med <= 0.0 else "inf"
    if b_med <= 0.0:
        return "0.00x"
    return f"{b_med / h_med:.2f}x"


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|")


def compare_reports(
    base_path: Path,
    head_path: Path,
    *,
    max_regression: float = 1.25,
) -> tuple[str, list[str], int]:
    if not math.isfinite(max_regression) or max_regression <= 0.0:
        raise ValueError(f"max_regression must be a finite positive number, got {max_regression}")

    base = _load_medians(base_path)
    head = _load_medians(head_path)

    shared = sorted(
        base.keys() & head.keys(),
        key=lambda k: (-_compute_ratio(base[k], head[k]), k),
    )
    added = sorted(head.keys() - base.keys())
    removed = sorted(base.keys() - head.keys())

    regressions: list[str] = []
    lines = [
        "### Benchmark comparison (`base` vs `HEAD`)",
        "",
        f"Max allowed regression ratio: `{max_regression:.2f}x`",
        "",
        "| Benchmark | Base (median) | HEAD (median) | Ratio (`HEAD/Base`) | Speedup | Status |",
        "| :--- | ---: | ---: | ---: | ---: | :--- |",
    ]

    for name in shared:
        b_med = base[name]
        h_med = head[name]
        ratio = _compute_ratio(b_med, h_med)
        ratio_str = _format_ratio(ratio)
        speedup_str = _format_speedup(b_med, h_med)
        short_name = name.split("::", 1)[-1]
        md_name = _escape_md_cell(short_name)
        b_fmt = _format_duration(b_med)
        h_fmt = _format_duration(h_med)
        if ratio > max_regression:
            status = "REGRESSION"
            regressions.append(f"{short_name}: {b_fmt} -> {h_fmt} ({ratio_str})")
        elif ratio <= 0.90:
            status = "faster"
        else:
            status = "ok"
        lines.append(
            f"| `{md_name}` | `{b_fmt}` | `{h_fmt}` | `{ratio_str}` | `{speedup_str}` | {status} |"
        )

    for name in added:
        h_med = head[name]
        md_name = _escape_md_cell(name.split("::", 1)[-1])
        lines.append(
            f"| `{md_name}` | `n/a` | `{_format_duration(h_med)}` | `n/a` | `n/a` | new |"
        )

    for name in removed:
        b_med = base[name]
        md_name = _escape_md_cell(name.split("::", 1)[-1])
        lines.append(
            f"| `{md_name}` | `{_format_duration(b_med)}` | `n/a` | `n/a` | `n/a` | removed |"
        )

    lines.append("")
    return "\n".join(lines), regressions, len(shared)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, help="Baseline pytest-benchmark JSON file.")
    parser.add_argument("head", type=Path, help="Candidate pytest-benchmark JSON file.")
    parser.add_argument(
        "--max-regression",
        type=float,
        default=1.25,
        help="Maximum allowed HEAD/base median ratio before flagging (default: 1.25).",
    )
    parser.add_argument(
        "--warn-only",
        action="store_true",
        help="Emit GitHub Actions ::warning:: annotations on regressions instead of exiting 1.",
    )
    parser.add_argument(
        "--output-markdown",
        type=Path,
        default=None,
        help="Optional path to write the Markdown comparison table.",
    )
    args = parser.parse_args(argv)

    try:
        markdown, regressions, shared_count = compare_reports(
            args.base,
            args.head,
            max_regression=args.max_regression,
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    sys.stdout.write(markdown)
    if args.output_markdown is not None:
        args.output_markdown.write_text(markdown, encoding="utf-8")

    if shared_count == 0:
        sys.stderr.write("Error: no shared benchmarks found between base and head reports.\n")
        return 1

    if regressions:
        if args.warn_only:
            for item in regressions:
                sys.stdout.write(f"::warning title=Benchmark variance::{item}\n")
            return 0
        sys.stderr.write(
            f"\nDetected {len(regressions)} benchmark regression(s) above "
            f"{args.max_regression:.2f}x:\n"
        )
        for item in regressions:
            sys.stderr.write(f"  - {item}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
