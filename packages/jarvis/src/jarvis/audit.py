"""Append-only JSONL audit log of requests, tool calls, decisions and outcomes.

The log holds what was said (the owner's requests and, with PC audio on, other people's), so the
file is private (mode 0600 in a 0700 folder) and bounded: when it passes `max_bytes` it is moved to
`<name>.1` (the older ones to `.2` and on, up to `generations`, the oldest dropped) and started
again. What a write puts in a file is not in it: the agent records such arguments as a SHA-256 and
a length (`Operation.hashed`). Token-shaped secrets in any field (a key in a file Jarvis read) are
masked before the event is written or handed to a watcher (`jarvis.redact`). With
`privacy.audit_text = "digest"` the words in an event (what was said, replied or asked of a tool)
are kept only as a length and a SHA-256, the way a file write is. An event older than
`privacy.keep_days` is deleted: the older logs lose it when the log is first used and each time
it rotates, and a current log whose first event is that old is moved aside first, so a window
following the log never sees it rewritten. Recording never fails the caller: an event that cannot
be written is named in the service log without what was said, and so is one that waits more than
`lock_wait_s` for the log's lock (another process holding it). A stuck writer so costs each event
that wait once, never an endless one.
"""

import contextlib
import hashlib
import itertools
import json
import logging
import os
import stat
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, BinaryIO, cast

from jarvis import contract, logfiles, steplog
from jarvis.files import write_atomic_bytes
from jarvis.jsonutil import obj
from jarvis.posixutil import (
    HAS_POSIX_PERMS,
    O_CLOEXEC,
    O_NOFOLLOW,
    O_NONBLOCK,
    fchmod_if_supported,
    flock_exclusive,
)
from jarvis.redact import named_plainly, redact_value

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from pathlib import Path

    from jarvis.config import PrivacyConfig

log = logging.getLogger(__name__)

_RULES = contract.AUDIT  # `cli-rs/local/src/auditlog.rs` writes the same log by them
_NO_NAME: str = _RULES["no_name"]
MAX_BYTES: int = _RULES["log_bytes"]
GENERATIONS: int = _RULES["older_logs"]  # kept beside the current one
LOCK_WAIT_S: float = _RULES["lock_wait_s"]
_LOCK_POLL_S = 0.01
_PRIVATE = 0o600
_LINES_LOOKED_AT: int = _RULES[
    "lines_looked_at"
]  # damaged lines skipped at the start of a log to find when it began
# The fields that hold words (what was said, replied, asked of a tool) rather than names and
# numbers: `digest_text` keeps them as a length and a SHA-256, and writes the others as they are.
TEXT_FIELDS: tuple[str, ...] = tuple(_RULES["text_fields"])
ARGS_FIELD: str = _RULES[
    "arguments_field"
]  # the arguments of a tool call: each string in them is words


def _line(entry: dict[str, object]) -> str:
    """Return one ASCII JSON line for `entry`, whatever its values are."""
    try:
        return json.dumps(entry, default=str, ensure_ascii=True) + "\n"
    except TypeError, ValueError:
        return json.dumps({k: repr(v) for k, v in entry.items()}, ensure_ascii=True) + "\n"


def _digest(text: str) -> dict[str, object]:
    return {"sha256": hashlib.sha256(text.encode()).hexdigest(), "chars": len(text)}


def _digested(value: object) -> object:
    """Return `value` with every string in it (also in a list or dict) as a length and SHA-256."""
    if isinstance(value, str):
        return _digest(value)
    if isinstance(value, list):
        return [_digested(item) for item in cast("list[object]", value)]
    if isinstance(value, dict):
        fields = cast("dict[str, object]", value)
        if fields.keys() == {"sha256", "chars"}:  # already a digest (`Operation.hashed`)
            return fields
        return {key: _digested(item) for key, item in fields.items()}
    return value


