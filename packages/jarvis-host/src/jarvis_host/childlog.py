"""The log lines of the programs this process starts, from their standard error (ADR 0074).

A program writes each line as `contracts/logs.json` says, to a pipe that never makes it wait: a line
that does not fit is dropped and counted. This side checks every field, says itself which program it
was and logs the line as its own, so one process writes the files. `ChildLog` is this side, and
`speak` is the other for a program in Python; the Rust one is `host-rs/program/src/log.rs`.

What a sandboxed program says is text that a user's commands may have written. It gets the labels of
its request from here, never from itself, and may say so much and no more.
"""

import contextlib
import fcntl
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Self, cast, override

from jarvis import logfiles
from jarvis.logline import (
    CODE,
    EVENT,
    FIELD,
    LEVELS,
    LINE_BYTES,
    OUTCOMES,
    REQUEST,
    Value,
    code,
    event,
)
from jarvis.redact import redact

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import TracebackType

log = logging.getLogger(__name__)

PIPE_BYTES = 256 * 1024  # what a program may be ahead of this process
MOST_LINES = 5000  # that one sandboxed program may say
MOST_BYTES = 4 * 1024 * 1024  # in all of them: about a hundredth of what the logs may take
MOST_FIELDS = 24
TEXT_CHARS = 500  # of a message, or of a line that is no JSON
EXC_CHARS = 8000
CLOCK_S = 3600.0  # how far a program's clock may be off before its time is not believed
END_S = 0.5  # for the last lines, once a program has ended
_LABELS: Final = ("request", "session", "account", "channel", "source")
_CORE: Final = frozenset(
    {"ts", "level", "logger", "msg", "process", "pid", "thread", "exc", "event", *_LABELS}
)
_CONTROLS = re.compile(r"[^\S\n]|[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]")


def _text(value: object, most: int) -> str:
    return _CONTROLS.sub(" ", redact(str(value)[:most]))


class ChildLog:
    """The standard error of one program: give it to `Popen` as `stderr`, then say `started`."""

    def __init__(
        self, process: str, *, trusted: bool, labels: Mapping[str, str] | None = None
    ) -> None:
        """Log the lines of `process`; without `trusted` it labels nothing itself.

        `labels` are the request the program serves, when it serves one.
        """
        self._process = process
        self._trusted = trusted
        self._labels = dict(labels or {})
        self._log = logging.getLogger(f"program.{process}")
        self._pid = 0
        self._structured = False  # its first line of JSON came: what is before is its launcher's
        self._lines = 0
        self._bytes = 0
        self._left_out = 0
        self._read, self._write = os.pipe2(os.O_CLOEXEC)
        os.set_blocking(self._write, False)
        with contextlib.suppress(OSError):  # the user may not have so much
            fcntl.fcntl(self._write, fcntl.F_SETPIPE_SZ, PIPE_BYTES)
        self._reader = threading.Thread(
            target=self._listen, name=f"jarvis-log-{process}", daemon=True
        )

    def fileno(self) -> int:
        """Return the end the program writes to."""
        return self._write

    def started(self, pid: int) -> None:
        """Take the lines of the program that now runs as `pid`."""
        self._pid = pid
        self._let_go()
        self._reader.start()

    def _let_go(self) -> None:
        end, self._write = self._write, -1
        if end >= 0:
            os.close(end)

    def close(self) -> None:
        """Take the last lines of the program, which has ended, or never started."""
        self._let_go()
        if self._pid:
            self._reader.join(END_S)
        elif self._read >= 0:
            os.close(self._read)
            self._read = -1

    def __enter__(self) -> Self:
        """Return this log."""
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        """Take what is left."""
        self.close()

    def _listen(self) -> None:
        with os.fdopen(self._read, "rb", buffering=LINE_BYTES * 4) as lines:
            while line := lines.readline(LINE_BYTES * 4):
                try:
                    self._take(line)
                except Exception:  # ruff: ignore[catch-exception-or-base-exception] - a line never ends the log
                    self._left_out += 1
        if self._left_out:
            event(
                log,
                "logs.dropped",
                "Lines of a program were left out of the logs",
                level=logging.WARNING,
                program=self._process,
                lines=self._left_out,
            )

    def _take(self, line: bytes) -> None:
        if not line.strip():
            return
        self._lines += 1
        self._bytes += len(line)
        if not self._trusted and (self._lines > MOST_LINES or self._bytes > MOST_BYTES):
            self._left_out += 1
            return
        try:
            said = json.loads(line)
        except ValueError, RecursionError:
            said = None
        if isinstance(said, dict):
            self._structured = True
            self._log_line(*self._checked(cast("dict[str, Any]", said)))
        elif self._trusted or not self._structured:
            text = _text(line.decode("utf-8", "replace").rstrip(), TEXT_CHARS)
            self._log_line(
                logging.WARNING, time.time(), {"msg": text, "event": "program.output"}, {}, ""
            )
        else:
            self._left_out += 1

    def _checked(
        self, said: dict[str, Any]
    ) -> tuple[int, float, dict[str, object], dict[str, Value], str]:
        level = said.get("level")
        number = logging.getLevelNamesMapping()[level if level in LEVELS else "INFO"]
        entry: dict[str, object] = {"msg": _text(said.get("msg", ""), TEXT_CHARS)}
        name = said.get("event")
        if isinstance(name, str) and EVENT.fullmatch(name):
            entry["event"] = name
        for key in ("logger", "thread"):
            if isinstance(value := said.get(key), str) and CODE.fullmatch(value):
                entry[key] = value
        if self._trusted:
            entry |= _labels(said)
        kept: dict[str, Value] = {}
        for key, value in list(said.items())[: MOST_FIELDS + len(_CORE)]:
            if key in _CORE or value is None or not FIELD.fullmatch(key):
                continue
            if key != "outcome" or value in OUTCOMES:
                kept[key] = code(value)
        exc = said.get("exc")
        return (
            number,
            _when(said.get("ts")),
            entry,
            dict(list(kept.items())[:MOST_FIELDS]),
            _text(exc, EXC_CHARS) if isinstance(exc, str) else "",
        )

    def _log_line(
        self,
        level: int,
        created: float,
        entry: dict[str, object],
        kept: dict[str, Value],
        exc: str,
    ) -> None:
        if not self._log.isEnabledFor(level):
            return
        text = str(entry["msg"])
        record = logging.LogRecord(self._log.name, level, "", 0, "%s", (text,), None)
        record.created = created
        record.event = entry.get("event", "program.output")
        record.fields = kept
        record.line = {
            "ts": datetime.fromtimestamp(created).astimezone().isoformat(timespec="milliseconds"),
            "level": logging.getLevelName(level),
            "msg": text,
            "process": self._process,
            "pid": self._pid,
            **entry,
            **self._labels,
            **kept,
            **({"exc": exc} if exc else {}),
        }
        self._log.handle(record)


