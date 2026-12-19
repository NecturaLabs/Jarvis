"""Structured diagnostic logs: one JSON object a line, in dated folders, kept a few days (#126).

`LogFiles` is a `logging.Handler` that writes
`<logs>/<YYYY-MM-DD local>/<HH-MM-SS local>-<process>.jsonl` (folders 0700, files 0600). A file
rolls over into a new one at its size cap and when the local date changes; folders `keep_days` or
more days old are deleted when a process starts writing and at each rollover, never on a timer, so
nothing runs while Jarvis is idle. A record is written where the code logs it: no thread, no queue.

`request_labels` marks everything run inside one request with its id, channel and source, and
`label` adds the session once it is known; the labels are a context variable, so a log call deep in
a tool carries them without being passed anything. The audit log is the security record and is
unchanged; these files are for finding out why something happened.
"""

import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast, override

from pydantic import BaseModel, ConfigDict, Field

from jarvis.posixutil import O_CLOEXEC, O_NOFOLLOW
from jarvis.redact import redact, redact_value
from jarvis.secretfile import private_folder

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

MAX_MESSAGE_CHARS = 8000  # a longer message is cut; a traceback gets twice as much
DEFAULT_LIMIT = 500  # the most records `read` returns: the newest
_CUT = " [cut]"
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_-]+")
_SPAN = re.compile(r"\s*(\d+)\s*([smhd])\s*", re.IGNORECASE)
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
# What a log record carries of its own; any other attribute came from `extra=`.
_STANDARD = frozenset(
    {
        *logging.LogRecord("", 0, "", 0, "", None, None).__dict__,
        "message",
        "asctime",
        "taskName",
    }
)
_CORE = frozenset(
    {"ts", "level", "logger", "msg", "process", "pid", "thread", "exc", *("request", "session")}
    | {"channel", "source"}
)


