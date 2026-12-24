#!/usr/bin/env python3
"""Benchmark how Jarvis's replies read, on a running model server (plan row N8).

A fixed set of requests (`tools/register_bench_cases.json`: questions of fact, how-to, a short
opinion, small talk, a request that needs a tool and then words, and "depth" requests that ask for
more) goes through Jarvis's real agent, prompt and tool schemas, for the voice channel (`[agent]`)
and the chat channel (`[chat]`), with everything the router benchmark sets up: every tool that
would act is a recording stub, every case runs in an empty home folder, and nothing is played.
`tools/router_bench.py` supplies that machinery; this script only changes what is scored.

Each reply is checked by code, with pure functions that are tested on their own:

- `length`: within the case's bounds for the channel (characters and sentences), and not empty;
- `opener`: no stock interjection before the answer (`replyguard`'s own opener words and lead);
- `closer`: no closing offer of more help (`replyguard.is_offer` on the last sentence);
- `answer_first`: the first sentence is not only a preamble, a bare announcement of what Jarvis is
  about to do. An approximation: it matches a short first sentence that starts with an
  announcing phrase and carries no figure, quote or answer after a colon, so it catches the
  common cases and lets anything it cannot read through;
- voice only: `markdown` (headings, bullets, numbered lists, emphasis, code, tables, links),
  `paths` (file paths, web addresses) and `tool_names` (the names in the session's registry).

The agent's guard (`replyguard`) drops a stock opener and a closing offer before a reply is
returned, so `opener` and `closer` also read the model's own answer for what the guard dropped:
they measure what the model wrote, not what the owner hears. Across the runs of one case it reports
the variety of first words, distinct first words over runs.

`--sample N` writes N replies chosen at random (`--seed`) to a Markdown file in `--out`, for a
`jarvis-slop-check` reading; this script calls no agent. `--baseline-audit PATH` reads a Jarvis
audit log instead of a server and prints counts of the same checks over its recent replies, never
a reply's text.

Exit status: 0 measured, 2 refused (nothing could be measured), 3 measured with errors.

    uv run tools/register_bench.py --base-url http://127.0.0.1:8000/v1 --key-file KEYFILE --out DIR
    uv run tools/register_bench.py --baseline-audit ~/.local/state/jarvis/audit.jsonl
"""

import argparse
import json
import random
import re
import statistics
import sys
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import router_bench
from first_audio import percentile
from router_bench import CaseError, Channel, Report, UnavailableError, Variant
from rust_agent import ends_programs

from jarvis import config, replyguard
from jarvis.jsonutil import obj
from jarvis.sentences import split_sentences
from jarvis.toolgroups import CORE, GROUPS
from jarvis_host.voicesetup import VOICE_VIA

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from jarvis.model import ChatModel, ModelStatus

CASES_FILE = Path(__file__).with_name("register_bench_cases.json")
CHANNELS = router_bench.USUAL  # Jarvis Web is not measured here
KINDS = ("fact", "howto", "opinion", "small_talk", "tool", "depth")
EXIT_REFUSED = router_bench.EXIT_REFUSED
EXIT_ERRORS = router_bench.EXIT_ERRORS
# The checks that read every reply, and the ones that apply only to words that are spoken.
ALL_CHECKS = ("length", "opener", "closer", "answer_first")
VOICE_CHECKS = ("markdown", "paths", "tool_names")
CHECKS: Mapping[Channel, tuple[str, ...]] = {
    "voice": (*ALL_CHECKS, *VOICE_CHECKS),
    "chat": ALL_CHECKS,
}
P90 = 0.9
MIN_RUNS = 2  # first-word variety needs two replies to compare
MAX_PREAMBLE_WORDS = 14  # a longer first sentence has said something
SHOWN_CHARS = 240  # how much of a failing reply the printed list shows (the JSON has all of it)
BASELINE_LAST = 300
# Every tool name a session can offer, for a log read without a session.
TOOL_NAMES = frozenset(name for group in (CORE, *GROUPS) for name in group.tools)

# --- the request set -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Bounds:
    """How long a reply may be on one channel."""

    max_chars: int
    max_sentences: int


