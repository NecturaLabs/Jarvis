"""Project each step of a web chat request for the browser: its call, its result and thinking.

The web chat shows the person who asked the work done for their own request in full (ADR 0049):
each call's arguments as the model gave them, the text its result gave back, and the model's
thinking. Every string is masked by `redact` and bounded here, in the worker, and checked again
at the sandbox boundary (`clean_operation_step`) before it reaches the browser or the history.
"""

import json
import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast
from urllib.parse import urlsplit

from jarvis import config, contract, paths
from jarvis.jsonutil import obj
from jarvis.redact import MARK, redact, visible

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, MutableMapping, Sequence


_LIMITS: dict[str, int] = contract.LIMITS["trace"]
# Calls and thoughts of one request: a runaway's ceiling, since bytes are the bound.
MAX_STEPS: int = _LIMITS["calls"]
MAX_TARGET: int = _LIMITS["target_characters"]
MAX_NAME: int = _LIMITS["tool_characters"]
MAX_CALL: int = _LIMITS["call_characters"]  # the argument shown beside the tool's name
MAX_SUMMARY: int = _LIMITS["summary_characters"]  # the result's line under it
MAX_INPUT: int = _LIMITS["arguments_characters"]
MAX_OUTPUT: int = _LIMITS["output_characters"]
MAX_THOUGHT: int = _LIMITS["thought_characters"]
MAX_SECONDS: int = _LIMITS["seconds"]
_MAX_SAVED: int = _LIMITS["saved_characters"]  # one reply's saved steps, as JSON
_MAX_LIVE = 8_000_000  # the steps of a request still running, kept in memory, as text
_MIN_CUT = 200  # an output this short is kept whole when saved steps are cut to fit
_HEAVY = ("output", "input", "text", "call", "summary")  # what old steps lose first when too long
_NAME = re.compile(r"[\w][\w .-]*\Z")
_HOST = re.compile(r"[a-z0-9][a-z0-9.-]*\.[a-z][a-z0-9-]*\Z")
_RESULT = re.compile(r"Search result #[1-9][0-9]{0,3}\Z")
# Each operation's class and the words shown for it.
_LABELS: dict[str, tuple[str, str]] = {
    op: (action, label) for op, (action, label) in contract.CHOICES["step_label"].items()
}
# The short name shown for a call, as a coding agent's log names its tools.
_NAMES: dict[str, str] = contract.CHOICES["step_name"]
# What a search's result lists, one match for each result, and what a result is called.
_COUNTED = {
    op: (re.compile(listed), (one, many))
    for op, (listed, one, many) in contract.CHOICES["step_counted"].items()
}
_PAGE_ADDRESS = re.compile(r":(?: +https?://\S*)?\Z")  # how a page's first line ends
# The argument that says what a call is about, in the order looked for; quoted when it is words.
_MAIN: list[str] = contract.CHOICES["step_about"]
_QUOTED = frozenset(contract.CHOICES["step_quoted"])
_OTHER = ("other", "Using a tool")
# `todo_write` too: the page shows the list itself, docked above the message box.
_HIDDEN = frozenset({"no_action", "think_harder", "stay_quiet", "todo_write"})
CATEGORIES = frozenset(contract.CHOICES["step_category"])
_OUTCOMES = frozenset(contract.CHOICES["step_outcome"])


class StepRow(TypedDict):
    """A bounded activity row: one call attempt, or one answer's thinking (`action` "thought")."""

    step_id: int
    action: str
    label: str
    status: str
    category: NotRequired[str]
    detail: NotRequired[str]
    name: NotRequired[str]
    call: NotRequired[str]
    input: NotRequired[str]
    summary: NotRequired[str]
    output: NotRequired[str]
    seconds: NotRequired[float]
    text: NotRequired[str]