def _labels(said: dict[str, Any]) -> dict[str, str]:
    """Return the request a program says it logs for, as far as each part can be one."""
    return {
        key: value
        for key in _LABELS
        if isinstance(value := said.get(key), str)
        and (REQUEST if key == "request" else CODE).fullmatch(value)
    }


def _when(value: object) -> float:
    """Return a line's time, or now when it says none that can be."""
    now = time.time()
    with contextlib.suppress(ValueError, OverflowError, OSError):
        said = datetime.fromisoformat(str(value)).timestamp()
        if now - said < CLOCK_S:
            return min(
                said, now
            )  # one from tomorrow would begin tomorrow's file, and prune today's
    return now


class PipeHandler(logging.Handler):
    """Write each record as a line to the pipe another process reads, and never wait for it."""

    def __init__(self, process: str, fd: int) -> None:
        """Write to `fd` as `process`."""
        super().__init__()
        self._fd = fd
        self._dropped = 0
        self.setFormatter(logfiles.JsonFormatter(process))

    @override
    def emit(self, record: logging.LogRecord) -> None:
        """Write the record, or count it when the pipe is full."""
        try:
            entry = json.loads(self.format(record))
            if self._dropped:
                entry["dropped"] = self._dropped
            os.write(self._fd, fitted(entry))
        except BlockingIOError:
            self._dropped += 1
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - logging must never break the program
            self._dropped += 1
        else:
            self._dropped = 0


def fitted(entry: dict[str, Any]) -> bytes:
    """Return `entry` as a line no longer than a pipe takes whole; its longest text is cut."""
    line = json.dumps(entry).encode() + b"\n"
    for key in ("exc", "msg"):
        if len(line) <= LINE_BYTES:
            break
        if text := str(entry.get(key, "")):
            # The end of a traceback says what happened. JSON writes a character in 6 bytes at most.
            left = max(0, len(text) - (len(line) - LINE_BYTES)) if text.isascii() else 0
            entry = {**entry, key: text[-left:] if left else ""}
            line = json.dumps(entry).encode() + b"\n"
    return line


def speak(process: str) -> PipeHandler:
    """Send this process's log records to its standard error, for the `ChildLog` that reads it.

    The programs this one starts get an empty standard error, so none of them writes there.
    """
    own = fcntl.fcntl(2, fcntl.F_DUPFD_CLOEXEC, 3)
    nowhere = os.open(os.devnull, os.O_WRONLY | os.O_CLOEXEC)
    os.dup2(nowhere, 2)
    os.close(nowhere)
    handler = PipeHandler(process, own)
    logging.getLogger().addHandler(handler)
    return handler


def log_crashes() -> None:
    """Log an exception nothing caught, in any thread, where it would only be printed.

    A handler that fails would print the record with its arguments, which may hold words: it no
    longer does.
    """
    logging.raiseExceptions = False

    def told(
        kind: type[BaseException], exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        if exc is not None and not issubclass(kind, KeyboardInterrupt | SystemExit):
            log.critical(
                "An error nothing caught",
                exc_info=(kind, exc, tb),
                extra={"event": "program.crashed", "fields": {"error": kind.__name__}},
            )

    def shown(kind: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
        told(kind, exc, tb)
        if sys.stderr is not None and sys.stderr.isatty():  # a person at a terminal, no log
            sys.__excepthook__(kind, exc, tb)

    sys.excepthook = shown
    threading.excepthook = lambda args: told(args.exc_type, args.exc_value, args.exc_traceback)
