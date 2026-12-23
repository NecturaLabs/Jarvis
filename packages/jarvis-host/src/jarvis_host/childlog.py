"""The log lines of the programs this process starts, from their standard error (ADR 0074).

A program writes each line as `contracts/logs.json` says, to a pipe that never makes it wait: a line
that does not fit is dropped and counted. This side checks every field, says itself which program it
was and logs the line as its own, so one process writes the files. `ChildLog` is this side, and
`speak` is the other for a program in Python; the Rust one is `cli-rs/log/src/lib.rs`.

What a sandboxed program says is text that a user's commands may have written. It gets the labels of
its request from here, never from itself, and may say so much and no more. Of its lines only the
events and fields that `sandboxed` in the contract names are kept, with a message from here: its own
messages and errors could be anything, so for those the log says where in the code they are.
"""

import contextlib
import errno
import fcntl
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Self, cast, override

from jarvis import contract, logfiles
from jarvis.logline import (
    CODE,
    EVENT,
    EVENTS,
    FIELD,
    LEVELS,
    LINE_BYTES,
    OUTCOMES,
    REQUEST,
    Value,
    code,
    event,
)
from jarvis.redact import redact, visible

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import TracebackType

log = logging.getLogger(__name__)

SAID: Final = contract.TEXTS["child_log"]
PIPE_BYTES = 256 * 1024  # what a program may be ahead of this process
MOST_LINES = 5000  # that one sandboxed program may say
MOST_BYTES = 4 * 1024 * 1024  # in all of them: about a hundredth of what the logs may take
_CHECKED: Final[dict[str, int]] = contract.LOGS["checked"]  # `host-rs/logs` checks its lines so
MOST_FIELDS: Final = _CHECKED["fields"]
TEXT_CHARS: Final = _CHECKED["msg_chars"]  # of a message, or of a line that is no JSON
EXC_CHARS: Final = _CHECKED["exc_chars"]
_AHEAD: Final = _CHECKED["looked_at_chars"]  # read past those, longer than any secret
# How far a program's clock may be off before its time is not believed.
CLOCK_S: Final = _CHECKED["clock_s"]
LONGEST_MODULE = 80
MOST_NUMBER = 2**53
END_S = 0.5  # for the last lines, once a program has ended
# A trusted program shares its standard error with these, which it starts itself.
_BESIDE: Final = {"jarvis-web": frozenset({"jarvis-reader"})}
_LABELS: Final = ("request", "session", "account", "channel", "source")
_CORE: Final = frozenset(
    {"ts", "level", "logger", "msg", "process", "pid", "thread", "exc", "event", *_LABELS}
)
_CONTROLS = re.compile(r"[^\S\n]|[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]")
_SANDBOXED: Final = frozenset(contract.LOGS["sandboxed"]["events"])
_THEIR_CODES: Final = frozenset(contract.LOGS["sandboxed"]["codes"])
_THEIR_NUMBERS: Final = frozenset(contract.LOGS["sandboxed"]["numbers"])
_THEIR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,47}|\d{1,4}(?:\.\d{1,4}){2}")
_THEIR_FILE = re.compile(r"[a-z-]{1,20}(?:/[a-z_]{1,20}){1,4}\.rs")  # where a Rust program failed
_OUR_CODE: Final = Path(logfiles.__file__).parents[1], Path(__file__).parents[1]
_PACE = logfiles.Pace(1000, 30.0)  # of an account: the journal drops everybody's past 10,000
# The lines of an error a sandboxed program may say: where it was and which kind, without messages.
_ERROR = re.compile(
    r"Traceback \(most recent call last\):|The above exception led to this one:"
    r"|(?P<where>  File \"[\w./@+-]{1,300}\", line \d{1,7}, in [\w.<>]{1,100})"
    r"|(?P<kind>[A-Z]\w{0,60}(?:Error|Exception|Exit|Interrupt|Timeout)(?: [A-Z0-9]{1,16})?)"
    r"(?::.*)?"
)
_LAUNCHER = re.compile(r"(bwrap|systemd-run|prlimit): .*|Failed to start transient .*")
_WHY: Final = {os.strerror(number): name for number, name in errno.errorcode.items()}


def _line(value: object) -> str:
    return _text(value, TEXT_CHARS).replace("\n", " ")


def _text(value: object, most: int) -> str:
    # Masked before it is cut: half a login has no shape that shows it. What comes much later is
    # left out first, so that a long line takes no time.
    return _CONTROLS.sub(" ", redact(visible(str(value)[: most + _AHEAD])))[:most]


