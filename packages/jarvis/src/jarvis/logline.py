"""What one line of the logs may hold: events, codes and numbers, never anybody's words.

The names are in `contracts/logs.json`, for Python and Rust alike. `event` logs something that
happened under a short, stable name. Its message is a constant of the code, and its fields are
numbers, booleans and codes: a value with a space in it is no code, so a sentence cannot get in.
`kind` and `trace` tell of an exception without its message, which often repeats what was asked.
"""

import errno
import logging
import math
import re
import time
import traceback
from typing import TYPE_CHECKING, Final, Protocol, override

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import TracebackType

    type ExcInfo = (
        tuple[type[BaseException], BaseException, TracebackType | None] | tuple[None, None, None]
    )

type Value = str | int | float | bool

EVENTS: Final[dict[str, str]] = contract.LOGS["events"]
LEVELS: Final[tuple[str, ...]] = tuple(contract.LOGS["levels"])
OUTCOMES: Final = frozenset(contract.LOGS["outcomes"])
HEADER: Final[str] = contract.LOGS["header"]
LINE_BYTES: Final[int] = contract.LOGS["line_bytes"]
TRACEBACK: Final[str] = contract.LOGS["traceback"]
REQUEST: Final = re.compile(contract.LOGS["patterns"]["request"])
EVENT: Final = re.compile(contract.LOGS["patterns"]["event"])
FIELD: Final = re.compile(contract.LOGS["patterns"]["field"])
CODE: Final = re.compile(contract.LOGS["patterns"]["code"])
NOT_A_CODE: Final = "not-a-code"  # in place of a value that could be somebody's words
_OURS: Final = frozenset({"jarvis", "jarvis_host", "program", "__main__"})
_CAUSES = 5  # how many exceptions behind one are told


class Wordless(Protocol):
    """An exception whose message holds nobody's words, so the logs may repeat it."""

    wordless: bool


def code(value: object) -> Value:
    """Return `value` as a line may hold it: a number, a boolean or a code."""
    if isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return round(value, 3) if math.isfinite(value) else NOT_A_CODE
    if isinstance(value, BaseException):
        value = type(value).__name__
    return value if isinstance(value, str) and CODE.fullmatch(value) else NOT_A_CODE


def event(
    log: logging.Logger, name: str, message: str, *, level: int = logging.INFO, **fields: object
) -> None:
    """Log the event `name` of the contract with `message`, a constant, and its `fields`.

    A field that is None is left out. `duration_ms`, `outcome` and `error` mean the same in every
    event, and `error` may be the exception.
    """
    if log.isEnabledFor(level):
        kept = {key: code(value) for key, value in fields.items() if value is not None}
        log.log(level, message, extra={"event": name, "fields": kept}, stacklevel=2)


def ms_since(began: float) -> int:
    """Return the whole milliseconds since `began`, a `time.perf_counter`."""
    return round((time.perf_counter() - began) * 1000)


def kind(exc: BaseException) -> str:
    """Return what `exc` is without its message: `ModelError`, `OSError ENOSPC`, `... 503`.

    An exception that says its message is `Wordless` keeps it.
    """
    name = type(exc).__name__
    if getattr(exc, "wordless", False) is True:
        return f"{name}: {exc}"
    if isinstance(exc, OSError) and exc.errno is not None:
        return f"{name} {errno.errorcode.get(exc.errno, exc.errno)}"
    status = getattr(getattr(exc, "response", None), "status_code", None)
    for number in (status, getattr(exc, "returncode", None)):
        if isinstance(number, int):
            return f"{name} {number}"
    return name


def trace(exc_info: ExcInfo) -> str:
    """Return the traceback of an exception and of what caused it, without their messages."""
    parts: list[str] = []
    exc = exc_info[1]
    while exc is not None and len(parts) < _CAUSES:
        frames = "".join(traceback.format_tb(exc.__traceback__))
        parts.append(f"{TRACEBACK}\n{frames}{kind(exc)}")
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return "\n\nThe above exception led to this one:\n\n".join(reversed(parts))


def ours(record: logging.LogRecord) -> bool:
    """Say whether Jarvis's own code logged the record, not a library."""
    return record.name.partition(".")[0] in _OURS


def message(record: logging.LogRecord) -> str:
    """Return the record's message, with each exception among its arguments told by `kind`.

    A library may log addresses, headers or page text, so of its messages only the constant is kept.
    """
    if not ours(record):
        return str(record.msg)
    args = record.args
    if isinstance(args, tuple) and any(isinstance(arg, BaseException) for arg in args):
        told = tuple(kind(arg) if isinstance(arg, BaseException) else arg for arg in args)
        return str(record.msg) % told
    return record.getMessage()


def fields(record: logging.LogRecord) -> Mapping[str, Value]:
    """Return the fields `event` gave the record, with its name first."""
    name = getattr(record, "event", None)
    kept = getattr(record, "fields", None)
    if not isinstance(name, str) or not isinstance(kept, dict):
        return {}
    return {"event": name, **kept}


class PlainFormatter(logging.Formatter):
    """Format a record for the journal: `LEVEL logger: message [event field=value]`."""

    def __init__(self) -> None:
        """Format every record alike."""
        super().__init__("%(levelname)s %(name)s: %(message)s")

    @override
    def format(self, record: logging.LogRecord) -> str:
        """Return the record's line, with its traceback below it."""
        line = f"{record.levelname} {record.name}: {message(record)}"
        if told := fields(record):
            line += f" [{' '.join(f'{name}={value}' for name, value in told.items())}]"
        if record.exc_info:
            line += "\n" + trace(record.exc_info)
        return below(line)


def below(text: str) -> str:
    """Return a record's `text` with every line after its first set in, so none looks like a record.

    The journal reads a line that begins with `<0>` as an emergency.
    """
    return text.replace("\n", "\n  ")