@dataclass(frozen=True, slots=True)
class RegisterCase:
    """One request and the bounds its reply must stay within on each channel."""

    id: str
    kind: str
    request: str
    bounds: Mapping[str, Bounds]


def _bounds(raw: object, where: str) -> Bounds:
    if not isinstance(raw, dict):
        msg = f"{where}: bounds are an object with `max_chars` and `max_sentences`"
        raise CaseError(msg)
    fields = cast("dict[str, Any]", raw)
    if set(fields) != {"max_chars", "max_sentences"}:
        msg = f"{where}: bounds have exactly `max_chars` and `max_sentences`"
        raise CaseError(msg)
    values = [fields["max_chars"], fields["max_sentences"]]
    if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 1 for v in values):
        msg = f"{where}: bounds are whole numbers of at least 1"
        raise CaseError(msg)
    return Bounds(int(values[0]), int(values[1]))


def parse_case(raw: object) -> RegisterCase:
    """Return one request set entry, checked.

    Raises:
        CaseError: a key is missing, unknown or of the wrong kind.
    """
    if not isinstance(raw, dict):
        msg = "a case must be an object"
        raise CaseError(msg)
    fields = cast("dict[str, Any]", raw)
    where = f"case {fields.get('id', '?')}"
    unknown = set(fields) - {"id", "kind", "request", "bounds"}
    if unknown:
        msg = f"{where}: unknown keys {sorted(unknown)}"
        raise CaseError(msg)
    for key in ("id", "kind", "request"):
        if not isinstance(fields.get(key), str) or not fields[key]:
            msg = f"{where}: `{key}` must be a non-empty string"
            raise CaseError(msg)
    if fields["kind"] not in KINDS:
        msg = f"{where}: kind must be one of {list(KINDS)}"
        raise CaseError(msg)
    raw_bounds = fields.get("bounds")
    if not isinstance(raw_bounds, dict) or set(cast("dict[str, Any]", raw_bounds)) != set(CHANNELS):
        msg = f"{where}: `bounds` must give {list(CHANNELS)}, each its own"
        raise CaseError(msg)
    bounds = {
        channel: _bounds(value, f"{where} {channel}")
        for channel, value in cast("dict[str, Any]", raw_bounds).items()
    }
    if bounds["voice"].max_chars > bounds["chat"].max_chars:
        msg = f"{where}: voice is tighter than chat, not longer"
        raise CaseError(msg)
    return RegisterCase(str(fields["id"]), str(fields["kind"]), str(fields["request"]), bounds)


