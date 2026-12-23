"""Structured diagnostic logs: one JSON object a line, in dated folders, kept a week (#126).

`LogFiles` is a `logging.Handler` that writes
`<logs>/<YYYY-MM-DD local>/<HH-MM-SS local>-<process>.jsonl` (folders 0700, files 0600). A file
rolls over into a new one at its size cap and when the local date changes. Folders `keep_days` or
more days old, and the oldest files past the cap on all of them, are deleted when a process starts
writing and at each rollover, never on a timer, so nothing runs while Jarvis is idle. A record is
written where the code logs it: no thread, no queue.

What a line may hold is in `contracts/logs.json` and `jarvis.logline`: it is the same for every
program, and nobody's words are in it. A program that Jarvis starts writes its lines to its
standard error, and `jarvis_host.childlog` logs them in the process that started it.

`request_labels` marks everything run inside one request with its id, account, channel and source,
and `label` adds the session once it is known; the labels are a context variable, so a log call
deep in a tool carries them without being passed anything. A thread takes them along with
`carrying`. The audit log is the security record and is unchanged; these files are for finding out
why something happened.
"""

import collections
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import threading
import time
from contextvars import ContextVar
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, cast, override

from pydantic import BaseModel, ConfigDict, Field

from jarvis import contract
from jarvis.logline import REQUEST, fields, kind, message, ours, trace
from jarvis.posixutil import O_CLOEXEC, O_NOFOLLOW
from jarvis.redact import redact, redact_value
from jarvis.secretfile import private_folder

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from pathlib import Path

MAX_MESSAGE_CHARS = 8000  # a longer message is cut; a traceback gets twice as much
_CUT = " [cut]"
# What the files are named, how much of them there may be and what is said of them. `host-rs/logs`
# writes the same files from Rust.
FILES: Final[dict[str, Any]] = contract.LOGS["files"]
_SAID: Final = contract.TEXTS["log_files"]
DAY: Final = re.compile(FILES["day"])
# One account may fill this part of `max_total_mb` in a day, in one process.
SHARE: Final[int] = FILES["account_share"]
_PAST_THE_CAP: Final = (
    (FILES["over_full_times"], logging.CRITICAL + 1),
    (FILES["full_times"], logging.WARNING),
)
_SAFE_NAME: Final = re.compile(FILES["not_in_a_name"])
# What a log record carries of its own; any other attribute came from `extra=`.
_STANDARD = frozenset(
    {
        *logging.LogRecord("", 0, "", 0, "", None, None).__dict__,
        "message",
        "asctime",
        "taskName",
        "fields",  # of `logline.event`, which are told apart
    }
)
_CORE = frozenset(
    {"ts", "level", "logger", "msg", "process", "pid", "thread", "exc", *("request", "session")}
    | {"channel", "source", "account", "event"}
)


