"""Append-only JSONL audit log of requests, tool calls, decisions and outcomes.

The log holds what was said (the owner's requests and, with PC audio on, other people's), so the
file is private (mode 0600 in a 0700 folder) and bounded: when it passes `max_bytes` it is moved to
`<name>.1` (the older ones to `.2` and on, up to `generations`, the oldest dropped) and started
again. What a write puts in a file is not in it: the agent records such arguments as a SHA-256 and
a length (`Operation.hashed`). Token-shaped secrets in any field (a key in a file Jarvis read) are
masked before the event is written or handed to a watcher (`jarvis.redact`). Recording never fails
the caller: an event that cannot be written goes to the service log instead, and so does one that
waits more than `lock_wait_s` for the log's lock (another process holding it). A stuck writer so
costs each event that wait once, never an endless one.
"""

import contextlib
import fcntl
import itertools
import json
import logging
import os
import stat
import threading
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from jarvis.jsonutil import obj
from jarvis.redact import redact_value

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from pathlib import Path

log = logging.getLogger(__name__)

MAX_BYTES = 5 * 1024 * 1024
GENERATIONS = 5  # older logs kept beside the current one
LOCK_WAIT_S = 2.0
_LOCK_POLL_S = 0.01
_PRIVATE = 0o600


def _line(entry: dict[str, object]) -> str:
    """Return one ASCII JSON line for `entry`, whatever its values are."""
    try:
        return json.dumps(entry, default=str, ensure_ascii=True) + "\n"
    except TypeError, ValueError:
        return json.dumps({k: repr(v) for k, v in entry.items()}, ensure_ascii=True) + "\n"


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
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
    for log in (path, *(path.with_name(f"{path.name}.{n}") for n in range(1, GENERATIONS + 1))):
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

    def __init__(
        self,
        path: Path | None,
        max_bytes: int = MAX_BYTES,
        *,
        tags: Mapping[str, str] | None = None,
        generations: int = GENERATIONS,
        lock_wait_s: float = LOCK_WAIT_S,
    ) -> None:
        """Log to `path`; with None, keep the events in `events` instead (tests).

        `tags` go on every event (`{"via": "chat"}`), over any field of the same name. A full log
        is kept as `generations` older files (at least one). A write waits `lock_wait_s` at most for
        the log's lock; after that the event goes to the service log.
        """
        super().__init__()
        self._path = path
        self._max_bytes = max_bytes
        self._generations = max(1, generations)
        self._lock_wait_s = lock_wait_s
        self._tags = dict(tags or {})
        self._lock = threading.Lock()
        self.events: list[dict[str, object]] = []
        self._watchers: list[Callable[[dict[str, object]], None]] = []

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
        """Append one event; a write failure is logged, never raised."""
        entry: dict[str, object] = {
            "ts": datetime.now(UTC).isoformat(),
            "event": event,
            **{name: redact_value(value) for name, value in fields.items()},
            **self._tags,
        }
        with self._lock:
            watchers = list(self._watchers)
            if self._path is None:
                self.events.append(entry)
            else:
                line = _line(entry)
                try:
                    self._append(self._path, line)
                except OSError:
                    log.exception("the audit log could not be written; event: %s", line.strip())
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
        in the meantime, so its size is checked again before the write. All the waiting for locks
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
                self._rotate(path)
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
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        while True:
            fd = os.open(path, flags, _PRIVATE)
            try:
                _lock_until(fd, path, deadline)
                status = os.fstat(fd)
            except BaseException:
                os.close(fd)
                raise
            if _is_current(path, status):
                if stat.S_IMODE(status.st_mode) != _PRIVATE:
                    os.fchmod(fd, _PRIVATE)
                return fd
            os.close(fd)  # rotated while waiting: the log is a new file now

    def _rotate(self, path: Path) -> None:
        """Move each older log one place on (`.1` to `.2`...), the oldest dropped, then the log."""
        older = [path.with_name(f"{path.name}.{n}") for n in range(1, self._generations + 1)]
        for target, source in itertools.pairwise(reversed(older)):
            with contextlib.suppress(FileNotFoundError):
                source.replace(target)
        path.replace(older[0])
