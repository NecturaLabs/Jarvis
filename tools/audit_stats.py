#!/usr/bin/env python3
"""Print numbers from Jarvis's audit log, never what anyone said or what a tool returned.

The log (`~/.local/state/jarvis/audit.jsonl` and its rotated `.1`, `.2` and so on, or the path
given) is the owner's private record. This reads it and prints only counts, rates, dates and
timings, plus the names of Jarvis's own tools (any other name in the log is counted as `(other)`)
and a day only when its timestamp has the shape of one. It prints
no field that holds words (`text`, `reply`, `request`, `args`, `reason`, `error`, `note`), so its
output is safe to paste into an issue or a pull request.

Two views:

- Tool health (the default): per tool, the calls (`tool_call` events), those that failed
  (`tool_failed`), were rejected (`tool_rejected`) or repeated (`tool_repeated`), and the share that
  failed or was rejected, over the newest `--last` calls of all tools (default 500). A rejection for
  bad arguments never reaches the policy and has no `tool_call`, so the rate counts each call and
  each rejection once: failed plus rejected, over calls plus rejected. A tool is under its target
  when its rate is below 3%.
- `--latency`: the median, 90th and 99th percentile and the largest of each timing the voice
  service records per spoken request in its `voice_timing` event (`capture_s`, `stt_s`, `agent_s`,
  `spoken_s`, `first_words_s`, `first_audio_s`, `wake_to_cue_ms`, `audio_s`, `stt_runs`,
  `first_read_tokens`), over the newest `--last`
  requests (default 500). A log written before the voice service recorded those events has none,
  and `--latency` says so.

`--via voice` (or `web`) keeps the events of one front end. `--json` prints one JSON
object. Exit status: 0 read, 2 the log could not be read.

    uv run python tools/audit_stats.py
    uv run python tools/audit_stats.py --last 500 --op sing --op web_read
    uv run python tools/audit_stats.py --latency --via voice --json
"""

import argparse
import json
import math
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis import paths
from jarvis.audit import GENERATIONS
from jarvis.jsonutil import obj
from jarvis.toolgroups import group_name

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

DEFAULT_LAST = 500
TARGET_RATE = 0.03  # a changed tool's failed and rejected share over 500 calls (A-04)
P50, P90, P99 = 0.5, 0.9, 0.99
EXIT_UNREADABLE = 2
OTHER = "(other)"
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
TIMING_EVENT = "voice_timing"
TIMING_FIELDS = (
    "wake_to_cue_ms",
    "capture_s",
    "stt_s",
    "agent_s",
    "first_words_s",
    "first_audio_s",
    "spoken_s",
    "audio_s",
    "stt_runs",
    "first_read_tokens",
)
ATTEMPTS = frozenset({"tool_call", "tool_rejected"})
PROBLEMS = {"tool_failed": "failed", "tool_rejected": "rejected", "tool_repeated": "repeated"}


def generations(path: Path) -> list[Path]:
    """Return the log and its older generations that exist, oldest first."""
    older = [path.with_name(f"{path.name}.{n}") for n in range(GENERATIONS, 0, -1)]
    return [log for log in (*older, path) if log.is_file()]


def read_events(path: Path, via: str = "") -> list[dict[str, Any]]:
    """Return the events of the log at `path` and its older files in order, from `via` only.

    A line that is not a JSON object is skipped.

    Raises:
        FileNotFoundError: no log exists at `path`.
    """
    logs = generations(path)
    if not logs:
        msg = f"no audit log at {path}"
        raise FileNotFoundError(msg)
    events: list[dict[str, Any]] = []
    for log in logs:
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = obj(json.loads(line))
            except ValueError, RecursionError:
                continue
            if row and (not via or row.get("via") == via):
                events.append(row)
    return events


def _name(row: Mapping[str, Any]) -> str:
    op = row.get("op")
    return op if isinstance(op, str) and (op in CLIENT_OPS or group_name(op) is not None) else OTHER