# Addresses of the service's own network: private, shared (a tailnet's), link-local and unique
# local ranges, and tailnet names. A profile reaches only the public internet, so none of these is
# ever the person's own.
_INTERNAL = re.compile(contract.MASKS["set_up"]["address"])
_HOME = re.compile(contract.MASKS["set_up"]["home"])  # a path, not a web address's
# Jarvis's own mounts in a profile's sandbox: its code, environment and the profile's state.
_MOUNTS = re.compile(contract.MASKS["set_up"]["mount"])
_HIDDEN_PATH = "[jarvis]"
_HIDDEN_ADDRESS = "[internal address]"
_SHORTEST_SECRET = 6
_KEEP = frozenset({"/", "/workspace", "/tmp", "/usr"})  # ruff: ignore[hardcoded-temp-file] - never masked


@cache
def private_values() -> tuple[str, ...]:
    """Return this machine's own paths, service addresses and keys, longest first.

    They name how the service is set up (where it keeps its state, the model and search servers
    it calls, the key it calls the model with) and are never shown in a step. Each is read once;
    one that cannot be read is left out.
    """
    found: set[str] = {str(Path.home()), str(Path(__file__).resolve().parents[3])}
    for read in (paths.state_dir, paths.config_dir, paths.default_data_dir):
        try:
            found.add(str(read()))
        except OSError, RuntimeError, KeyError:
            continue
    try:
        cfg = config.load()
    except config.ConfigError, OSError:
        cfg = None
    if cfg is not None:
        for url in (cfg.research.searxng_url, cfg.model_base_url()):
            parts = urlsplit(url)
            found.update({url.rstrip("/"), parts.netloc} if parts.netloc else set())
    for key_file in (
        paths.strata_key_file(),
        paths.backend_strata_key_file(),
        paths.remote_strata_key_file(),
    ):
        try:
            found.add(key_file.read_text(encoding="utf-8").strip())
        except OSError, UnicodeDecodeError:
            continue
    kept = {
        value
        for value in found
        if len(value) >= _SHORTEST_SECRET
        and value not in _KEEP
        and not any(keep.startswith(value) for keep in _KEEP)
    }
    return tuple(sorted(kept, key=len, reverse=True))


def mask(text: str) -> str:
    """Return `text` without control characters, secrets and what names the service's own set-up.

    The control characters go first: one that is not shown must not hide a secret that is. Then
    token-shaped secrets (`redact`), this machine's own paths, addresses and keys
    (`private_values`), home folders (the account name in them), Jarvis's own sandbox mounts
    and internal network addresses. The workspace and the public internet stay as they are.
    """
    text = redact(visible(text))
    for value in private_values():
        text = text.replace(value, _HIDDEN_PATH if value.startswith("/") else _HIDDEN_ADDRESS)
    text = _HOME.sub("/home/[user]", text)
    text = _MOUNTS.sub(_HIDDEN_PATH, text)
    return _INTERNAL.sub(_HIDDEN_ADDRESS, text)


def shown(text: str, limit: int) -> str:
    """Return `text` masked and cut to `limit` with a note."""
    clean = mask(text.replace("\r\n", "\n").replace("\r", "\n"))
    if len(clean) <= limit:
        return clean
    rest = len(clean) - limit
    return f"{clean[:limit]}\n… {rest:,} more characters not shown"


def _bounded(raw: object, limit: int) -> str:
    """Return a string field from the worker as the browser may get it, or "" if it is not one."""
    if not isinstance(raw, str) or not raw:
        return ""
    # Masked again on the server's side: a worker that missed something cannot pass it on.
    clean = mask(raw)
    return clean if len(clean) <= limit + 64 else ""  # room for `shown`'s note


def _value(raw: object) -> str:
    return raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)