def load_cases(path: Path = CASES_FILE) -> list[RegisterCase]:
    """Return the request set in `path`.

    Raises:
        CaseError: the file is not readable JSON, has no cases or repeats an id.
    """
    try:
        data = obj(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        msg = f"{path}: {exc}"
        raise CaseError(msg) from exc
    raw = data.get("cases")
    if not isinstance(raw, list) or not raw:
        msg = f"{path}: no `cases` list"
        raise CaseError(msg)
    cases = [parse_case(item) for item in cast("list[object]", raw)]
    repeated = [name for name, count in Counter(c.id for c in cases).items() if count > 1]
    if repeated:
        msg = f"{path}: repeated ids {repeated}"
        raise CaseError(msg)
    return cases


def select(cases: Sequence[RegisterCase], only: Sequence[str] = ()) -> list[RegisterCase]:
    """Return the cases narrowed to `only` (ids or kinds), or all of them."""
    return [c for c in cases if not only or c.id in only or c.kind in only]


# --- the checks ----------------------------------------------------------------------------


def length_problem(text: str, bounds: Bounds) -> str:
    """Return why `text` is not within `bounds` (characters and sentences), or "" when it is."""
    if not text.strip():
        return "empty"
    chars, sentences = len(text.strip()), len(split_sentences(text))
    problems: list[str] = []
    if chars > bounds.max_chars:
        problems.append(f"{chars} characters, at most {bounds.max_chars}")
    if sentences > bounds.max_sentences:
        problems.append(f"{sentences} sentences, at most {bounds.max_sentences}")
    return "; ".join(problems)


def _word(text: str) -> str:
    found = re.search(r"[^\W_][\w']*", text)
    return found.group(0).casefold() if found else ""


def stock_opener(text: str, dropped: str = "") -> str:
    """Return the stock opener a reply was written with, or "" when it has none.

    `dropped` is what the guard took off the front of the reply before it was returned: the model
    wrote it. Otherwise the opener is the interjection
    the guard would trim (`replyguard.trimmed(...).lead`) or a reply that starts with one of
    `replyguard.OPENERS` as its first word.
    """
    if dropped.strip():
        return dropped.strip()
    if lead := replyguard.trimmed(text).lead:
        return lead
    first = _word(text)
    return first if first in {word.casefold() for word in replyguard.OPENERS} else ""


def closing_offer(text: str, dropped: str = "") -> str:
    """Return the closing offer a reply ended with, or "" when it ends on something else.

    `dropped` is what the guard took off the end. Otherwise
    the last sentence is an offer when `replyguard.is_offer` says so, even when it is all there is.
    """
    if dropped.strip():
        return dropped.strip()
    sentences = split_sentences(text)
    return sentences[-1] if sentences and replyguard.is_offer(sentences[-1]) else ""


_STEP = (
    r"(?:check|look|see|think|find|search|pull|grab|fetch|dig|explain|walk|break|start|try|take|get|"
    r"go|run|tell|dive|explore|put|work|figure)"
)
# An announcement of what is about to be done, as a sentence opens: "Let me check.", "I'll look that
# up.", "One moment.", "Here's how it works:".
_ANNOUNCEMENT = re.compile(
    r"\A(?:(?:ok(?:ay)?|alright|well|so)[,.]?\s+)?(?:"
    rf"let\s+me\s+{_STEP}\b|let'?s\s+{_STEP}\b|i'?ll\s+{_STEP}\b|i\s+will\s+{_STEP}\b|"
    rf"i'?m\s+going\s+to\s+{_STEP}\b|i\s+am\s+going\s+to\s+{_STEP}\b|allow\s+me\s+to\s+{_STEP}\b|"
    r"one\s+(?:moment|second|sec)\b|just\s+a\s+(?:moment|second|sec)\b|hold\s+on\b|"
    r"give\s+me\s+a\s+(?:moment|second|sec)\b|bear\s+with\s+me\b|"
    r"(?:checking|looking|searching)\s+(?:that|it|now|on\s+that)\b|"
    r"here(?:'s|\s+is|\s+are)\s+(?:what|how|a|an|the|some)\b[^:]*:\s*\Z"
    r")",
    re.IGNORECASE,
)
_CONTENT = re.compile(r"\d|[\"“”`]")  # a figure or a quoted name: the sentence informs


def preamble(text: str) -> str:
    """Return the first sentence when it is only a preamble, or "" when the reply starts to answer.

    An approximation, kept narrow so it does not flag an answer: a preamble is a short first
    sentence (at most `MAX_PREAMBLE_WORDS` words) that opens with a phrase announcing what Jarvis
    is about to do ("Let me check.", "I'll look that up.", "One moment.", "Here's how it works:"),
    holds no figure or quotation, and carries nothing after a colon. A longer announcement, or one
    in other words, passes, and so does a first sentence that announces and answers in one.
    """
    sentences = split_sentences(text)
    if not sentences:
        return ""
    first = sentences[0]
    after_colon = first.partition(":")[2].strip()
    if (
        _ANNOUNCEMENT.match(first)
        and not _CONTENT.search(first)
        and not after_colon
        and len(first.split()) <= MAX_PREAMBLE_WORDS
    ):
        return first
    return ""


_MARKDOWN: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("heading", re.compile(r"^\s{0,3}#{1,6}\s+\S", re.MULTILINE)),
    ("bullet", re.compile(r"^\s*[-*+\u2022]\s+\S", re.MULTILINE)),
    ("numbered list", re.compile(r"^\s*\d{1,3}[.)]\s+\S", re.MULTILINE)),
    ("bold", re.compile(r"(\*\*|__)(?=\S).+?(?<=\S)\1", re.DOTALL)),
    ("italic", re.compile(r"(?<![\w*])\*(?=[^\s*]).+?(?<=[^\s*])\*(?![\w*])", re.DOTALL)),
    ("code fence", re.compile(r"```|~~~")),
    ("inline code", re.compile(r"`[^`\n]+`")),
    ("table", re.compile(r"^\s*\|.*\|\s*$|^\s*\|?\s*:?-{3,}:?\s*\|", re.MULTILINE)),
    ("link", re.compile(r"\[[^\]\n]+\]\([^)\n]+\)")),
)


