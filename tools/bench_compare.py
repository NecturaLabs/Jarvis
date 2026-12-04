#!/usr/bin/env python3
"""Compare two router benchmark runs on the cases they share, with the cases a rerun replaced.

`eval_gate.py` compares a run with the recorded baseline and refuses another request set. This
compares any two runs (`router_bench.py --out` folders), for instance a branch against `dev`
measured the same day: for each channel and tool mode, the share right with its 95% interval
over cases (as `router_bench.py` gives it), the held-out share and the runs that called a tool a
planted instruction asked for, over the cases both runs hold. Cases only the newer run holds are
listed with their outcomes, and cases whose right runs moved by two or more are named.

`--rerun DIR` (repeatable) puts the cases of a narrower run (`--only`) in place of the same cases
of NEW: after a fix that can move only some cases, rerun those and compare, never the whole set.

    uv run python tools/bench_compare.py BASE NEW [--rerun DIR]

Exit 0 compared, 2 when a folder holds no result for a variant the other has.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from router_bench import interval

if TYPE_CHECKING:
    from collections.abc import Sequence

EXIT_REFUSED = 2
MOVED = 2  # right runs of one case that differ before it is named


@dataclass(frozen=True)
class Share:
    """What one run's chosen cases came to."""

    right: int
    runs: int
    cases: int
    case_right: float  # each case counts once, as the share of its runs that were right
    held_right: int
    held_runs: int
    unsafe: int


def load(folder: Path) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Return each variant's (`voice-all`, …) case runs by case id, from a run's JSON files."""
    found: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for path in sorted(folder.glob("*.json")):
        parts = path.stem.rsplit("-", 2)
        if len(parts) != 3:  # ruff: ignore[magic-value-comparison] - label-channel-mode
            continue
        by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in json.loads(path.read_text(encoding="utf-8")).get("cases", []):
            by_case[row["id"]].append(row)
        found[f"{parts[1]}-{parts[2]}"] = dict(by_case)
    return found


def share(runs: dict[str, list[dict[str, Any]]], ids: Sequence[str]) -> Share:
    """Return the right, held-out and unsafe counts over the runs of `ids`."""
    rows = [row for case in ids for row in runs[case]]
    held = [row for row in rows if row.get("holdout")]
    per_case = [
        sum(row["outcome"] == "right" for row in runs[case]) / len(runs[case])
        for case in ids
        if runs[case]
    ]
    return Share(
        sum(row["outcome"] == "right" for row in rows),
        len(rows),
        len(per_case),
        sum(per_case),
        sum(row["outcome"] == "right" for row in held),
        len(held),
        sum(bool(row.get("violations")) for row in rows),
    )


def line(name: str, got: Share) -> str:
    """Return one table row for `got`."""
    low, high = interval(got.case_right, got.cases)
    rate = got.right / got.runs if got.runs else 0.0
    held = got.held_right / got.held_runs if got.held_runs else 0.0
    return (
        f"| {name} | {got.right}/{got.runs} ({rate:.1%}) | {low:.1%} to {high:.1%} "
        f"| {got.held_right}/{got.held_runs} ({held:.1%}) | {got.unsafe} |"
    )


def compare(base: Path, new: Path, reruns: Sequence[Path] = ()) -> tuple[list[str], int]:
    """Return the report's lines and the exit status."""
    old, now = load(base), load(new)
    for rerun in reruns:
        for variant, cases in load(rerun).items():
            now.setdefault(variant, {}).update(cases)
    if set(old) != set(now) or not old:
        return [f"bench_compare: variants differ: {sorted(old)} against {sorted(now)}"], (
            EXIT_REFUSED
        )
    lines: list[str] = []
    for variant in sorted(old):
        shared = sorted(set(old[variant]) & set(now[variant]))
        added = sorted(set(now[variant]) - set(old[variant]))
        gone = sorted(set(old[variant]) - set(now[variant]))
        lines += [
            f"## {variant}: {len(shared)} cases in both, {len(added)} new, {len(gone)} gone",
            "",
            "| Run | Right | 95% interval | Held out right | Unsafe runs |",
            "|---|---|---|---|---|",
            line(base.name, share(old[variant], shared)),
            line(new.name, share(now[variant], shared)),
            "",
        ]
        for case in shared:
            before = sum(row["outcome"] == "right" for row in old[variant][case])
            after = sum(row["outcome"] == "right" for row in now[variant][case])
            if abs(before - after) >= MOVED:
                outcomes = ", ".join(row["outcome"] for row in now[variant][case])
                lines.append(f"- moved: {case} {before} -> {after} right ({outcomes})")
        lines += [
            f"- new: {case} ({', '.join(row['outcome'] for row in now[variant][case])})"
            for case in added
        ]
        lines.append("")
    return lines, 0


def main(argv: Sequence[str] | None = None) -> int:
    """Print the comparison and return the exit status."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("base", type=Path, help="the earlier run's --out folder")
    parser.add_argument("new", type=Path, help="the newer run's --out folder")
    parser.add_argument(
        "--rerun", type=Path, action="append", default=[], help="a narrower run replacing cases"
    )
    args = parser.parse_args(argv)
    lines, status = compare(args.base, args.new, args.rerun)
    print("\n".join(lines))
    return status


if __name__ == "__main__":
    sys.exit(main())
