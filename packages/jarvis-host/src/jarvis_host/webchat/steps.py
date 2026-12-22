"""Project each step of a web chat request for the browser: its call, its result and thinking.

The web chat shows the person who asked the work done for their own request in full (ADR 0049):
each call's arguments as the model gave them, the text its result gave back, and the model's
thinking. Every string is masked by `redact` and bounded here, in the worker, and checked again
at the sandbox boundary (`clean_operation_step`) before it reaches the browser or the history.
"""

import json
import re
import time
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast
from urllib.parse import urlsplit

from jarvis import config, contract, paths
from jarvis.jsonutil import obj
from jarvis.redact import MARK, redact

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, MutableMapping, Sequence

    from jarvis.agent.hooks import CallShown, Progress

MAX_STEPS = 100_000  # calls and thoughts of one request: a runaway's ceiling, bytes are the bound
MAX_TARGET = 80
MAX_CALL = 240  # the argument shown beside the tool's name
MAX_SUMMARY = 200  # the result's line under it
MAX_INPUT = 4000
MAX_OUTPUT = 12_000
MAX_THOUGHT = 32_000
MAX_SECONDS = 86_400.0
_MAX_RESULT = 9999
_MAX_SAVED = 640_000  # one reply's saved steps, as JSON
_MAX_LIVE = 8_000_000  # the steps of a request still running, kept in memory, as text
_MIN_CUT = 200  # an output this short is kept whole when saved steps are cut to fit
_HEAVY = ("output", "input", "text", "call", "summary")  # what old steps lose first when too long
_NAME = re.compile(r"[\w][\w .-]*\Z")
_HOST = re.compile(r"[a-z0-9][a-z0-9.-]*\.[a-z][a-z0-9-]*\Z")
_RESULT = re.compile(r"Search result #[1-9][0-9]{0,3}\Z")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")  # bidi overrides too
_LABELS = {
    "workspace_download": ("write", "Downloading to Files"),
    "site_manage": ("other", "Managing site"),
    "web_search": ("search", "Searching the web"),
    "reddit_search": ("search", "Searching Reddit"),
    "image_search": ("search", "Searching for images"),
    "search_files": ("file_search", "Searching workspace files"),
    "web_read": ("page", "Reading a web page"),
    "see_pictures": ("page", "Looking at pictures"),
    "watch_video": ("page", "Watching a video"),
    "reddit_read": ("page", "Reading a Reddit thread"),
    "browser_open": ("open_page", "Opening a web page"),
    "browser_preview": ("open_page", "Opening a private preview"),
    "browser_act": ("page", "Testing a preview"),
    "browser_screenshot": ("page", "Capturing a page"),
    "create_document": ("write", "Create document"),
    "edit_document": ("write", "Edit document"),
    "redact_pdf": ("write", "Redact PDF"),
    "redact_docx": ("write", "Redact Word"),
    "redact_xlsx": ("write", "Redact Excel"),
    "artifact_create": ("write", "Creating an artifact"),
    "artifact_update": ("write", "Editing an artifact"),
    "artifact_delete": ("write", "Deleting an artifact"),
    "list_dir": ("folder", "Listing a workspace folder"),
    "read_file": ("read", "Reading a file"),
    "write_file": ("write", "Writing a file"),
    "run_command": ("command", "Running a workspace command"),
    "weather": ("weather", "Checking the weather"),
    "time_now": ("time", "Checking the time"),
    "memory_save": ("memory", "Saving to memory"),
    "memory_search": ("memory", "Searching memory"),
    "memory_forget": ("memory", "Forgetting a memory"),
    "remember": ("note", "Checking standing instructions"),
    "switch_model": ("mode", "Switching mode"),
}
# The short name shown for a call, as a coding agent's log names its tools.
_NAMES = {
    "web_search": "Search",
    "reddit_search": "Reddit search",
    "image_search": "Image search",
    "search_files": "Find",
    "web_read": "Fetch",
    "see_pictures": "Look",
    "watch_video": "Watch",
    "reddit_read": "Reddit",
    "browser_open": "Open",
    "browser_preview": "Preview",
    "browser_act": "Interact",
    "browser_screenshot": "Capture",
    "create_document": "Create document",
    "edit_document": "Edit document",
    "redact_pdf": "Redact PDF",
    "redact_docx": "Redact Word",
    "redact_xlsx": "Redact Excel",
    "artifact_create": "Create",
    "artifact_update": "Edit",
    "artifact_delete": "Delete",
    "list_dir": "List",
    "read_file": "Read",
    "write_file": "Write",
    "run_command": "Bash",
    "weather": "Weather",
    "time_now": "Time",
    "memory_save": "Memory",
    "memory_search": "Memory search",
    "memory_forget": "Forget",
    "remember": "Remember",
    "switch_model": "Mode",
}
# What a search's result lists, one match for each result, and what a result is called.
_COUNTED = {
    "web_search": (
        re.compile(r"^[0-9]{1,5}\. .*\n {3}https?://", re.MULTILINE),
        ("result", "results"),
    ),
    "image_search": (
        re.compile(r"^[0-9]{1,5}\. .*\[image_id i[0-9]+\]", re.MULTILINE),
        ("picture", "pictures"),
    ),
    "reddit_search": (
        re.compile(r"^[0-9]{1,5}\. .*\[post_id [a-z0-9]+\]", re.MULTILINE),
        ("thread", "threads"),
    ),
}
_PAGE_ADDRESS = re.compile(r":(?: +https?://\S*)?\Z")  # how a page's first line ends
# The argument that says what a call is about, in the order looked for; quoted when it is words.
_MAIN = (
    "command",
    "url",
    "source",
    "path",
    "query",
    "pattern",
    "glob",
    "find",
    "location",
    "name",
    "text",
)
_QUOTED = frozenset({"query", "pattern", "find", "text"})
_OTHER = ("other", "Using a tool")
# `todo_write` too: the page shows the list itself, docked above the message box.
_HIDDEN = frozenset({"no_action", "think_harder", "stay_quiet", "todo_write"})
_RESULTS = {
    "tool_failed": "failed",
    "tool_blocked": "blocked",
    "tool_stopped": "stopped",
    "tool_uncertain": "unconfirmed",
    "action_limit": "blocked",
}
CATEGORIES = frozenset(
    {
        "ok",
        "failed",
        "denied",
        "scope",
        "target",
        "review",
        "invalid",
        "incomplete",
        "stale",
        "ambiguous",
        "exists",
        "exit",
        "cancelled",
        "timeout",
        "cutoff",
        "uncertain",
        "blocked",
        "repeat",
    }
)
_OUTCOMES = frozenset(contract.CHOICES["step_outcome"])
# The audit events that start a compaction, and the line the page shows while it runs (a
# `status` step): it ends with the `compacted` event or the next step.
COMPACTING = {
    "request_compacting": "Compacting the run's notes",
    "memory_summarizing": "Compacting the conversation",
}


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
_INTERNAL = re.compile(
    r"(?<![\w.:-])(?:"
    r"(?:127|10)(?:\.\d{1,3}){3}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}"
    r"|192\.168(?:\.\d{1,3}){2}"
    r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2}"
    r"|169\.254(?:\.\d{1,3}){2}"
    r"|\[?(?:f[cd][0-9a-f]{2}|fe80)(?::[0-9a-f]{0,4}){2,7}\]?"
    r"|[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net"
    r")(?::\d{1,5})?(?![\w.-])",
    re.IGNORECASE,
)
_HOME = re.compile(r"(?<![\w.:/\]-])/home/[^/\s'\"`]+")  # a path, not a web address's
# Jarvis's own mounts in a profile's sandbox: its code, environment and the profile's state.
_MOUNTS = re.compile(
    r"(?<![\w.\]/-])/(?:profile|jarvis/(?:src|packages|contracts|venv|bin))(?![\w.-])"
)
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
    """Return `text` with secrets and whatever names the service's own set-up masked.

    Token-shaped secrets (`redact`), this machine's own paths, addresses and keys
    (`private_values`), home folders (the account name in them), Jarvis's own sandbox mounts
    and internal network addresses. The workspace and the public internet stay as they are.
    """
    text = redact(text)
    for value in private_values():
        text = text.replace(value, _HIDDEN_PATH if value.startswith("/") else _HIDDEN_ADDRESS)
    text = _HOME.sub("/home/[user]", text)
    text = _MOUNTS.sub(_HIDDEN_PATH, text)
    return _INTERNAL.sub(_HIDDEN_ADDRESS, text)


