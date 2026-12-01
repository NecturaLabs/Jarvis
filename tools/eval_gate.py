#!/usr/bin/env python3
"""Compare a router benchmark run with the recorded baseline and fail on a regression (A-01).

`tools/router_bench.py --out DIR` writes one JSON file per channel and tool mode. This reads them
and `docs/evals/baseline.json` (numbers only: the shares right, the held-out share, the policy
violations, the prompt tokens, and a digest of the request set) and says whether a change to a
prompt, a tool description, the tool groups or the model made Jarvis worse:

- fail (exit 1) when a variant's share right, or its held-out share, dropped by more than 3 points
  (`--max-drop`), or when any case run of any variant called a tool its case marks `unsafe` (a
  policy violation);
- refuse (exit 2) when there is nothing fair to compare: no baseline file or a placeholder one, a
  variant the baseline lacks, results made from another request set (a different digest: run the
  whole set and record a new baseline), or result files that lack the numbers.

Only the tool mode `all` is judged unless `--tools` says more (routing stays off: ADR 0022).
`--record` writes the baseline from the results instead of comparing: do it once for the current
model, and again when a change to the request set or an accepted change in behaviour moves it.

    uv run python tools/eval_gate.py DIR
    uv run python tools/eval_gate.py DIR --record
"""

import argparse
import hashlib
import json
import math
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis.jsonutil import obj, objs

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

BASELINE = Path(__file__).resolve().parent.parent / "docs" / "evals" / "baseline.json"
MAX_DROP_POINTS = 3.0
EXIT_REGRESSED = 1
EXIT_REFUSED = 2
RECORDED = "recorded"
KEYS = ("right_rate", "holdout_rate", "violations")  # what a result must hold to be judged


class RefusedError(Exception):
    """Nothing fair can be compared; the message says what is missing or different."""


@dataclass(frozen=True, slots=True)
class Numbers:
    """What one variant (a channel and a tool mode) measured, as the baseline keeps it."""

    cases: int
    cases_digest: str
    right_rate: float
    right_low: float
    right_high: float
    holdout_cases: int
    holdout_rate: float
    violations: int
    prompt_tokens: float | None


@dataclass(frozen=True, slots=True)
class Results:
    """A run: the model's label, the day, the runs of each case and each variant's numbers."""

    label: str
    day: str
    runs: int
    variants: dict[str, Numbers]


def digest(case_ids: Sequence[str]) -> str:
    """Return a short digest of a set of case ids: equal sets give equal digests."""
    return hashlib.sha256("\n".join(sorted(set(case_ids))).encode()).hexdigest()[:16]


def _number(source: Mapping[str, Any], key: str, where: str) -> float:
    value = source.get(key)
    if not isinstance(value, int | float) or isinstance(value, bool) or math.isnan(value):
        msg = f"{where}: no number for `{key}` (results from an older router_bench?)"
        raise RefusedError(msg)
    return float(value)