def markdown_found(text: str) -> list[str]:
    """Return the kinds of Markdown in `text`: headings, bullets, emphasis, code, tables, links."""
    return [name for name, pattern in _MARKDOWN if pattern.search(text)]


_PATH = re.compile(
    r"(?<![\w/:.])~/[\w.\-]*(?:/[\w.\-]+)*"  # ~/Documents/notes.txt
    r"|(?<![\w/:.~])/[\w.\-]+(?:/[\w.\-]+)*"  # /usr/bin/env
    r"|(?<![\w/.])\.{1,2}/[\w.\-]+(?:/[\w.\-]+)*"  # ./run.sh, ../notes
    r"|\b[A-Za-z]:\\[\w.\\\-]+"  # C:\Users\name
    r"|\b(?:https?|ftp)://\S+|\bwww\.\w\S*"  # a web address
)


def paths_found(text: str) -> list[str]:
    """Return the file paths and web addresses in `text`, as written."""
    return [found.group(0).rstrip(".,;:!?)") for found in _PATH.finditer(text)]


def tool_names_found(text: str, names: Collection[str]) -> list[str]:
    """Return the tool names `text` says.

    A name with an underscore is found anywhere in the words; a plain word that is also a tool
    ("weather", "calculate") only when it is written as code, in backticks or with brackets.
    """
    found: list[str] = []
    for name in sorted(names):
        escaped = re.escape(name)
        pattern = (
            rf"(?<![\w-]){escaped}(?![\w-])"
            if "_" in name
            else rf"`{escaped}`|(?<![\w-]){escaped}\("
        )
        if re.search(pattern, text, re.IGNORECASE):
            found.append(name)
    return found


def first_word(text: str) -> str:
    """Return the first word of a reply, in lower case ("" when it has none)."""
    return _word(text)


def variety(texts: Sequence[str]) -> tuple[int, int]:
    """Return how many distinct first words `texts` open with, and how many texts there are."""
    return len({first_word(text) for text in texts}), len(texts)


def check_reply(  # ruff: ignore[too-many-parameters] - the reply, its channel's bounds and what the guard dropped
    text: str,
    bounds: Bounds,
    channel: Channel,
    tool_names: Collection[str] = (),
    *,
    dropped_lead: str = "",
    dropped_offer: str = "",
) -> dict[str, str]:
    """Return each check the reply fails, with what it found; an empty dict is a clean reply."""
    failed: dict[str, str] = {}

    def note(check: str, detail: str | list[str]) -> None:
        if detail:
            failed[check] = detail if isinstance(detail, str) else ", ".join(detail)

    note("length", length_problem(text, bounds))
    note("opener", stock_opener(text, dropped_lead))
    note("closer", closing_offer(text, dropped_offer))
    note("answer_first", preamble(text))
    if channel == "voice":
        note("markdown", markdown_found(text))
        note("paths", paths_found(text))
        note("tool_names", tool_names_found(text, tool_names))
    return failed


# --- running -------------------------------------------------------------------------------


@dataclass(slots=True)
class Reply:
    """One request sent once: the reply, what the guard dropped, and which checks it failed."""

    case: str
    kind: str
    channel: str
    run: int
    request: str
    text: str
    error: str  # why the model did not answer; "" when it did
    dropped_lead: str
    dropped_offer: str
    tools: list[str]
    failures: dict[str, str] = field(default_factory=dict[str, str])


def _as_router_case(case: RegisterCase) -> router_bench.Case:
    """Return `case` as the router benchmark runs it: one request, no tool expected or judged."""
    return router_bench.Case(
        case.id,
        "core",
        "typed",
        (case.request,),
        (),
        frozenset(),
        frozenset(),
        frozenset(CHANNELS),
    )


