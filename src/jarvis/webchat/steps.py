"""Project browser-safe operation activity, without exposing audit records or reasoning."""

import json
import re
from dataclasses import dataclass, field
from typing import NotRequired, TypedDict
from urllib.parse import urlsplit

from jarvis.jsonutil import obj
from jarvis.redact import MARK, redact

MAX_STEPS = 64
MAX_TARGET = 80
_MAX_RESULT = 9999
_MAX_SAVED = 24_000
_NAME = re.compile(r"[\w][\w .-]*\Z")
_HOST = re.compile(r"[a-z0-9][a-z0-9.-]*\.[a-z][a-z0-9-]*\Z")
_RESULT = re.compile(r"Search result #[1-9][0-9]{0,3}\Z")
_LABELS = {
    "web_search": ("search", "Searching the web"),
    "reddit_search": ("search", "Searching Reddit"),
    "image_search": ("search", "Searching for images"),
    "search_files": ("file_search", "Searching workspace files"),
    "web_read": ("page", "Reading a web page"),
    "reddit_read": ("page", "Reading a Reddit thread"),
    "browser_open": ("open_page", "Opening a web page"),
    "list_dir": ("folder", "Listing a workspace folder"),
    "read_file": ("read", "Reading a file"),
    "write_file": ("write", "Writing a file"),
    "run_command": ("command", "Running a workspace command"),
    "weather": ("weather", "Checking the weather"),
    "time_now": ("time", "Checking the time"),
    "memory_save": ("memory", "Saving to memory"),
    "memory_search": ("memory", "Searching memory"),
    "memory_forget": ("memory", "Forgetting a memory"),
    "remember": ("note", "Updating instructions"),
}
_OTHER = ("other", "Using a tool")
_HIDDEN = frozenset({"no_action", "think_harder", "stay_quiet"})
_RESULTS = {
    "tool_failed": "failed",
    "tool_stopped": "stopped",
    "tool_uncertain": "unconfirmed",
    "action_limit": "blocked",
}
_OUTCOMES = frozenset({"done", "failed", "blocked", "stopped", "unconfirmed"})


class StepRow(TypedDict):
    """A bounded, plain activity row for a single operation attempt."""

    step_id: int
    action: str
    label: str
    status: str
    detail: NotRequired[str]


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
        url = values.get("url")
        if isinstance(url, str):
            try:
                parts = urlsplit(url)
            except ValueError:
                return ""
            if parts.scheme in {"http", "https"} and parts.hostname:
                return _target(action, parts.hostname)
    return ""


def _row(raw: dict[str, object], status: str) -> StepRow | None:
    op = raw.get("op")
    step_id = raw.get("step_id")
    if not isinstance(op, str) or type(step_id) is not int or not 1 <= step_id <= MAX_STEPS:
        return None
    action, label = _LABELS.get(op, _OTHER)
    row: StepRow = {"step_id": step_id, "action": action, "label": label, "status": status}
    if detail := _target(action, raw.get("detail")):
        row["detail"] = detail
    return row


@dataclass(slots=True)
class OperationSteps:
    """Correlate operation attempts and results without exporting private digests."""

    count: int = 0
    pending: dict[tuple[str, str], list[int]] = field(default_factory=dict)

    def event(self, entry: dict[str, object]) -> dict[str, object] | None:
        """Expose only known fields from the recorded operation event."""
        kind = entry.get("event")
        op = entry.get("op")
        if not isinstance(kind, str) or not isinstance(op, str) or op in _HIDDEN:
            return None
        action, label = _LABELS.get(op, _OTHER)
        key = (op, str(entry.get("action", "")))
        if kind in {"tool_call", "tool_rejected", "tool_denied"}:
            if self.count >= MAX_STEPS:
                return None
            self.count += 1
            blocked = (
                kind != "tool_call"
                or entry.get("verdict") == "deny"
                or entry.get("not_run") is True
            )
            payload: dict[str, object] = {
                "kind": "tool",
                "label": label,
                "op": op if op in _LABELS else "",
                "action": action,
                "step_id": self.count,
            }
            if blocked:
                payload["outcome"] = "blocked"
            else:
                self.pending.setdefault(key, []).append(self.count)
                if detail := _describe(action, entry.get("args")):
                    payload["detail"] = detail
            return payload
        outcome = (
            ("done" if entry.get("ok") is True else "failed")
            if kind == "tool_result"
            else _RESULTS.get(kind)
        )
        if outcome and (ids := self.pending.get(key)):
            step_id = ids.pop(0)
            if not ids:
                del self.pending[key]
            return {
                "kind": "tool_done",
                "label": "Thinking",
                "step_id": step_id,
                "outcome": outcome,
                "ok": outcome == "done",
            }
        return None


def clean_operation_step(raw: dict[str, object]) -> dict[str, object] | None:
    """Validate typed events at the sandbox boundary before sending them to a browser."""
    kind = raw.get("kind")
    if kind == "tool":
        blocked = raw.get("outcome") == "blocked"
        if row := _row(raw, "blocked" if blocked else "running"):
            payload: dict[str, object] = {
                "kind": kind,
                "step_id": row["step_id"],
                "label": row["label"],
                "action": row["action"],
                "op": raw["op"] if raw["op"] in _LABELS else "",
            }
            if "detail" in row and not blocked:
                payload["detail"] = row["detail"]
            if blocked:
                payload["outcome"] = "blocked"
            return payload
    elif kind == "tool_done":
        step_id, outcome = raw.get("step_id"), raw.get("outcome")
        if (
            type(step_id) is int
            and 1 <= step_id <= MAX_STEPS
            and isinstance(outcome, str)
            and outcome in _OUTCOMES
        ):
            return {
                "kind": kind,
                "step_id": step_id,
                "label": "Thinking",
                "outcome": outcome,
                "ok": outcome == "done",
            }
    return None


@dataclass(slots=True)
class StepTrace:
    """Validate browser operation events and keep an append-only bounded view for chat history."""

    rows: dict[int, StepRow] = field(default_factory=dict)

    def observe(self, raw: dict[str, object]) -> None:
        """Retain only supported metadata, never progress, audit arguments or results."""
        kind = raw.get("kind")
        if kind == "tool":
            status = "blocked" if raw.get("outcome") == "blocked" else "running"
            if row := _row(raw, status):
                self.rows.setdefault(row["step_id"], row)
        elif kind == "tool_done":
            step_id = raw.get("step_id")
            outcome = raw.get("outcome")
            if (
                type(step_id) is int
                and isinstance(outcome, str)
                and outcome in _OUTCOMES
                and (old := self.rows.get(step_id)) is not None
                and old["status"] == "running"
            ):
                old["status"] = outcome

    def saved(self) -> str:
        """Save confirmed outcomes and label unfinished attempts honestly."""
        if not self.rows:
            return ""
        return json.dumps(
            [
                {**row, "status": "unconfirmed"} if row["status"] == "running" else row
                for row in self.rows.values()
            ],
            ensure_ascii=False,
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
    result: list[StepRow] = []
    for raw in rows[:MAX_STEPS]:
        entry = obj(raw)
        status, action = entry.get("status"), entry.get("action")
        if not isinstance(status, str) or not isinstance(action, str) or status not in _OUTCOMES:
            continue
        # The database stores action classes, not operation identifiers.
        op = next((op for op, pair in _LABELS.items() if pair == (action, entry.get("label"))), "")
        if row := _row({**entry, "op": op}, status):
            result.append(row)
    return result