class LoggingConfig(BaseModel):
    """What the diagnostic logs hold, how big a file grows and how many days of them are kept.

    This is `[logging]` in the config (here, not in `config.py`, to keep the settings with the code
    that reads them). `level` is the least severe record the files and the journal keep
    (`JARVIS_LOG_LEVEL` overrides it); a file rolls over at `max_file_mb`; `keep_days` date folders
    stay: today's and the ones before it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    level: Literal["debug", "info", "warning", "error"] = "info"
    max_file_mb: int = Field(default=10, ge=1, le=1000)
    keep_days: int = Field(default=3, ge=1, le=365)


_LABELS: ContextVar[dict[str, str] | None] = ContextVar("jarvis_log_labels", default=None)


@contextlib.contextmanager
def request_labels(*, channel: str, source: str, session: str = "") -> Generator[dict[str, str]]:
    """Label every log record made inside with a new request id, its channel and its source.

    `channel` is where the request came from (voice, chat, acp, ask) and `source` how it was given
    (mic, pc, typed, job). The session is added with `label` once the request's transcript is open.
    """
    labels = {"request": secrets.token_hex(4), "channel": channel, "source": source}
    if session:
        labels["session"] = session
    token = _LABELS.set(labels)
    try:
        yield labels
    finally:
        _LABELS.reset(token)


def label(**fields: str) -> None:
    """Add `fields` to the labels of the request being handled; outside one it does nothing."""
    labels = _LABELS.get()
    if labels is not None:
        labels.update({name: value for name, value in fields.items() if value})


def current() -> dict[str, str]:
    """Return a copy of the labels of the request being handled; empty outside one."""
    return dict(_LABELS.get() or {})


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + _CUT


def _local(created: float) -> datetime:
    return datetime.fromtimestamp(created).astimezone()


class JsonFormatter(logging.Formatter):
    """Format a record as one line of JSON with the fields the issue lists (#126)."""

    def __init__(self, process: str) -> None:
        """Format records as the log of `process`."""
        super().__init__()
        self._process = process

    @override
    def format(self, record: logging.LogRecord) -> str:
        """Return `record` as a JSON object; secrets are masked, long words are cut."""
        entry: dict[str, object] = {
            "ts": _local(record.created).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": _cut(redact(record.getMessage()), MAX_MESSAGE_CHARS),
            "process": self._process,
            "pid": record.process,
            "thread": record.threadName,
            **(_LABELS.get() or {}),
        }
        if record.exc_info:
            entry["exc"] = _cut(
                redact(self.formatException(record.exc_info)), 2 * MAX_MESSAGE_CHARS
            )
        for name, value in record.__dict__.items():
            if name not in _STANDARD:
                entry[f"x_{name}" if name in _CORE else name] = redact_value(value)
        return json.dumps(entry, ensure_ascii=False, default=str)


def _safe(process: str) -> str:
    return _SAFE_NAME.sub("-", process).strip("-") or "jarvis"


class LogFiles(logging.Handler):
    """Write each record as a JSON line to today's folder, rolling over by size and by date."""

    def __init__(self, root: Path, process: str, *, max_bytes: int, keep_days: int) -> None:
        """Log to files under `root`, named for `process`, of at most `max_bytes` each."""
        super().__init__()
        self._root = root
        self._name = _safe(process)
        self._max = max_bytes
        self._keep_days = keep_days
        self._fd: int | None = None
        self._day: date | None = None
        self._size = 0
        self._failed = False
        self.setFormatter(JsonFormatter(self._name))

    @override
    def emit(self, record: logging.LogRecord) -> None:
        """Write the record; a failing disk is said once on standard error and never raises."""
        try:
            data = (self.format(record) + "\n").encode("utf-8", "replace")
            self._write(record.created, data)
        except OSError as exc:
            self._close_file()
            if not self._failed:
                self._failed = True
                sys.stderr.write(f"jarvis: could not write the log files in {self._root}: {exc}\n")
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - logging must never break the program
            self.handleError(record)
        else:
            self._failed = False

    def _write(self, created: float, data: bytes) -> None:
        day = _local(created).date()
        # A record stamped before the day the file rolled to (another thread's) stays in it.
        newer = self._day is None or day > self._day
        full = self._size > 0 and self._size + len(data) > self._max
        if self._fd is None or newer or full:
            self._roll(created, day)
        fd = cast("int", self._fd)
        os.write(fd, data)
        self._size += len(data)

    def _roll(self, created: float, day: date) -> None:
        self._close_file()
        folder = self._root / day.isoformat()
        private_folder(self._root)
        private_folder(folder)
        stamp = _local(created).strftime("%H-%M-%S")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | O_CLOEXEC | O_NOFOLLOW
        # Two files begun in one second: the later one's name sorts after the first.
        for number in range(1000):
            name = f"{stamp}{f'.{number:03d}' if number else ''}-{self._name}.jsonl"
            try:
                self._fd = os.open(folder / name, flags, 0o600)
            except FileExistsError:
                continue
            break
        else:
            msg = f"no free file name in {folder}"
            raise OSError(msg)
        self._day, self._size = day, 0
        prune(self._root, self._keep_days, day)

    def _close_file(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    def reopen(self) -> None:
        """Let go of the open file, so the next record starts a new one (the logs were deleted)."""
        self.acquire()
        try:
            self._close_file()
            self._day = None
        finally:
            self.release()

    @property
    def folder(self) -> Path:
        """The folder that holds the date folders."""
        return self._root

    @override
    def close(self) -> None:
        """Close the open file."""
        self.acquire()
        try:
            self._close_file()
        finally:
            self.release()
        super().close()


def prune(root: Path, keep_days: int, today: date) -> list[str]:
    """Delete the date folders in `root` at least `keep_days` days before `today`; return them.

    `keep_days` folders stay: today's and the ones before it. Today's is never deleted. Anything
    else in `root`, and a link, is left alone.
    """
    gone: list[str] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return gone
    for entry in entries:
        if not _DAY.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            folder_day = date.fromisoformat(entry.name)
        except ValueError:
            continue
        if (today - folder_day).days >= keep_days:
            try:
                shutil.rmtree(entry)
            except OSError:
                continue
            gone.append(entry.name)
    return gone


_installed: LogFiles | None = None


def install(root: Path, process: str, *, level: int, max_bytes: int, keep_days: int) -> LogFiles:
    """Send the root logger's records at `level` and above to the files; replaces an earlier one."""
    global _installed  # ruff: ignore[global-statement] - one handler per process, swapped here
    uninstall()
    handler = LogFiles(root, process, max_bytes=max_bytes, keep_days=keep_days)
    handler.setLevel(level)
    logging.getLogger().addHandler(handler)
    _installed = handler
    return handler


def uninstall() -> None:
    """Take the files handler off the root logger and close it."""
    global _installed
    handler, _installed = _installed, None
    if handler is not None:
        logging.getLogger().removeHandler(handler)
        handler.close()


def reopen() -> None:
    """Make this process's open log file be left: after the logs were deleted, a new one starts."""
    if _installed is not None:
        _installed.reopen()


def parse_since(text: str) -> timedelta:
    """Return the span in `text`: a whole number and s, m, h or d (`90m`, `2h`, `1d`).

    Raises:
        ValueError: `text` is not a span; the message says what `--since` takes.
    """
    found = _SPAN.fullmatch(text)
    seconds = int(found.group(1)) * _UNITS[found.group(2).lower()] if found else 0
    if seconds <= 0:
        msg = f"--since takes a number and a unit, like 30m, 2h or 1d, not {text!r}"
        raise ValueError(msg)
    return timedelta(seconds=seconds)


def _records(path: Path) -> Generator[dict[str, Any]]:
    """Yield the records of one file; a line that is not one is skipped."""
    try:
        with path.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                with contextlib.suppress(ValueError):
                    parsed = json.loads(line)
                    if isinstance(parsed, dict) and "ts" in parsed and "msg" in parsed:
                        yield cast("dict[str, Any]", parsed)
    except OSError:
        return


def _entries(root: Path, first_day: date | None) -> Generator[dict[str, Any]]:
    try:
        days = sorted(p for p in root.iterdir() if _DAY.fullmatch(p.name) and not p.is_symlink())
    except OSError:
        return
    for folder in days:
        try:
            if first_day is not None and date.fromisoformat(folder.name) < first_day:
                continue
            files = sorted(p for p in folder.iterdir() if p.suffix == ".jsonl" and p.is_file())
        except OSError, ValueError:
            continue
        for path in files:
            yield from _records(path)


def _when(entry: dict[str, Any]) -> datetime:
    try:
        return datetime.fromisoformat(str(entry["ts"]))
    except ValueError:
        return datetime.fromtimestamp(0, UTC)


@dataclass(frozen=True, slots=True, kw_only=True)
class LogQuery:
    """The filters and result limit for one diagnostic log read."""

    since: timedelta | None = None
    level: int = logging.NOTSET
    request: str | None = None
    limit: int = DEFAULT_LIMIT


def read(
    root: Path, query: LogQuery = LogQuery(), *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Return the newest matching records of the files in `root`, oldest first.

    Only records matching the query's minimum level, time range and request ID are kept. A line that
    is not a record (a file cut by a full disk) is skipped.
    """
    levels = logging.getLevelNamesMapping()
    cutoff = (now or datetime.now().astimezone()) - query.since if query.since is not None else None
    kept: list[dict[str, Any]] = []
    for entry in _entries(root, cutoff.date() if cutoff is not None else None):
        if levels.get(str(entry.get("level")), logging.NOTSET) < query.level:
            continue
        if query.request is not None and entry.get("request") != query.request:
            continue
        if cutoff is not None and _when(entry) < cutoff:
            continue
        kept.append(entry)
    kept.sort(key=_when)
    return list(deque(kept, maxlen=query.limit)) if query.limit > 0 else kept


def _clean(text: str) -> str:
    return _CONTROLS.sub("\N{REPLACEMENT CHARACTER}", _ESCAPES.sub("", text))


def render(entry: dict[str, Any]) -> str:
    """Return a record as lines for a terminal: local time, level, logger, message, labels."""
    ts = str(entry.get("ts", ""))
    head = f"{ts[:10]} {ts[11:19]} {entry.get('level', '?')} {entry.get('logger', '?')}"
    labels = ""
    if entry.get("request"):
        route = "/".join(str(entry[k]) for k in ("channel", "source") if entry.get(k))
        labels = f" [request {entry['request']}{f' {route}' if route else ''}]"
    text = f"{head}: {entry.get('msg', '')}{labels}"
    if entry.get("exc"):
        text += "\n" + str(entry["exc"])
    return _clean(text).rstrip()