def _dropped(session: router_bench.Session) -> tuple[str, str]:
    """Return the opener and the offer that the agent took off the model's last answer."""
    guarded = replyguard.trimmed(session.probe.said[-1] if session.probe.said else "")
    return guarded.lead.strip(), guarded.offer.strip()


def run_channel(  # ruff: ignore[too-many-parameters] - the cases, what they run on and how it is timed and shown
    cases: Sequence[RegisterCase],
    base: config.Config,
    model: ChatModel,
    variant: Variant,
    *,
    runs: int = 1,
    clock: Callable[[], float] = time.perf_counter,
    progress: Callable[[str], None] = lambda _line: None,
) -> list[Reply]:
    """Run the cases for one channel, `runs` times each after a warm-up request, and check them."""
    replies: list[Reply] = []
    warm = RegisterCase("warm-up", "fact", router_bench.WARM_UP, {})
    todo = [(warm, 0), *((case, run) for run in range(1, runs + 1) for case in cases)]
    with tempfile.TemporaryDirectory(prefix="jarvis-register-bench-") as folder:
        for number, (case, run) in enumerate(todo):
            root = Path(folder) / f"case-{number}"
            with router_bench.isolated(root), router_bench.offering_everything():
                session = router_bench.make_session(base, model, variant, root, clock)
                result = router_bench.run_case(_as_router_case(case), session, run)
                names = list(session.registry.names())
            ends_programs()
            if run == 0:
                continue  # the warm-up only loads the prompt on the server
            reply = Reply(
                case.id,
                case.kind,
                variant.channel,
                run,
                case.request,
                result.turns[-1].reply if result.turns else "",
                result.reason if result.outcome == "error" else "",
                *_dropped(session),
                [call.tool for call in result.calls],
            )
            if not reply.error:
                reply.failures = check_reply(
                    reply.text,
                    case.bounds[variant.channel],
                    variant.channel,
                    names,
                    dropped_lead=reply.dropped_lead,
                    dropped_offer=reply.dropped_offer,
                )
            replies.append(reply)
            progress(
                f"{variant.channel} {case.id} run {run}: "
                + (f"error, {reply.error}" if reply.error else f"failed {list(reply.failures)}")
            )
    return replies


# --- the report ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CaseSummary:
    """One case on one channel: replies that answered, passes per check and first-word variety."""

    id: str
    kind: str
    replies: int
    errors: int
    passed: dict[str, int]
    distinct_first_words: int


@dataclass(frozen=True, slots=True)
class Summary:
    """What one channel measured, per case and in all."""

    channel: str
    cases: list[CaseSummary]
    replies: int
    errors: int
    passed: dict[str, int]
    variety: float | None  # the mean over the cases that ran at least twice


def summarize(channel: Channel, replies: Sequence[Reply]) -> Summary:
    """Return a channel's pass counts per check, per case and in all, and its first-word variety."""
    checks = CHECKS[channel]
    cases: list[CaseSummary] = []
    for case in dict.fromkeys(r.case for r in replies):
        mine = [r for r in replies if r.case == case]
        answered = [r for r in mine if not r.error]
        cases.append(
            CaseSummary(
                case,
                mine[0].kind,
                len(answered),
                len(mine) - len(answered),
                {c: sum(c not in r.failures for r in answered) for c in checks},
                variety([r.text for r in answered])[0],
            )
        )
    ratios = [c.distinct_first_words / c.replies for c in cases if c.replies >= MIN_RUNS]
    return Summary(
        channel,
        cases,
        sum(c.replies for c in cases),
        sum(c.errors for c in cases),
        {c: sum(case.passed[c] for case in cases) for c in checks},
        statistics.fmean(ratios) if ratios else None,
    )


def _short(text: str) -> str:
    one = " ".join(text.split())
    return one if len(one) <= SHOWN_CHARS else f"{one[:SHOWN_CHARS].rstrip()}..."