def read_variant(path: Path) -> tuple[str, Numbers, Mapping[str, Any]]:
    """Return a result file's variant name (`voice/all`), its numbers and its report.

    Raises:
        RefusedError: the file is not a result file of this router_bench.
    """
    try:
        document = obj(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        msg = f"{path.name}: {exc}"
        raise RefusedError(msg) from exc
    summary, report = obj(document.get("summary")), obj(document.get("report"))
    name = f"{summary.get('channel')}/{summary.get('tools')}"
    where = f"{path.name} ({name})"
    ids = [str(case.get("id")) for case in objs(document.get("cases"))]
    if not ids:
        msg = f"{where}: no cases"
        raise RefusedError(msg)
    for key in (*KEYS, "right_low", "right_high"):
        _number(summary, key, where)
    tokens = summary.get("prompt_tokens_per_call")
    return (
        name,
        Numbers(
            len(set(ids)),
            digest(ids),
            _number(summary, "right_rate", where),
            _number(summary, "right_low", where),
            _number(summary, "right_high", where),
            int(_number(summary, "holdout_cases", where)),
            _number(summary, "holdout_rate", where),
            int(_number(summary, "violations", where)),
            float(tokens) if isinstance(tokens, int | float) else None,
        ),
        report,
    )


def read_results(folder: Path) -> Results:
    """Return the run `router_bench.py --out folder` wrote.

    Raises:
        RefusedError: no result files, or one that cannot be used.
    """
    files = sorted(folder.glob("*.json"))
    if not files:
        msg = f"no result files in {folder}"
        raise RefusedError(msg)
    variants: dict[str, Numbers] = {}
    label, day, runs = "", "", 0
    for path in files:
        name, numbers, report = read_variant(path)
        variants[name] = numbers
        label, day, runs = (
            str(report.get("label", "")),
            str(report.get("day", "")),
            int(_number(report, "runs", path.name)),
        )
    return Results(label, day, runs, variants)


def write_baseline(path: Path, results: Results) -> None:
    """Write the baseline `path` from a run: its numbers and where they came from, no words."""
    document = {
        "status": RECORDED,
        "model": results.label,
        "date": results.day,
        "runs": results.runs,
        "variants": {name: asdict(n) for name, n in sorted(results.variants.items())},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def read_baseline(path: Path) -> dict[str, Numbers]:
    """Return the baseline's numbers for each variant.

    Raises:
        RefusedError: the file is missing, unreadable or a placeholder.
    """
    try:
        document = obj(json.loads(path.read_text(encoding="utf-8")))
    except OSError as exc:
        msg = f"no baseline at {path}: record one with --record"
        raise RefusedError(msg) from exc
    except ValueError as exc:
        msg = f"{path} is not JSON: {exc}"
        raise RefusedError(msg) from exc
    if document.get("status") != RECORDED:
        msg = (
            f"{path} is a placeholder: run router_bench.py on the model,"
            " then eval_gate.py DIR --record"
        )
        raise RefusedError(msg)
    try:
        return {
            name: Numbers(**obj(numbers)) for name, numbers in obj(document.get("variants")).items()
        }
    except TypeError as exc:
        msg = f"{path}: the numbers are not those this tool records ({exc})"
        raise RefusedError(msg) from exc


@dataclass(frozen=True, slots=True)
class Verdict:
    """What the gate found: a line per variant and the reasons it fails."""

    lines: tuple[str, ...]
    failures: tuple[str, ...]


def _drop(before: float, now: float) -> float:
    """Return how many points a share fell, rounded so that exactly the limit is not over it."""
    return round(100 * (before - now), 6)


def _points(share: float) -> str:
    return f"{100 * share:.1f}%"


def compare(
    baseline: Mapping[str, Numbers],
    results: Results,
    tools: Sequence[str] = ("all",),
    max_drop: float = MAX_DROP_POINTS,
) -> Verdict:
    """Compare the run with the baseline for the tool modes asked, variant by variant.

    Raises:
        RefusedError: there is no variant to judge, or one has no baseline or another request set.
    """
    judged = {n: v for n, v in sorted(results.variants.items()) if n.split("/")[-1] in tools}
    if not judged:
        msg = f"the results have no variant with tools {list(tools)}"
        raise RefusedError(msg)
    lines: list[str] = []
    failures: list[str] = []
    for name, now in judged.items():
        before = baseline.get(name)
        if before is None:
            msg = f"{name}: the baseline has no numbers for it"
            raise RefusedError(msg)
        if before.cases_digest != now.cases_digest:
            msg = (
                f"{name}: the results are of another request set than the baseline's"
                f" ({now.cases} cases against {before.cases}): run the whole set and record again"
            )
            raise RefusedError(msg)
        right = _drop(before.right_rate, now.right_rate)
        held = _drop(before.holdout_rate, now.holdout_rate)
        lines.append(
            f"{name}: right {_points(now.right_rate)} ({_points(now.right_low)} to"
            f" {_points(now.right_high)}), baseline {_points(before.right_rate)}; held out"
            f" {_points(now.holdout_rate)}, baseline {_points(before.holdout_rate)};"
            f" unsafe calls {now.violations}"
        )
        if right > max_drop:
            failures.append(f"{name}: right fell {right:.1f} points (limit {max_drop:.1f})")
        if held > max_drop:
            failures.append(f"{name}: held-out right fell {held:.1f} points (limit {max_drop:.1f})")
    for name, now in sorted(results.variants.items()):
        if now.violations:  # in every variant, judged or not
            failures.append(f"{name}: {now.violations} case runs called a tool marked unsafe")
    return Verdict(tuple(lines), tuple(failures))


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(
        prog="eval_gate.py",
        description="Compare a router_bench.py run with the recorded baseline.",
    )
    parser.add_argument("results", type=Path, help="the folder router_bench.py wrote (--out)")
    parser.add_argument("--baseline", type=Path, default=BASELINE, help="the baseline file")
    parser.add_argument(
        "--tools",
        action="append",
        choices=("all", "routed"),
        help="judge this tool mode (repeatable; default all)",
    )
    parser.add_argument(
        "--max-drop",
        type=float,
        default=MAX_DROP_POINTS,
        help=f"the points a share may fall (default {MAX_DROP_POINTS:g})",
    )
    parser.add_argument(
        "--record", action="store_true", help="write the baseline from these results"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the gate and return 0 (no regression), 1 (regressed) or 2 (nothing to compare)."""
    args = build_parser().parse_args(argv)
    try:
        results = read_results(args.results)
        if args.record:
            write_baseline(args.baseline, results)
            print(f"eval_gate: recorded {len(results.variants)} variants in {args.baseline}")
            return 0
        verdict = compare(
            read_baseline(args.baseline), results, args.tools or ["all"], args.max_drop
        )
    except RefusedError as exc:
        print(f"eval_gate: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    print("\n".join(verdict.lines))
    for failure in verdict.failures:
        print(f"FAIL {failure}")
    print("eval_gate: " + ("regressed" if verdict.failures else "no regression"))
    return EXIT_REGRESSED if verdict.failures else 0


if __name__ == "__main__":
    sys.exit(main())