def shown(text: str, limit: int) -> str:
    """Return `text` masked, without control characters, and cut to `limit` with a note."""
    clean = _CONTROL.sub("", mask(text).replace("\r\n", "\n").replace("\r", "\n"))
    if len(clean) <= limit:
        return clean
    rest = len(clean) - limit
    return f"{clean[:limit]}\n… {rest:,} more characters not shown"


def _bounded(raw: object, limit: int) -> str:
    """Return a string field from the worker as the browser may get it, or "" if it is not one."""
    if not isinstance(raw, str) or not raw:
        return ""
    # Masked again on the server's side: a worker that missed something cannot pass it on.
    clean = _CONTROL.sub("", mask(raw))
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


def _describe(action: str, args: object) -> str:
    values = obj(args)
    if action in {"folder", "read", "write", "file_search"}:
        path = values.get("path")
        if isinstance(path, str) and not any(
            part.startswith(".") for part in path.removeprefix("./").split("/")
        ):
            if path.startswith("/") and not path.startswith("/workspace/"):
                return ""
            return _target(action, path.rstrip("/").rsplit("/", 1)[-1])
    if action in {"page", "open_page"}:
        number = values.get("result")
        if type(number) is int and 1 <= number <= _MAX_RESULT:
            return f"Search result #{number}"
        url = values.get("url", values.get("source"))  # `watch_video` names a link `source`
        if isinstance(url, str):
            try:
                parts = urlsplit(url)
            except ValueError:
                return ""
            if parts.scheme in {"http", "https"} and parts.hostname:
                return _target(action, parts.hostname)
    return ""