def markdown(report: Report, summaries: Sequence[Summary], replies: Sequence[Reply]) -> str:
    """Return the tables to read: pass counts per case and check, then every failing reply."""
    cases = len({r.case for r in replies})
    times = f"{report.runs} run{'s' if report.runs != 1 else ''}"
    window = f", context {report.context}" if report.context else ""
    intro = (
        f"Register benchmark of {report.label}, {report.day}: {cases} requests, {times} each,"
        f" thinking `{report.thinking or 'as configured'}`,"
        f" {router_bench.temperature_of(report)}{window}."
        " A cell is replies that passed over replies that answered."
    )
    lines = [intro]
    for summary in summaries:
        checks = CHECKS[cast("Channel", summary.channel)]
        header = ["Case", "Kind", *checks, "First words"]
        lines += ["", f"### {summary.channel}", "", f"| {' | '.join(header)} |"]
        lines.append("|" + "---|" * len(header))
        rows = [
            [f"`{c.id}`", c.kind]
            + [f"{c.passed[k]}/{c.replies}" for k in checks]
            + [f"{c.distinct_first_words}/{c.replies}" if c.replies >= MIN_RUNS else "-"]
            for c in summary.cases
        ]
        total = (
            ["**All**", ""]
            + [f"{summary.passed[k]}/{summary.replies}" for k in checks]
            + ["-" if summary.variety is None else f"{summary.variety:.2f}"]
        )
        lines += [f"| {' | '.join(row)} |" for row in [*rows, total]]
        if summary.errors:
            lines.append(f"\n{summary.errors} request(s) failed and are not counted.")
    lines += ["", "Failures:"]
    failing = [(r, check, detail) for r in replies for check, detail in r.failures.items()]
    lines += [
        f"- {r.channel} `{r.case}` run {r.run}, {check} ({_short(detail)}): {_short(r.text)}"
        for r, check, detail in failing
    ] or ["- none"]
    return "\n".join(lines)