class LoggingConfig(BaseModel):
    """What the diagnostic logs hold, how big a file grows and how much of them is kept.

    This is `[logging]` in the config (here, not in `config.py`, to keep the settings with the code
    that reads them). `level` is the least severe record the files and the journal keep
    (`JARVIS_LOG_LEVEL` overrides it); a file rolls over at `max_file_mb`; `keep_days` date folders
    stay, today's and the ones before it, of which the oldest files go once all of them pass
    `max_total_mb`. Today's files are never deleted: past the cap they take warnings and errors
    only, and past twice the cap nothing.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    level: Literal["debug", "info", "warning", "error"] = "info"
    max_file_mb: int = Field(default=10, ge=1, le=1000)
    keep_days: int = Field(default=7, ge=1, le=365)
    max_total_mb: int = Field(default=500, ge=10, le=100_000)


class Pace:
    """How much something may log: `most` lines in `seconds`, for each key by itself."""

    def __init__(self, most: int, seconds: float) -> None:
        """Begin with nothing logged."""
        self._most = most
        self._seconds = seconds
        self._lock = threading.Lock()
        self._began = 0.0
        self._lines: collections.Counter[str] = collections.Counter()

    def allows(self, key: str = "") -> bool:
        """Count one more line, and say whether it may be logged."""
        with self._lock:
            now = time.monotonic()
            if now - self._began >= self._seconds:
                self._began = now
                self._lines.clear()
            self._lines[key] += 1
            return self._lines[key] <= self._most


_LABELS: ContextVar[dict[str, str] | None] = ContextVar("jarvis_log_labels", default=None)


def new_request() -> str:
    """Return a new request id."""
    return secrets.token_hex(4)


def known_request(text: str) -> str:
    """Return `text` when it is a request id another program made, else ""."""
    return text if REQUEST.fullmatch(text) else ""


@contextlib.contextmanager
def request_labels(
    *, channel: str, source: str, session: str = "", request: str = "", account: str = ""
) -> Generator[dict[str, str]]:
    """Label every log record made inside with a request id, its channel and its source.

    `channel` is where the request came from (voice, chat, web, acp, ask) and `source` how it was
    given (mic, pc, typed, job). The id is `request` when it is one (the page made it), else that of
    the request this one is part of, else a new one. The session is added with `label` once the
    request's transcript is open.
    """
    outer = _LABELS.get() or {}
    known = known_request(request) or outer.get("request") or new_request()
    labels = {"request": known, "channel": channel, "source": source}
    more = {"session": session, "account": account or outer.get("account", "")}
    labels |= {name: value for name, value in more.items() if value}
    token = _LABELS.set(labels)
    try:
        yield labels
    finally:
        _LABELS.reset(token)


def carrying[**P, R](run: Callable[P, R]) -> Callable[P, R]:
    """Return `run` for another thread, with the labels of the request being handled here."""
    labels = _LABELS.get()

    def carried(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _LABELS.set(labels)
        try:
            return run(*args, **kwargs)
        finally:
            _LABELS.reset(token)

    return carried


def label(**labels: str) -> None:
    """Add `labels` to those of the request being handled; outside one it does nothing."""
    known = _LABELS.get()
    if known is not None:
        known.update({name: value for name, value in labels.items() if value})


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
        """Return `record` as a JSON object; secrets are masked, long words are cut.

        A record with a `line` is another program's, checked already, and is that line.
        """
        if (line := getattr(record, "line", None)) is not None:
            return json.dumps(line, ensure_ascii=False)
        entry: dict[str, object] = {
            "ts": _local(record.created).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": _cut(redact(message(record)), MAX_MESSAGE_CHARS),
            "process": self._process,
            "pid": record.process,
            "thread": record.threadName,
            **(_LABELS.get() or {}),
        }
        for name, value in fields(record).items():
            entry[name if name == "event" or name not in _CORE else f"x_{name}"] = value
        if record.exc_info:
            entry["exc"] = _cut(redact(trace(record.exc_info)), 2 * MAX_MESSAGE_CHARS)
        # What a library adds may be anything, such as an address.
        for name, value in record.__dict__.items() if ours(record) else ():
            if name not in _STANDARD and name != "event":
                entry[f"x_{name}" if name in _CORE else name] = redact_value(value)
        return json.dumps(entry, ensure_ascii=False, default=str)


def _whose(labels: Mapping[str, object]) -> str:
    named = (labels.get("process"), labels.get("channel"))
    return str(labels.get("account") or "/".join(str(name or "") for name in named))


def _safe(process: str) -> str:
    return _SAFE_NAME.sub("-", process).strip("-") or FILES["no_name"]


class LogFiles(logging.Handler):
    """Write each record as a JSON line to today's folder, rolling over by size and by date."""

    def __init__(
        self, root: Path, process: str, *, max_bytes: int, keep_days: int, max_total: int = 0
    ) -> None:
        """Log to files under `root`, named for `process`, of at most `max_bytes` each.

        All the files of all processes take `max_total` bytes at most (0: no limit).
        """
        super().__init__()
        self._root = root
        self._name = _safe(process)
        self._max = max_bytes
        self._keep_days = keep_days
        self._max_total = max_total
        self._least = logging.NOTSET  # what is still written once the files passed `max_total`
        self._fd: int | None = None
        self._day: date | None = None
        self._size = 0
        self._shares: dict[str, int] = {}  # the bytes each account's requests wrote today
        self._filled: set[str] = set()  # those whose share is full
        self._failed = False
        self.setFormatter(JsonFormatter(self._name))

    @override
    def emit(self, record: logging.LogRecord) -> None:
        """Write the record; a failing disk is said once on standard error and never raises."""
        try:
            data = self.format(record)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - logging must never break the program
            sys.stderr.write(f"jarvis: a record of {record.name} was not logged: {kind(exc)}\n")
        else:
            labels = getattr(record, "line", None) or _LABELS.get() or {}
            whose = _whose(labels) if "request" in labels else None
            self._put(record.created, record.levelno, data, whose)

    def _put(self, created: float, level: int, line: str, whose: str | None) -> None:
        try:
            self._write(created, level, (line + "\n").encode("utf-8", "replace"), whose)
        except OSError as exc:
            self._close_file()
            if not self._failed:
                self._failed = True
                sys.stderr.write(_SAID["not_written"].format(folder=self._root, error=exc) + "\n")
        else:
            self._failed = False

    def _write(self, created: float, level: int, data: bytes, whose: str | None) -> None:
        day = _local(created).date()
        # A record stamped before the day the file rolled to (another thread's) stays in it, and in
        # the next one of that day: the day only goes forward.
        newer = self._day is None or day > self._day
        if self._day is not None and not newer:
            day = self._day
        full = self._size > 0 and self._size + len(data) > self._max
        if self._fd is None or newer or full:
            self._roll(created, day)
        if level < self._least or (whose is not None and not self._fits(whose, level, len(data))):
            return
        fd = cast("int", self._fd)
        os.write(fd, data)
        self._size += len(data)

    def _fits(self, whose: str, level: int, size: int) -> bool:
        """Say whether the requests of `whose` account may write `size` more bytes today.

        Requests that name none, as before a sign-in, share one per program and channel. Past its
        share an account's requests write only warnings and errors, and past twice the share
        nothing: nobody can push the records of others out of the files.
        """
        if not self._max_total:
            return True
        share = self._max_total // SHARE
        written = self._shares.get(whose, 0) + size
        if written > share and whose not in self._filled:
            self._filled.add(whose)
            self._say_full(_SAID["account_full"], whose)
        if written > (2 * share if level >= logging.WARNING else share):
            return False
        self._shares[whose] = written
        return True

    def _roll(self, created: float, day: date) -> None:
        self._close_file()
        if day != self._day:
            self._shares.clear()
            self._filled.clear()
        folder = self._root / day.isoformat()
        private_folder(self._root)
        private_folder(folder)
        stamp = _local(created).strftime("%H-%M-%S")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | O_CLOEXEC | O_NOFOLLOW
        # Two files begun in one second: the later one's name sorts after the first.
        for number in range(FILES["most_in_a_second"]):
            name = f"{stamp}{f'.{number:03d}' if number else ''}-{self._name}{FILES['ending']}"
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
        self._keep_within(day)

    def _keep_within(self, day: date) -> None:
        """Delete the oldest files past the cap; today's stay, and take less once they are past it.

        A line of its own says so, once a file.
        """
        if not self._max_total:
            return
        total = shrink(self._root, self._max_total, day)
        self._least = next(
            (level for times, level in _PAST_THE_CAP if total >= times * self._max_total),
            logging.NOTSET,
        )
        if self._least:
            self._say_full(_SAID["day_full"])

    def _say_full(self, words: str, whose: str = "") -> None:
        said = {
            "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "level": "WARNING",
            "logger": __name__,
            "msg": words,
            "process": self._name,
            "pid": os.getpid(),
            "event": "logs.full",
            **({"account": whose} if whose and "/" not in whose else {}),
        }
        os.write(cast("int", self._fd), json.dumps(said).encode() + b"\n")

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

    `keep_days` folders stay: today's and the ones before it; none with 0. Anything
    else in `root`, and a link, is left alone.
    """
    gone: list[str] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return gone
    for entry in entries:
        if not DAY.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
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


def shrink(root: Path, most: int, today: date) -> int:
    """Delete the oldest files of the date folders in `root` until all take `most` bytes or less.

    Today's are never deleted, and a link is left alone. Return the bytes that are left.
    """
    files: list[tuple[str, Path, int]] = []
    with contextlib.suppress(OSError):
        for folder in sorted(root.iterdir()):
            if not DAY.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
                continue
            with contextlib.suppress(OSError):
                files += [
                    (folder.name, path, path.lstat().st_size) for path in sorted(folder.iterdir())
                ]
    total = sum(size for _, _, size in files)
    for day, path, size in files:
        if total <= most or day == today.isoformat():
            break
        with contextlib.suppress(OSError):
            path.unlink()
            total -= size
            path.parent.rmdir()  # once it is empty
    return total


_installed: LogFiles | None = None


def install(  # ruff: ignore[too-many-parameters] - the settings, by name
    root: Path, process: str, *, level: int, max_bytes: int, keep_days: int, max_total: int = 0
) -> LogFiles:
    """Send the root logger's records at `level` and above to the files; replaces an earlier one."""
    global _installed  # ruff: ignore[global-statement] - one handler per process, swapped here
    uninstall()
    handler = LogFiles(root, process, max_bytes=max_bytes, keep_days=keep_days, max_total=max_total)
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


def installed() -> LogFiles | None:
    """Return the handler that writes this process's log files, None when it keeps none."""
    return _installed


def reopen() -> None:
    """Make this process's open log file be left: after the logs were deleted, a new one starts."""
    if _installed is not None:
        _installed.reopen()
