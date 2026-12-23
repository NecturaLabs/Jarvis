"""Read the diagnostic logs that `jarvis.logfiles` writes: filtered, rendered, and as they grow."""

import contextlib
import json
import logging
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis.bounds import DEFAULT_LOG_RECORDS
from jarvis.logfiles import DAY, FILES
from jarvis.logline import below

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from pathlib import Path

_SPAN = re.compile(r"\s*(\d+)\s*([smhd])\s*", re.IGNORECASE)
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
_TAIL_BYTES = 1 << 18  # longer than any line
FOLLOW_S = 0.5  # how often the files are looked at while someone follows them
# What a rendered line says in its own place; every other key is shown as `key=value`.
_SHOWN: Final = frozenset(
    {"ts", "level", "logger", "msg", "event", "process", "pid", "thread", "exc"}
    | {"request", "session", "account", "channel", "source"}
)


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


def _records(path: Path, begin: int = 0) -> Generator[tuple[dict[str, Any], int]]:
    """Yield the records of one file from byte `begin`, each with where the next line starts.

    A line that is no record is skipped, and one without its end yet is not read.
    """
    with contextlib.suppress(OSError), path.open("rb") as lines:
        lines.seek(begin)
        for line in lines:
            if not line.endswith(b"\n"):
                return
            begin += len(line)
            with contextlib.suppress(ValueError):
                parsed = json.loads(line.decode("utf-8", "replace"))
                if isinstance(parsed, dict) and "ts" in parsed and "msg" in parsed:
                    yield cast("dict[str, Any]", parsed), begin


def _files(root: Path, first_day: date | None) -> Generator[Path]:
    """Yield the files of the date folders from `first_day` on, oldest first."""
    try:
        days = sorted(p for p in root.iterdir() if DAY.fullmatch(p.name) and not p.is_symlink())
    except OSError:
        return
    for folder in days:
        with contextlib.suppress(OSError, ValueError):
            if first_day is None or date.fromisoformat(folder.name) >= first_day:
                yield from sorted(
                    p for p in folder.iterdir() if p.suffix == FILES["ending"] and p.is_file()
                )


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
    request: str | None = None  # an id, or the start of one
    account: str | None = None
    process: str | None = None
    limit: int = DEFAULT_LOG_RECORDS

    def takes(self, entry: dict[str, Any]) -> bool:
        """Say whether a record passes every filter but the time."""
        return (
            logging.getLevelNamesMapping().get(str(entry.get("level")), logging.NOTSET)
            >= self.level
            and (self.request is None or str(entry.get("request", "")).startswith(self.request))
            and (self.account is None or entry.get("account") == self.account)
            and (self.process is None or entry.get("process") == self.process)
        )


def read(
    root: Path,
    query: LogQuery = LogQuery(),
    *,
    now: datetime | None = None,
    until: Mapping[Path, int] | None = None,
) -> list[dict[str, Any]]:
    """Return the newest records of the files in `root` that pass the query, oldest first.

    With `until`, each file is read as far as it says, and one it does not name not at all. A line
    that is not a record (a file cut by a full disk) is skipped.
    """
    cutoff = (now or datetime.now().astimezone()) - query.since if query.since is not None else None
    kept = [
        entry
        for path in _files(root, cutoff.date() if cutoff is not None else None)
        for entry, end in _records(path)
        if (until is None or end <= until.get(path, 0))
        and query.takes(entry)
        and (cutoff is None or _when(entry) >= cutoff)
    ]
    kept.sort(key=_when)
    return list(deque(kept, maxlen=query.limit)) if query.limit > 0 else kept


def follow(
    root: Path,
    query: LogQuery = LogQuery(),
    *,
    wait: Callable[[float], None] = time.sleep,
) -> Generator[dict[str, Any]]:
    """Yield the records `read` returns, then each new one as it is written, until it is closed."""
    seen = {path: _whole(path) for path in _files(root, None)}
    yield from read(root, query, until=seen)  # what comes meanwhile is new below
    while True:
        new: list[dict[str, Any]] = []
        for path in _files(root, _yesterday()):
            for entry, end in _records(path, seen.setdefault(path, 0)):
                seen[path] = end
                if query.takes(entry):
                    new.append(entry)
        yield from sorted(new, key=_when)
        wait(FOLLOW_S)


def _whole(path: Path) -> int:
    """Return where the last whole line of a file ends: another may be half written by now."""
    try:
        with path.open("rb") as file:
            size = file.seek(0, os.SEEK_END)
            begin = file.seek(max(0, size - _TAIL_BYTES))
            return begin + file.read(size - begin).rfind(b"\n") + 1
    except OSError:  # deleted meanwhile
        return 0


def _yesterday() -> date:
    """Return the day before today: a program may go on in its file for a moment past midnight."""
    return datetime.now().astimezone().date() - timedelta(days=1)


def _clean(text: str) -> str:
    return _CONTROLS.sub("\N{REPLACEMENT CHARACTER}", _ESCAPES.sub("", text))


def render(entry: dict[str, Any]) -> str:
    """Return a record as lines for a terminal: time, level, where, what, its fields and labels."""
    ts = str(entry.get("ts", ""))
    where = entry.get("event") or entry.get("logger") or "?"
    text = f"{ts[:10]} {ts[11:19]} {entry.get('level', '?')} {where}: {entry.get('msg', '')}"
    if told := " ".join(f"{key}={value}" for key, value in entry.items() if key not in _SHOWN):
        text += f" ({told})"
    if entry.get("request"):
        route = "/".join(str(entry[k]) for k in ("channel", "source") if entry.get(k))
        named = (entry.get("process"), "request", entry["request"], route, entry.get("account"))
        text += f" [{' '.join(str(part) for part in named if part)}]"
    elif entry.get("process"):
        text += f" [{entry['process']}]"
    if entry.get("exc"):
        text += "\n" + str(entry["exc"])
    return below(_clean(text).rstrip())