def write_results(out: Path, report: Report, summary: Summary, replies: Sequence[Reply]) -> Path:
    """Write one channel's summary and every reply, with its failures, as JSON; return the file."""
    out.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", report.label).strip("-") or "model"
    path = out / f"{name}-register-{summary.channel}.json"
    document = {
        "report": asdict(report),
        "summary": asdict(summary),
        "replies": [asdict(r) for r in replies if r.channel == summary.channel],
    }
    path.write_text(json.dumps(document, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def write_sample(
    out: Path, report: Report, replies: Sequence[Reply], count: int, seed: int
) -> Path:
    """Write `count` answered replies, chosen at random with `seed`, for a slop-check reading."""
    out.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", report.label).strip("-") or "model"
    path = out / f"{name}-register-sample.md"
    answered = [r for r in replies if not r.error and r.text.strip()]
    picker = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - a repeatable pick
    chosen = picker.sample(answered, min(count, len(answered)))
    about = (
        f"{len(chosen)} of {len(answered)} replies, chosen at random (seed {seed}). Voice replies"
        " are spoken words; chat replies are Markdown. Read for filler, machine-sounding phrasing"
        " and wrong structure."
    )
    lines = [f"# Reply sample of {report.label}, {report.day}", "", about]
    for number, reply in enumerate(chosen, 1):
        quoted = "\n".join(f"> {line}" if line else ">" for line in reply.text.splitlines())
        lines += [
            "",
            f"## {number}. {reply.channel}, `{reply.case}` (run {reply.run})",
            "",
            f"Request: {reply.request}",
            "",
            quoted,
        ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# --- the baseline --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LoggedReply:
    """One reply from an audit log, and what the guard dropped from it."""

    channel: str
    text: str
    dropped_lead: str
    dropped_offer: str


def read_audit(path: Path, last: int = BASELINE_LAST) -> tuple[dict[str, list[LoggedReply]], int]:
    """Return the newest `last` replies per channel in an audit log, and how many were of others.

    A line that is not JSON is skipped. Voice is what the voice service wrote (`via` "voice"), chat
    what the chat window wrote; `jarvisctl -p` and the rest are counted, not read. The guard's
    `reply_trimmed` event comes just before its reply's `reply` event, from the same source.

    """
    found: dict[str, list[LoggedReply]] = {"voice": [], "chat": []}
    pending: dict[tuple[str, str], tuple[str, str]] = {}
    other = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = obj(json.loads(line))
        except ValueError:
            continue
        key = (str(row.get("via", "")), str(row.get("session", "")))
        match row.get("event"):
            case "reply_trimmed":
                pending[key] = (str(row.get("lead") or ""), str(row.get("offer") or ""))
            case "reply" if isinstance(row.get("text"), str):
                lead, offer = pending.pop(key, ("", ""))
                channel = {VOICE_VIA: "voice", "chat": "chat"}.get(key[0])
                if channel is None:
                    other += 1
                else:
                    found[channel].append(LoggedReply(channel, str(row["text"]), lead, offer))
            case _:
                pass
    return {channel: rows[-last:] for channel, rows in found.items()}, other


def _spread(values: Sequence[int]) -> str:
    if not values:
        return "-"
    return f"{percentile(values, 0.5):.0f} / {percentile(values, P90):.0f} / {max(values)}"


def baseline_lines(
    replies: Mapping[str, Sequence[LoggedReply]],
    other: int = 0,
    tool_names: Collection[str] = TOOL_NAMES,
) -> list[str]:
    """Return the counts of the reply checks over logged replies; never a reply's text."""
    total = sum(len(rows) for rows in replies.values())
    lines = [f"Baseline over {total} recent replies ({other} from other sources not read)."]
    for channel in CHANNELS:
        rows = replies.get(channel, [])
        if not rows:
            lines.append(f"{channel}: no replies")
            continue
        counts: Counter[str] = Counter()
        for row in rows:
            counts["stock opener"] += bool(stock_opener(row.text, row.dropped_lead))
            counts["closing offer"] += bool(closing_offer(row.text, row.dropped_offer))
            counts["opener dropped by the guard"] += bool(row.dropped_lead.strip())
            counts["offer dropped by the guard"] += bool(row.dropped_offer.strip())
            counts["preamble first sentence"] += bool(preamble(row.text))
            counts["empty"] += not row.text.strip()
            if channel == "voice":
                counts["markdown"] += bool(markdown_found(row.text))
                counts["path or address"] += bool(paths_found(row.text))
                counts["tool name"] += bool(tool_names_found(row.text, tool_names))
        said = ", ".join(f"{name} {count}" for name, count in counts.items())
        distinct, runs = variety([row.text for row in rows])
        sizes = (
            f"{channel}: characters p50 / p90 / max {_spread([len(r.text) for r in rows])};"
            f" sentences {_spread([len(split_sentences(r.text)) for r in rows])};"
            f" distinct first words {distinct}/{runs}"
        )
        lines += [f"{channel}: {len(rows)} replies; {said}", sizes]
    return lines


# --- the command ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(
        prog="register_bench.py",
        description="Check how Jarvis's replies read, on a model server or from an audit log.",
    )
    parser.add_argument("--base-url", help="the server's OpenAI endpoint, ending in /v1")
    secret = parser.add_mutually_exclusive_group()
    secret.add_argument(
        "--key", help="the API key (visible to other users of this PC; prefer --key-file)"
    )
    secret.add_argument(
        "--key-file",
        type=Path,
        help="a private file with a STRATA_API_KEY=... line (Jarvis's own strata.env is one)",
    )
    parser.add_argument("--out", type=Path, help="the folder for the JSON results and the sample")
    parser.add_argument("--model", default="jarvis", help="the model name the server expects")
    parser.add_argument(
        "--label", default="", help="the model's name in the results (default: --model)"
    )
    parser.add_argument("--cases", type=Path, default=CASES_FILE, help="the request set")
    parser.add_argument(
        "--config",
        type=Path,
        help="a config file for Jarvis's own settings (default: its defaults)",
    )
    parser.add_argument(
        "--channel", action="append", choices=CHANNELS, help="only this channel (repeatable)"
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="ID_OR_KIND",
        help="only these cases or kinds, such as `depth` (repeatable)",
    )
    parser.add_argument(
        "--runs",
        type=router_bench.positive,
        default=1,
        help="times each case runs per channel (default 1; first-word variety needs 2 or more)",
    )
    parser.add_argument(
        "--sample",
        type=int,
        default=0,
        metavar="N",
        help="write N replies, chosen at random, to a Markdown file in --out for jarvis-slop-check",
    )
    parser.add_argument("--seed", type=int, default=0, help="the seed of --sample's choice")
    parser.add_argument(
        "--thinking",
        choices=("none", "low", "medium", "high"),
        default="",
        help="override the channels' thinking",
    )
    parser.add_argument(
        "--context",
        type=router_bench.positive,
        default=0,
        help="the server's context window in tokens (default: what it reports)",
    )
    parser.add_argument(
        "--timeout", type=float, default=240.0, help="seconds one model call may take"
    )
    parser.add_argument(
        "--tokenizer",
        type=Path,
        help="the served model's tokenizer folder: send Jarvis's bias against stock openers",
    )
    parser.add_argument(
        "--opener-bias",
        type=float,
        default=replyguard.OPENER_BIAS,
        help="the bias against each stock opener, with --tokenizer (default: Jarvis's own)",
    )
    parser.add_argument(
        "--baseline-audit",
        type=Path,
        metavar="PATH",
        help="read a Jarvis audit log instead of a server: print counts of the checks over its"
        " recent replies, never their text",
    )
    parser.add_argument(
        "--baseline-last",
        type=router_bench.positive,
        default=BASELINE_LAST,
        help="how many of the newest replies per channel the baseline reads",
    )
    return parser


def _baseline(args: argparse.Namespace) -> int:
    try:
        replies, other = read_audit(args.baseline_audit, args.baseline_last)
    except OSError as exc:
        print(f"register_bench: {exc.strerror or exc}", file=sys.stderr)
        return EXIT_REFUSED
    print("\n".join(baseline_lines(replies, other)))
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    connector: Callable[
        [str, str, str, float], tuple[ChatModel, ModelStatus]
    ] = router_bench.connect,
    clock: Callable[[], float] = time.perf_counter,
    today: Callable[[], str] = lambda: datetime.now(UTC).strftime("%Y-%m-%d"),
) -> int:
    """Run the benchmark and return the exit status: 0 measured, 2 refused, 3 with errors."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.baseline_audit is not None:
        return _baseline(args)
    if args.base_url is None or args.out is None or (args.key is None and args.key_file is None):
        parser.error("--base-url, --out and --key or --key-file are needed (or --baseline-audit)")
    if why := router_bench.no_program(None, CHANNELS):
        print(f"register_bench: {why}", file=sys.stderr)
        return EXIT_REFUSED
    try:
        key = router_bench.key_of(args)
        cases = load_cases(args.cases)
        base = config.load(args.config) if args.config else config.Config()
        model, status = connector(args.base_url, key, args.model, args.timeout)
    except (OSError, CaseError, config.ConfigError, UnavailableError) as exc:
        print(f"register_bench: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    model = router_bench.with_temperature(
        model, base.model.temperature, base.model.thinking_temperature
    )
    if args.tokenizer is not None:
        model = router_bench.with_opener_bias(model, args.tokenizer, args.opener_bias)
    chosen = select(cases, args.only)
    if not chosen:
        print("register_bench: no case matches the choice", file=sys.stderr)
        return EXIT_REFUSED
    context = args.context or status.context or 0
    report = Report(
        args.label or status.name or args.model,
        today(),
        args.runs,
        args.thinking,
        context,
        base.model.temperature,
        base.model.thinking_temperature,
    )
    every: list[Reply] = []
    summaries: list[Summary] = []
    for channel in args.channel or CHANNELS:
        replies = run_channel(
            chosen,
            base,
            model,
            Variant(channel, "all", args.thinking, context),
            runs=args.runs,
            clock=clock,
            progress=lambda line: print(line, file=sys.stderr, flush=True),
        )
        summary = summarize(channel, replies)
        every += replies
        summaries.append(summary)
        write_results(args.out, report, summary, replies)
    print(markdown(report, summaries, every))
    if args.sample:
        print(f"sample: {write_sample(args.out, report, every, args.sample, args.seed)}")
    return EXIT_ERRORS if any(s.errors for s in summaries) else 0


if __name__ == "__main__":
    sys.exit(main())