def _error(text: str) -> str:
    """Return the lines of a sandboxed program's error that can hold nobody's words."""
    found = (_ERROR.fullmatch(line) for line in text[:EXC_CHARS].splitlines())
    return "\n".join(line["kind"] or line[0] for line in found if line is not None)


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
        self._launched = trusted  # its launcher said why it did not start, or it started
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
                SAID["left_out"],
                level=logging.WARNING,
                program=self._process,
                lines=self._left_out,
            )

    def _take(self, line: bytes) -> None:
        if not line.strip():
            return
        self._lines += 1
        self._bytes += len(line)
        if not self._trusted and (
            self._lines > MOST_LINES
            or self._bytes > MOST_BYTES
            or not _PACE.allows(self._labels.get("account", ""))
        ):
            self._left_out += 1
            return
        try:
            said = json.loads(line)
        except ValueError, RecursionError:
            said = None
        if isinstance(said, dict):
            self._launched = True
            self._log_line(*self._checked(cast("dict[str, Any]", said)))
            return
        text = _line(line.decode("utf-8", "replace").rstrip())
        kept: dict[str, Value] = {}
        if not self._trusted:
            found = None if self._launched else _LAUNCHER.fullmatch(text)
            if found is None:
                self._left_out += 1
                return
            self._launched = True
            kept = _of_the_launcher(found)
            text = "The sandbox was not started"
        self._log_line(
            logging.WARNING, time.time(), {"msg": text, "event": "program.output"}, kept, ""
        )

    def _checked(
        self, said: dict[str, Any]
    ) -> tuple[int, float, dict[str, object], dict[str, Value], str]:
        level = said.get("level")
        number = logging.getLevelNamesMapping()[level if level in LEVELS else "INFO"]
        name = said.get("event")
        exc = said.get("exc")
        exc = exc if isinstance(exc, str) else ""
        if self._trusted:
            entry: dict[str, object] = {"msg": _line(said.get("msg", "")), **_labels(said)}
            if isinstance(name, str) and EVENT.fullmatch(name):
                entry["event"] = name
            if (process := said.get("process")) in _BESIDE.get(self._process, ()):
                pid = said.get("pid")
                entry |= {"process": process, "pid": pid if isinstance(pid, int) else 0}
            exc = _text(exc, EXC_CHARS)
        else:
            number = min(number, logging.ERROR)
            entry = _of_the_sandbox(name)
            exc = _error(exc)
        for key in ("logger", "thread"):
            if isinstance(value := said.get(key), str) and (
                CODE.fullmatch(value) if self._trusted else key == "logger" and _is_ours(value)
            ):
                entry[key] = value
        kept: dict[str, Value] = {}
        for key, value in list(said.items())[: MOST_FIELDS + len(_CORE)]:
            if key in _CORE or value is None or not FIELD.fullmatch(key):
                continue
            if not self._trusted and not (
                value == self._process if key == "program" else _may_say(key, value)
            ):
                continue
            if key != "outcome" or value in OUTCOMES:
                kept[key] = code(value)
        return (
            number,
            _when(said.get("ts")),
            entry,
            dict(list(kept.items())[:MOST_FIELDS]),
            exc,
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


def _of_the_launcher(found: re.Match[str]) -> dict[str, Value]:
    """Return which launcher it was, and the system's error it ended with, if it is one."""
    reason = found[0].rpartition(": ")[2]
    return {
        "program": found[1] or "systemd-run",
        **({"error": _WHY[reason]} if reason in _WHY else {}),
    }


@lru_cache(maxsize=1024)
def _is_module(name: str) -> bool:
    """Say whether `name` is a module of Jarvis: nothing else can be told from words."""
    parts = name.split(".")
    if parts[0] not in {"jarvis", "jarvis_host"} or not all(part.isidentifier() for part in parts):
        return False
    return any(
        root.joinpath(*parts).with_suffix(".py").is_file()
        or root.joinpath(*parts, "__init__.py").is_file()
        for root in _OUR_CODE
    )


def _is_ours(name: str) -> bool:
    return len(name) <= LONGEST_MODULE and _is_module(name)


def _may_say(key: str, value: object) -> bool:
    """Say whether a sandboxed program may say `value` in the field `key`."""
    if isinstance(value, bool | int | float):
        return key in _THEIR_NUMBERS and abs(value) < MOST_NUMBER
    if key not in _THEIR_CODES or not isinstance(value, str):
        return False
    if (_THEIR_FILE if key == "file" else _THEIR_CODE).fullmatch(value) is None:
        return False
    return redact(value) == value  # a token has the look of a code, too


def _of_the_sandbox(name: object) -> dict[str, object]:
    """Return the event `name` with the contract's words for it, or that something was logged."""
    if isinstance(name, str) and name in _SANDBOXED:
        return {"event": name, "msg": EVENTS[name].partition(":")[0]}
    return {"msg": SAID["logged"]}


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
            os.write(self._fd, self._told(record))
        except BlockingIOError:
            self._dropped += 1
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - logging must never break the program
            self._dropped += 1
        else:
            self._dropped = 0

    def _told(self, record: logging.LogRecord) -> bytes:
        entry = json.loads(self.format(record))
        if "event" not in entry:
            entry["at_line"] = record.lineno
        if self._dropped:
            entry["dropped"] = self._dropped
        return fitted(entry)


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