CLIENT_OPS = frozenset(
    {
        "list_files",
        "workspace_list",
        "workspace_read",
        "workspace_write",
        "workspace_delete",
        "workspace_copy",
        "workspace_rename",
        "read_guide",
        "serve_site",
        "redact_pdf",
        "redact_docx",
        "edit_document",
        "create_document",
        "redact_xlsx",
        "preview_open",
        "preview_inspect",
        "preview_interact",
        "preview_close",
        "run_command",
        "todo_write",
    }
)
CATEGORIES = frozenset(
    {
        "ok",
        "failed",
        "denied",
        "repeated",
        "invalid",
        "stale",
        "ambiguous",
        "cancelled",
        "uncertain",
        "blocked",
    }
)


def outcomes(
    events: Sequence[Mapping[str, Any]], last: int, ops: Sequence[str] = ()
) -> dict[str, Counter[str]]:
    """Count each terminal attempt once. Historical events have no attempt ID."""
    seen: set[str] = set()
    totals: dict[str, Counter[str]] = {}
    for row in reversed(events):
        if row.get("event") != "tool_outcome" or row.get("version") != 1:
            continue
        key = row.get("attempt")
        status = row.get("outcome")
        name = _name(row)
        if not isinstance(key, str) or not key or key in seen or (ops and name not in ops):
            continue
        if isinstance(status, str) and status in CATEGORIES:
            seen.add(key)
            totals.setdefault(name, Counter())[status] += 1
            if len(seen) >= last:
                break
    return totals


def _day(row: Mapping[str, Any]) -> str:
    ts = row.get("ts")
    return ts[:10] if isinstance(ts, str) and DAY.match(ts) else ""


@dataclass(frozen=True, slots=True)
class ToolStats:
    """One tool over the window: its calls and how many went wrong."""

    op: str
    calls: int
    failed: int
    rejected: int
    repeated: int

    @property
    def rate(self) -> float:
        """The share of attempts that failed or were rejected (0 when there were none)."""
        attempts = self.calls + self.rejected
        return (self.failed + self.rejected) / attempts if attempts else 0.0


@dataclass(frozen=True, slots=True)
class Health:
    """The tools over the newest calls: the window's dates and each tool's numbers."""

    calls: int
    first_day: str
    last_day: str
    tools: tuple[ToolStats, ...]


def tool_health(events: Sequence[Mapping[str, Any]], last: int, ops: Sequence[str] = ()) -> Health:
    """Return each tool's numbers over the newest `last` calls of any tool (or of `ops`)."""
    attempts = [
        i
        for i, e in enumerate(events)
        if e.get("event") in ATTEMPTS and (not ops or _name(e) in ops)
    ]
    window: Sequence[Mapping[str, Any]] = (
        events[attempts[-min(last, len(attempts))] :] if attempts else []
    )
    counts: dict[str, Counter[str]] = {}
    for row in window:
        kind = row.get("event")
        if not isinstance(kind, str) or (ops and _name(row) not in ops):
            continue
        if kind == "tool_call":
            counts.setdefault(_name(row), Counter())["calls"] += 1
        elif kind in PROBLEMS:
            counts.setdefault(_name(row), Counter())[PROBLEMS[kind]] += 1
    tools = tuple(
        sorted(
            (
                ToolStats(op, c["calls"], c["failed"], c["rejected"], c["repeated"])
                for op, c in counts.items()
            ),
            key=lambda t: (-t.rate, -t.calls, t.op),
        )
    )
    days = [_day(row) for row in window if _day(row)]
    return Health(sum(t.calls for t in tools), min(days, default=""), max(days, default=""), tools)


@dataclass(frozen=True, slots=True)
class Spread:
    """The spread of one timing over the spoken requests that recorded it."""

    n: int
    median: float
    p90: float
    p99: float
    max: float


@dataclass(frozen=True, slots=True)
class Latency:
    """The voice's timings over the newest requests: how many, their dates, each field's spread."""

    requests: int
    first_day: str
    last_day: str
    fields: dict[str, Spread]