def _call(args: Mapping[str, object]) -> str:
    """Return the argument line shown beside a call's name: what the call is about."""
    for key in _MAIN:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            text = " ".join(value.split())
            if key in {"url", "source"}:  # masked first: the password pattern needs the scheme
                text = re.sub(r"\Ahttps?://", "", mask(text))
            # In quotes, as a coding agent's log shows a search; one with quotes of its own is
            # shown as written, never escaped and never in a second pair.
            return f'"{text}"' if key in _QUOTED and '"' not in text else text
    if type(number := args.get("result")) is int:
        return f"search result #{number}"
    return ", ".join(f"{key}={_value(value)}" for key, value in args.items())


def _input(args: Mapping[str, object]) -> str:
    return "\n".join(f"{key}: {_value(value)}" for key, value in args.items())


def _summary(op: str, text: str, *, ok: bool) -> str:
    """Return the line under a call: what it found, not the words it was asked with.

    A search says how many results it listed ("8 results"); a page read names the page ("Title
    (host)"); anything else gives its first line, without a closing colon.
    """
    if ok and (counted := _COUNTED.get(op)) is not None:
        listed, nouns = counted
        if count := len(listed.findall(text)):
            return f"{count} {nouns[count != 1]}"
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if ok and op in {"web_read", "browser_open"} and first.startswith("Page "):
        first = _PAGE_ADDRESS.sub("", first.removeprefix("Page "))
    return first.removesuffix(":").strip() or ("Done" if ok else "Failed")


def _target(action: str, raw: object) -> str:
    if not isinstance(raw, str) or not 0 < len(raw) <= MAX_TARGET or MARK in redact(raw):
        return ""
    if action in {"folder", "read", "write", "file_search"}:
        return raw if _NAME.fullmatch(raw) and raw.isprintable() else ""
    if action in {"page", "open_page"}:
        return raw if _HOST.fullmatch(raw) or _RESULT.fullmatch(raw) else ""
    return ""


def _name(op: str) -> str:
    return _NAMES.get(op) or op.replace("_", " ").strip().capitalize()[:MAX_NAME] or "Tool"


def _seconds(raw: object) -> float | None:
    if isinstance(raw, int | float) and not isinstance(raw, bool) and 0 <= raw <= MAX_SECONDS:
        return round(float(raw), 1)
    return None


def _step_id(raw: object) -> int | None:
    return raw if type(raw) is int and 1 <= raw <= MAX_STEPS else None


def _row(raw: dict[str, object], status: str) -> StepRow | None:
    op = raw.get("op")
    step_id = _step_id(raw.get("step_id"))
    if not isinstance(op, str) or step_id is None:
        return None
    action, label = _LABELS.get(op, _OTHER)
    row: StepRow = {"step_id": step_id, "action": action, "label": label, "status": status}
    if isinstance(code := raw.get("category"), str) and code in CATEGORIES:
        row["category"] = code
    if detail := _target(action, raw.get("detail")):
        row["detail"] = detail
    if name := _bounded(raw.get("name"), MAX_NAME):
        row["name"] = name
    if call := _bounded(raw.get("call"), MAX_CALL):
        row["call"] = call
    if given := _bounded(raw.get("input"), MAX_INPUT):
        row["input"] = given
    if status == "blocked" and (why := _bounded(raw.get("summary"), MAX_SUMMARY)):
        row["summary"] = why  # why it was not run
    return row


def _thought_row(raw: dict[str, object]) -> StepRow | None:
    step_id = _step_id(raw.get("step_id"))
    text = _bounded(raw.get("text"), MAX_THOUGHT)
    if step_id is None or not text:
        return None
    row: StepRow = {
        "step_id": step_id,
        "action": "thought",
        "label": "Thinking",
        "status": "done",
        "text": text,
    }
    if (seconds := _seconds(raw.get("seconds"))) is not None:
        row["seconds"] = seconds
    return row


def _results(raw: dict[str, object]) -> tuple[str, str]:
    """Return a result's checked line and output, "" for either that is missing or too long."""
    return _bounded(raw.get("summary"), MAX_SUMMARY), _bounded(raw.get("output"), MAX_OUTPUT)