def _name(op: str) -> str:
    return _NAMES.get(op) or op.replace("_", " ").strip().capitalize()[:40] or "Tool"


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
    if name := _bounded(raw.get("name"), 40):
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
class OperationSteps:
    """Turn a request's audit events, calls and thinking into numbered browser steps.

    Audit events give each step its place and outcome; `call` gives the arguments as the model
    wrote them (the audit log keeps some only as digests) and the text each call returned;
    `thought` gives each answer's thinking. A call's result may be told before or after its
    outcome is audited, so it goes to the browser as its own `tool_detail` event.
    """

    count: int = 0
    terminals: dict[tuple[str, str], list[int]] = field(default_factory=dict)
    pending: dict[tuple[str, str], list[int]] = field(default_factory=dict)
    waiting: dict[tuple[str, str], list[int]] = field(default_factory=dict)
    given: dict[tuple[str, str], list[Mapping[str, object]]] = field(default_factory=dict)
    began: dict[int, float] = field(default_factory=dict)
    took: dict[int, float] = field(default_factory=dict)  # each call's own run time, when told
    thinking_s: float = 0.0
    clock: Callable[[], float] = time.monotonic

    def event(self, entry: dict[str, object]) -> dict[str, object] | None:
        """Turn one audit event into a step event, or None when it is not one."""
        kind = entry.get("event")
        op = entry.get("op")
        if not isinstance(kind, str) or not isinstance(op, str) or op in _HIDDEN:
            return None
        key = ("other" if entry.get("unavailable") else op, str(entry.get("action", "")))
        if kind in {"tool_call", "tool_rejected", "tool_denied"}:
            start = self._called(kind, op, key, entry)
            if start:
                self.terminals.setdefault(key, []).append(self.count)
            return start
        if kind == "tool_outcome":
            return self._terminal(op, key, entry)
        outcome = (
            ("done" if entry.get("ok") is True else "failed")
            if kind == "tool_result"
            else _RESULTS.get(kind)
        )
        if outcome and (ids := self.pending.get(key)):
            step_id = ids.pop(0)
            if not ids:
                del self.pending[key]
            payload: dict[str, object] = {
                "kind": "tool_done",
                "label": "Thinking",
                "step_id": step_id,
                "outcome": outcome,
                "ok": outcome == "done",
            }
            began = self.began.pop(step_id, None)
            if (took := self.took.pop(step_id, None)) is not None:
                payload["seconds"] = round(took, 1)  # beside others, it ended before the slowest
            elif began is not None:
                payload["seconds"] = round(self.clock() - began, 1)
            return payload
        return None

    def _terminal(
        self, op: str, key: tuple[str, str], entry: dict[str, object]
    ) -> dict[str, object] | None:
        code = entry.get("outcome")
        if not isinstance(code, str) or code not in CATEGORIES:
            return None
        if ids := self.terminals.get(key):
            step = ids.pop(0)
            if not ids:
                del self.terminals[key]
            return {"kind": "tool_detail", "step_id": step, "category": code}
        if start := self._called("tool_outcome", op, key, entry):
            start["category"] = code
        return start

    def _called(
        self, kind: str, op: str, key: tuple[str, str], entry: dict[str, object]
    ) -> dict[str, object] | None:
        given = self.given.get(key)
        args = given.pop(0) if given else None
        if given is not None and not given:
            del self.given[key]
        if self.count >= MAX_STEPS:
            return None
        self.count += 1
        action, label = _LABELS.get(op, _OTHER)
        blocked = kind != "tool_call" or entry.get("verdict") == "deny" or entry.get("not_run")
        payload: dict[str, object] = {
            "kind": "tool",
            "label": label,
            "op": op if op in _LABELS else "",
            "action": action,
            "step_id": self.count,
            "name": _name(op),
        }
        if op in {"create_document", "edit_document", "redact_docx", "redact_xlsx", "redact_pdf"}:
            args = None
        if args is not None:
            payload["call"] = shown(_call(args), MAX_CALL)
            payload["input"] = shown(_input(args), MAX_INPUT)
        if blocked:
            payload["outcome"] = "blocked"
            if kind != "tool_call" and isinstance(reason := entry.get("reason"), str) and reason:
                payload["summary"] = shown(reason[:1].upper() + reason[1:], MAX_SUMMARY)
            return payload
        self.pending.setdefault(key, []).append(self.count)
        self.waiting.setdefault(key, []).append(self.count)
        self.began[self.count] = self.clock()
        if detail := _describe(action, entry.get("args")):
            payload["detail"] = detail
        return payload

    def call(self, info: CallShown) -> dict[str, object] | None:
        """Keep a call's arguments for its audit event, or give the result of one that ran."""
        if info.op in _HIDDEN:
            return None
        key = (info.op, info.digest)
        if info.text is None:
            self.given.setdefault(key, []).append(dict(info.args))
            return None
        ids = self.waiting.get(key)
        if not ids:
            return None
        step_id = ids.pop(0)
        if not ids:
            del self.waiting[key]
        if info.seconds is not None:
            self.took[step_id] = info.seconds
        return {
            "kind": "tool_detail",
            "step_id": step_id,
            "summary": shown(_summary(info.op, info.text, ok=info.ok), MAX_SUMMARY),
            "output": shown(info.text, MAX_OUTPUT),
        }

    def progress(self, info: Progress) -> None:
        """Note how long the answer being written has been thinking."""
        if info.doing == "thinking":
            self.thinking_s = info.seconds

    def thought(self, text: str) -> dict[str, object] | None:
        """Give one answer's thinking as a step, with how long it took."""
        seconds, self.thinking_s = self.thinking_s, 0.0
        if not text.strip() or self.count >= MAX_STEPS:
            return None
        self.count += 1
        return {
            "kind": "thought",
            "step_id": self.count,
            "text": shown(text.strip(), MAX_THOUGHT),
            "seconds": round(seconds, 1),
        }