def digest_text(entry: dict[str, object]) -> dict[str, object]:
    """Return `entry` with its words kept only as a length and a SHA-256.

    A `text` becomes `text_sha256` and `chars` (as a tool result's already is), another words
    field `<name>_sha256` and `<name>_chars`; each string in a tool call's `args` becomes
    `{"sha256", "chars"}`. What the entry names (the event, the operation, the verdict) and
    its numbers stay.
    """
    kept: dict[str, object] = {}
    for name, value in entry.items():
        if name in TEXT_FIELDS and isinstance(value, str):
            digest = _digest(value)
            kept[f"{name}_sha256"] = digest["sha256"]
            kept["chars" if name == "text" else f"{name}_chars"] = digest["chars"]
        elif name == ARGS_FIELD:
            kept[name] = _digested(value)
        else:
            kept[name] = value
    return kept


def _written_at(line: bytes) -> datetime | None:
    """Return when the event on `line` was written, None when it cannot be read.

    Older terminal clients wrote it under another name, as text or in seconds since 1970.
    """
    try:
        event = obj(json.loads(line))
        said = event.get(_RULES["time"], event.get(_RULES["older_time"]))
        if isinstance(said, int | float) and not isinstance(said, bool):
            return datetime.fromtimestamp(said, UTC)
        when = datetime.fromisoformat(str(said))
    except ValueError, TypeError, RecursionError, OverflowError, OSError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _regular(path: Path) -> BinaryIO:
    """Open a log to read it, never through a link: a sandbox may write the folder it is in.

    Raises:
        PermissionError: it is no regular file. A link is another `OSError`.
    """
    file = os.fdopen(os.open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC), "rb")
    if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
        file.close()
        msg = f"{path.name} is no regular file"
        raise PermissionError(msg)
    return file


def _written_since(path: Path, cutoff: datetime) -> list[bytes]:
    """Return the lines of a log from `cutoff` on, and those whose time cannot be read."""
    with _regular(path) as file:
        lines = file.read().splitlines(keepends=True)
    return [line for line in lines if (when := _written_at(line)) is None or when >= cutoff]


def _first_written(path: Path) -> datetime | None:
    """Return when the first event whose time can be read in the log at `path` was written.

    None when there is none (the log is missing, empty or damaged). The log is in the order it
    was written, so this is also its oldest event.
    """
    try:
        with _regular(path) as handle:
            for _ in range(_LINES_LOOKED_AT):
                line = handle.readline()
                if not line:
                    return None
                if (when := _written_at(line)) is not None:
                    return when
    except OSError:
        return None
    return None


def _is_current(path: Path, status: os.stat_result) -> bool:
    """Whether the open file with `status` is still the one at `path`."""
    try:
        current = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return False
    return (current.st_dev, current.st_ino) == (status.st_dev, status.st_ino)


def _lock_until(fd: int, path: Path, deadline: float) -> None:
    """Take the exclusive lock on the open log, waiting until `deadline` (`time.monotonic`).

    Raises:
        TimeoutError: another process held the lock all that time.
    """
    while True:
        try:
            flock_exclusive(fd, nonblocking=True)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                msg = f"{path} stayed locked past the wait"
                raise TimeoutError(msg) from None
            time.sleep(_LOCK_POLL_S)
        else:
            return


def last_event(path: Path, event: str, **match: object) -> dict[str, Any] | None:
    """Return the newest event named `event` (with these field values) in the log at `path`.

    The older generations of a full log are read too. Nothing is raised: a missing or damaged
    log is no event.
    """
    for log in (path, *(path.with_name(f"{path.name}.{n}") for n in range(1, GENERATIONS + 2))):
        try:
            lines = log.read_bytes().splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            with contextlib.suppress(ValueError):
                row = obj(json.loads(line))
                if row.get("event") == event and all(row.get(k) == v for k, v in match.items()):
                    return row
    return None