def _add_results(row: StepRow, raw: dict[str, object]) -> None:
    summary, output = _results(raw)
    if (
        "category" not in row
        and isinstance(code := raw.get("category"), str)
        and code in CATEGORIES
    ):
        row["category"] = code
    if summary and "summary" not in row:
        row["summary"] = summary
    if output and "output" not in row:
        row["output"] = output


@dataclass(slots=True)
class StepTrace:
    """Keep a reply's checked step events as an append-only, bounded view for chat history.

    A long run has thousands of steps, so the bound is bytes: while it runs, the oldest steps
    give up their arguments and results first (`_MAX_LIVE`), and so do they when saved
    (`_MAX_SAVED`); a step's row is kept as long as it fits, so the page can fold the old ones.
    """

    rows: dict[int, StepRow] = field(default_factory=dict)
    size: int = 0

    offset: int = 0

    def compactions(self, send: Callable[..., None]) -> Callable[[dict[str, int]], None]:
        """Record the same compaction a live subscriber receives."""

        def relay(info: dict[str, int]) -> None:
            self.observe({"type": "compacted", **info})
            send("compacted", **info)

        return relay

    def resumed_step(self, raw: dict[str, object]) -> dict[str, object]:
        """Keep a new worker's local step numbers distinct from earlier attempts."""
        step = raw.get("step_id")
        if self.offset and type(step) is int:
            return {**raw, "step_id": step + self.offset}
        return raw

    def _note(self, raw: dict[str, object]) -> None:
        label = "Resumed after a restart"
        if raw["type"] == "compacted":
            before, after = raw.get("before"), raw.get("after")
            if type(before) is not int or type(after) is not int:
                return
            verb = "Trimmed" if raw.get("trimmed") else "Compacted"
            what = (
                " conversation"
                if raw.get("conversation")
                else " work"
                if raw.get("estimated")
                else ""
            )
            label = f"{verb}{what} {before:,} to {after:,} tokens"
            if raw.get("failed"):
                label = contract.TEXTS["compaction"]["failed"]
        else:
            self.offset = max((key for key in self.rows if key > 0), default=0)
            for row in self.rows.values():
                if row["status"] == "running":
                    row["status"] = "unconfirmed"
        index = -len(self.rows) - 1
        self.rows[index] = StepRow(step_id=index, action="note", label=label, status="done")
        self.size += _weight(self.rows[index])
        return

    def observe(self, raw: dict[str, object]) -> None:
        """Retain only checked fields; an outcome or a result is written once."""
        kind = raw.get("kind")
        step_id = raw.get("step_id")
        if raw.get("type") in {"compacted", "resumed"}:
            self._note(raw)
            return
        self._operation(raw, kind, step_id)

    def _operation(self, raw: dict[str, object], kind: object, step_id: object) -> None:
        old = self.rows.get(step_id) if type(step_id) is int else None
        before = _weight(old) if old is not None else 0
        if kind == "tool":
            status = "blocked" if raw.get("outcome") == "blocked" else "running"
            if row := _row(raw, status):
                self.rows.setdefault(row["step_id"], row)
        elif kind == "thought":
            if row := _thought_row(raw):
                self.rows.setdefault(row["step_id"], row)
        elif kind == "tool_done":
            outcome = raw.get("outcome")
            if (
                old is not None
                and isinstance(outcome, str)
                and outcome in _OUTCOMES
                and old["status"] == "running"
            ):
                old["status"] = outcome
                if (seconds := _seconds(raw.get("seconds"))) is not None:
                    old["seconds"] = seconds
        elif kind == "tool_detail" and old is not None and old["action"] != "thought":
            _add_results(old, raw)
        now = self.rows.get(step_id) if type(step_id) is int else None
        self.size += (_weight(now) if now is not None else 0) - before
        if self.size > _MAX_LIVE:
            self.size = _lighten(list(self.rows.values()), _MAX_LIVE * 3 // 4)

    def acted(self) -> bool:
        """Whether a step other than a thought was shown: the request did some work."""
        return any(row["action"] != "thought" and row["step_id"] > 0 for row in self.rows.values())

    def saved(self, *, stopped: bool = False) -> str:
        """Save confirmed outcomes, label unfinished attempts honestly, and stay within bounds.

        A step still running was `stopped` with its request, or else its end is not known.

        When the steps are too long to keep whole, the longest outputs are cut first, then the
        oldest steps give up their arguments and results, then the oldest steps themselves.
        """
        if not self.rows:
            return ""
        unfinished = "stopped" if stopped else "unconfirmed"
        rows: list[dict[str, object]] = [
            {**row, "status": unfinished} if row["status"] == "running" else dict(row)
            for row in self.rows.values()
        ]
        text = json.dumps(rows, ensure_ascii=False)
        while len(text) > _MAX_SAVED:
            longest = max(rows, key=lambda row: len(str(row.get("output") or row.get("text", ""))))
            key = "output" if "output" in longest else "text" if "text" in longest else ""
            body = str(longest.get(key, ""))
            if not key or len(body) <= _MIN_CUT:
                break
            longest[key] = shown(body, len(body) // 2)
            text = json.dumps(rows, ensure_ascii=False)
        if len(text) > _MAX_SAVED:  # a long run: the oldest steps keep only their line
            _lighten(rows, _MAX_SAVED * 3 // 4)
            text = json.dumps(rows, ensure_ascii=False)
        while len(text) > _MAX_SAVED and rows:  # then the oldest steps go
            del rows[: max(1, len(rows) // 10)]
            text = json.dumps(rows, ensure_ascii=False)
        return text


def _weight(row: Mapping[str, object]) -> int:
    """Return about how many bytes a step holds (the text it carries)."""
    return 80 + sum(len(str(row.get(key, ""))) for key in _HEAVY)


def _lighten(rows: Sequence[Mapping[str, object]], limit: int) -> int:
    """Strip arguments and results from the oldest steps until the rest weigh at most `limit`.

    Returns the weight left.
    """
    total = sum(_weight(row) for row in rows)
    for row in rows:
        if total <= limit:
            break
        total -= sum(len(str(row.get(key, ""))) for key in _HEAVY)
        for key in _HEAVY:
            cast("MutableMapping[str, object]", row).pop(key, None)
    return total


def _saved_note(entry: Mapping[str, object]) -> bool:
    key = entry.get("step_id")
    return (
        entry.get("action") == "note"
        and type(key) is int
        and key < 0
        and isinstance(entry.get("label"), str)
    )


def read_trace(value: str) -> list[StepRow]:
    """Read a bounded history snapshot; malformed data must not break chat loading."""
    if len(value) > _MAX_SAVED:
        return []
    try:
        rows = json.loads(value)
    except ValueError, RecursionError:
        return []
    if not isinstance(rows, list):
        return []
    return _read_rows(rows)


def _read_rows(rows: list[object]) -> list[StepRow]:
    result: list[StepRow] = []
    for raw in rows[:MAX_STEPS]:
        entry = obj(raw)
        status, action = entry.get("status"), entry.get("action")
        if not isinstance(status, str) or not isinstance(action, str) or status not in _OUTCOMES:
            continue
        if _saved_note(entry):
            result.append(
                StepRow(
                    step_id=-len(result) - 1,
                    action="note",
                    label=shown(str(entry["label"]), 100),
                    status="done",
                )
            )
            continue
        if action == "thought":
            if row := _thought_row(entry):
                result.append(row)
            continue
        # The database stores action classes, not operation identifiers.
        op = next((op for op, pair in _LABELS.items() if pair == (action, entry.get("label"))), "")
        if row := _row({**entry, "op": op}, status):
            if (seconds := _seconds(entry.get("seconds"))) is not None:
                row["seconds"] = seconds
            _add_results(row, entry)
            result.append(row)
    return result