def _clean_tool(raw: dict[str, object]) -> dict[str, object] | None:
    blocked = raw.get("outcome") == "blocked"
    row = _row(raw, "blocked" if blocked else "running")
    if row is None:
        return None
    payload: dict[str, object] = {
        "kind": "tool",
        "step_id": row["step_id"],
        "label": row["label"],
        "action": row["action"],
        "op": raw["op"] if raw["op"] in _LABELS else "",
    }
    payload.update(
        {
            key: value
            for key, value in row.items()
            if key in {"name", "call", "input", "summary", "category"}
        }
    )
    if blocked:
        payload["outcome"] = "blocked"
    elif "detail" in row:
        payload["detail"] = row["detail"]
    return payload


def _clean_done(raw: dict[str, object]) -> dict[str, object] | None:
    step_id, outcome = _step_id(raw.get("step_id")), raw.get("outcome")
    if step_id is None or not isinstance(outcome, str) or outcome not in _OUTCOMES:
        return None
    payload: dict[str, object] = {
        "kind": "tool_done",
        "step_id": step_id,
        "label": "Thinking",
        "outcome": outcome,
        "ok": outcome == "done",
    }
    if (seconds := _seconds(raw.get("seconds"))) is not None:
        payload["seconds"] = seconds
    return payload


def _clean_detail(raw: dict[str, object]) -> dict[str, object] | None:
    step_id = _step_id(raw.get("step_id"))
    summary, output = _results(raw)
    code = raw.get("category")
    if not isinstance(code, str) or code not in CATEGORIES:
        code = ""
    if step_id is None or not (summary or output or code):
        return None
    payload: dict[str, object] = {"kind": "tool_detail", "step_id": step_id}
    if code:
        payload["category"] = code
    if summary:
        payload["summary"] = summary
    if output:
        payload["output"] = output
    return payload


def _clean_thought(raw: dict[str, object]) -> dict[str, object] | None:
    row = _thought_row(raw)
    if row is None:
        return None
    kept = {key: value for key, value in row.items() if key in {"step_id", "text", "seconds"}}
    return {"kind": "thought", **kept}


_CLEANERS = {
    "tool": _clean_tool,
    "tool_done": _clean_done,
    "tool_detail": _clean_detail,
    "thought": _clean_thought,
}


def clean_operation_step(raw: dict[str, object]) -> dict[str, object] | None:
    """Validate typed events at the sandbox boundary before sending them to a browser."""
    kind = raw.get("kind")
    cleaner = _CLEANERS.get(kind) if isinstance(kind, str) else None
    return cleaner(raw) if cleaner is not None else None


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