class AuditLog:
    """One JSON object per line; each line has a UTC timestamp and an event name."""

    def __init__(  # ruff: ignore[too-many-parameters] - the log's own limits, set by name
        self,
        path: Path | None,
        max_bytes: int = MAX_BYTES,
        *,
        tags: Mapping[str, str] | None = None,
        generations: int = GENERATIONS,
        lock_wait_s: float = LOCK_WAIT_S,
        privacy: PrivacyConfig | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Log to `path`; with None, keep the events in `events` instead (tests).

        `tags` go on every event (`{"via": "chat"}`), over any field of the same name. A full log
        is kept as `generations` older files (at least one). A write waits `lock_wait_s` at most for
        the log's lock; after that the event goes to the service log. With `privacy`, events older
        than `privacy.keep_days` are deleted (`expire`, and at each rotation) and, when
        `privacy.audit_text` is "digest", the words in an event are kept as a length and a SHA-256
        (`digest_text`); without it, everything is kept in full. `clock` says what time it is,
        for the events' times and for what has expired.
        """
        super().__init__()
        self._path = path
        self._max_bytes = max_bytes
        self._generations = max(1, generations)
        self._lock_wait_s = lock_wait_s
        self._keep_days = privacy.keep_days if privacy else 0
        self._digest_words = privacy is not None and privacy.audit_text == "digest"
        self._clock = clock
        self._tags = dict(tags or {})
        self._lock = threading.Lock()
        self.events: list[dict[str, object]] = []
        self._watchers: list[Callable[[dict[str, object]], None]] = []

    @property
    def tags(self) -> Mapping[str, str]:
        """The tags on every event of this log: where its requests come from, and the session."""
        return self._tags

    @contextlib.contextmanager
    def watching(self, watcher: Callable[[dict[str, object]], None] | None) -> Generator[None]:
        """Pass `watcher` a copy of every event recorded until the block ends (None: nothing)."""
        if watcher is None:
            yield
            return
        with self._lock:
            self._watchers.append(watcher)
        try:
            yield
        finally:
            with self._lock:
                self._watchers.remove(watcher)

    def record(self, event: str, **fields: object) -> None:
        """Append one event; a write failure is logged, never raised.

        A watcher is given the event whole: it runs in this process and writes nothing down.
        """
        if isinstance(op := fields.get("op"), str) and op and not named_plainly(op):
            fields["op"] = _NO_NAME  # the model made it up, and may have hidden an address in it
        entry: dict[str, object] = {
            "ts": self._clock().isoformat(),
            "event": event,
            **{name: redact_value(value) for name, value in fields.items()},
            **self._tags,
        }
        if request := logfiles.current().get("request"):  # finds the request in the logs
            entry["request_id"] = request
        steplog.noted(event, fields)
        kept = digest_text(entry) if self._digest_words else entry
        with self._lock:
            watchers = list(self._watchers)
            if self._path is None:
                self.events.append(kept)
            else:
                line = _line(kept)
                try:
                    self._append(self._path, line)
                except OSError:
                    # The names may be made up: of an operation by the model, or all by an engine.
                    made_up = fields.get("by") == steplog.ENGINE
                    op = "" if event == "tool_denied" else f" {fields.get('op', '')}".rstrip()
                    what = "one of the engine's" if made_up else f"{event}{op}"
                    log.exception("the audit log could not be written; event: %s", what)
        for watcher in watchers:
            try:
                watcher(dict(entry))
            except Exception:  # a front end's fault never stops the log
                log.exception("an audit watcher failed on %s", event)

    def _append(self, path: Path, line: str) -> None:
        """Write `line` under an exclusive lock on the log, rotating it first when it is full.

        Other Jarvis processes write the same log, so the lock is `flock` on the open file: the
        size check, the rotation and the write happen while no other writer holds it. A writer
        that waited while the log was rotated finds its file is no longer the log and opens the
        new one, so a full log is rotated once and no event is lost. The new log may have filled
        in the meantime, so its size is checked again before the write. A full log that cannot
        be moved is written on. All the waiting for locks
        together is bounded by `lock_wait_s`; a log still locked then is an `OSError`
        (`TimeoutError`), like one that cannot be opened or written.
        """
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = line.encode("ascii")
        deadline = time.monotonic() + self._lock_wait_s
        fd = self._open_locked(path, deadline)
        try:
            # Checked again after each rotation: other writers may have filled the new log
            # between this one letting go of the old log and taking the new one.
            while (size := os.fstat(fd).st_size) and size + len(data) > self._max_bytes:
                try:
                    self._rotate(path)
                except OSError:
                    break  # an event in a log that is too large is better than none
                self._expire_generations(path)
                old, fd = fd, -1
                with contextlib.suppress(OSError):
                    os.close(old)  # releases the old log's lock once the new one is in place
                fd = self._open_locked(path, deadline)
            os.write(fd, data)
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)

    @staticmethod
    def _open_locked(path: Path, deadline: float) -> int:
        """Open the log, private, holding its lock (waited for until `deadline`).

        Retries while another writer replaces the log. A lock held to the deadline is a
        `TimeoutError`.
        """
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | O_NOFOLLOW | O_CLOEXEC
        flags |= O_NONBLOCK  # a pipe in the log's place fails at once
        while True:
            fd = os.open(path, flags, _PRIVATE)
            try:
                _lock_until(fd, path, deadline)
                status = os.fstat(fd)
            except BaseException:
                os.close(fd)
                raise
            if _is_current(path, status):
                if HAS_POSIX_PERMS and stat.S_IMODE(status.st_mode) != _PRIVATE:
                    fchmod_if_supported(fd, _PRIVATE)
                return fd
            os.close(fd)  # rotated while waiting: the log is a new file now

    def expire(self) -> None:
        """Delete the events older than `keep_days` (the log is kept for ever when that is 0).

        The older generations lose those events, and a current log whose first event is that
        old is rotated first, so it is never rewritten under a window that follows it. Nothing is
        raised: what cannot be read or written is logged and left.
        """
        path = self._path
        if path is None or not self._keep_days:
            return
        try:
            if not (path.parent.is_dir() and any(self._logs(path))):
                return
            fd = self._open_locked(path, time.monotonic() + self._lock_wait_s)
        except OSError:
            log.warning("old audit events could not be deleted: the log could not be opened")
            return
        try:
            cutoff = self._clock() - timedelta(days=self._keep_days)
            first = _first_written(path)
            if first is not None and first < cutoff:
                with contextlib.suppress(OSError):  # it stays where it is, and whole
                    self._rotate(path)
            self._expire_generations(path)
        finally:
            os.close(fd)

    def _logs(self, path: Path) -> Generator[Path]:
        """The log and its older generations that exist."""
        for log_file in (path, *self._older(path)):
            if log_file.exists():
                yield log_file

    def _older(self, path: Path) -> list[Path]:
        """The places of the older logs. The last is used only while the log is moved."""
        return [path.with_name(f"{path.name}.{n}") for n in range(1, self._generations + 2)]

    def _expire_generations(self, path: Path) -> None:
        """Delete the events older than `keep_days` from the generations beside the log.

        A generation whose first event is newer than that stays untouched; another loses its old
        events (events whose time cannot be read stay), and is deleted when none is left. A file
        that cannot be changed is logged and left.
        """
        if not self._keep_days:
            return
        cutoff = self._clock() - timedelta(days=self._keep_days)
        for older in self._older(path):
            first = _first_written(older)
            if first is None or first >= cutoff:
                continue
            try:
                kept = _written_since(older, cutoff)
                if kept:
                    write_atomic_bytes(older, b"".join(kept), _PRIVATE)
                else:
                    older.unlink(missing_ok=True)
            except OSError:
                log.warning("old audit events in %s could not be deleted", older, exc_info=True)

    def _rotate(self, path: Path) -> None:
        """Move each older log one place on (`.1` to `.2`...), then the log, and drop the oldest.

        Raises:
            OSError: one of them cannot be moved; all are put back.
        """
        places = [path, *self._older(path)]
        moves = list(itertools.pairwise(places))
        done: list[tuple[Path, Path]] = []
        try:
            for source, target in reversed(moves):
                if source == path or source.exists():
                    source.replace(target)
                done.append((source, target))
        except OSError:
            for source, target in reversed(done):
                with contextlib.suppress(OSError):
                    target.replace(source)
            raise
        with contextlib.suppress(OSError):
            places[-1].unlink(missing_ok=True)