def nearest_rank(values: Sequence[float], fraction: float) -> float:
    """Return the value at `fraction` of the sorted values by the nearest-rank rule."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def latency(events: Sequence[Mapping[str, Any]], last: int) -> Latency:
    """Return the spread of each `voice_timing` field over the newest `last` such events."""
    rows = [e for e in events if e.get("event") == TIMING_EVENT][-last:]
    spreads: dict[str, Spread] = {}
    for name in TIMING_FIELDS:
        values = [v for row in rows if (v := _number(row.get(name))) is not None]
        if values:
            spreads[name] = Spread(
                len(values),
                nearest_rank(values, P50),
                nearest_rank(values, P90),
                nearest_rank(values, P99),
                max(values),
            )
    days = [_day(row) for row in rows if _day(row)]
    return Latency(len(rows), min(days, default=""), max(days, default=""), spreads)


def _dates(first: str, last: str) -> str:
    return "no dates" if not first else first if first == last else f"{first} to {last}"


def health_text(health: Health, last: int) -> str:
    """Return the tool numbers as a Markdown table with the window above it."""
    if not health.tools:
        return "No tool calls in the log."
    lines = [
        (
            f"Historical call health. Over the newest {last} calls at most: {health.calls} calls,"
            f" {_dates(health.first_day, health.last_day)}."
        ),
        f"Target: under {TARGET_RATE:.0%} failed or rejected per tool.",
        "",
        "| Tool | Calls | Failed | Rejected | Repeated | Failed or rejected |",
        "|---|---|---|---|---|---|",
        *(
            f"| {t.op} | {t.calls} | {t.failed} | {t.rejected} | {t.repeated} | {t.rate:.1%}"
            f"{' (over)' if t.rate >= TARGET_RATE else ''} |"
            for t in health.tools
        ),
    ]
    return "\n".join(lines)


def latency_text(found: Latency) -> str:
    """Return the timings as a Markdown table, or say there are none."""
    if not found.fields:
        return (
            f"No `{TIMING_EVENT}` events in the log: a log written before the voice service"
            " recorded them has none."
        )
    lines = [
        f"{found.requests} spoken requests, {_dates(found.first_day, found.last_day)}.",
        "",
        "| Timing | Requests | Median | p90 | p99 | Max |",
        "|---|---|---|---|---|---|",
        *(
            f"| {name} | {s.n} | {s.median:.2f} | {s.p90:.2f} | {s.p99:.2f} | {s.max:.2f} |"
            for name, s in found.fields.items()
        ),
    ]
    return "\n".join(lines)


def positive(text: str) -> int:
    """Return `text` as a whole number of at least 1, for an argument.

    Raises:
        argparse.ArgumentTypeError: the number is below 1.
    """
    number = int(text)
    if number < 1:
        msg = "must be at least 1"
        raise argparse.ArgumentTypeError(msg)
    return number


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(
        prog="audit_stats.py", description="Print numbers from Jarvis's audit log, never its words."
    )
    parser.add_argument(
        "log",
        nargs="?",
        type=Path,
        help="the audit log (default: Jarvis's own, with its older files)",
    )
    parser.add_argument(
        "--last", type=positive, default=DEFAULT_LAST, help="the newest N calls or requests"
    )
    parser.add_argument("--via", default="", help="only this front end's events (voice, chat, ...)")
    parser.add_argument(
        "--op", action="append", default=[], help="only this tool (repeatable), for the tool view"
    )
    parser.add_argument(
        "--latency", action="store_true", help="the voice's timings per spoken request, not tools"
    )
    parser.add_argument("--outcomes", action="store_true", help="version 1 terminal attempt counts")
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Print the numbers asked for and return the exit status: 0, or 2 for an unreadable log."""
    args = build_parser().parse_args(argv)
    try:
        events = read_events(args.log or paths.audit_file(), args.via)
    except OSError as exc:
        print(f"audit_stats: {exc.strerror or exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    totals = outcomes(events, args.last, args.op)
    if args.outcomes or (totals and not args.latency and not args.json):
        print(
            json.dumps(totals)
            if args.json
            else "Terminal attempts v1\n"
            + "\n".join(f"{op} {dict(counts)}" for op, counts in totals.items())
        )
    elif args.latency:
        found = latency(events, args.last)
        print(json.dumps(asdict(found)) if args.json else latency_text(found))
    else:
        health = tool_health(events, args.last, args.op)
        print(json.dumps(asdict(health)) if args.json else health_text(health, args.last))
    return 0


if __name__ == "__main__":
    sys.exit(main())
