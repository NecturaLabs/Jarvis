"""The cap on side-effecting actions: at most `limit` in any `window_s`, whatever asked for them.

The voice service, the chat window and `jarvisctl -p` each run their own agent, so the count lives
in one private file in the state folder (`actions.json`, mode 0600 in a 0700 folder, opened without
following a link and locked while it is read and written). The lock is waited for `lock_wait_s` at
most, and the clock is read once it is held, so a place is dated when it was taken, not when the
wait began. When that file cannot be used (it is locked too long, or cannot be opened or written),
each process still keeps its own count, so the cap never lifts. A damaged file counts as empty and
is written again. The new count is written over the old one before the file is cut to its
length, so a write that fails leaves the old count. The times are wall-clock seconds, the only
clock the processes share; one later than now (the clock was set back) counts as now, so it holds
for one window and no longer.
"""

import contextlib
import json
import logging
import os
import stat
import threading
import time
from typing import TYPE_CHECKING, cast

from jarvis import contract
from jarvis.jsonutil import obj
from jarvis.posixutil import (
    HAS_POSIX_PERMS,
    O_CLOEXEC,
    O_NOFOLLOW,
    fchmod_if_supported,
    flock_exclusive,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

log = logging.getLogger(__name__)

MAX_ACTIONS = 30
WINDOW_S = 60.0
LOCK_WAIT_S = 2.0
_LOCK_POLL_S = 0.01
_PRIVATE = 0o600
_MAX_BYTES = 1 << 20


class ActionRate:
    """Counts the side-effecting actions taken in the last `window_s` seconds."""

    def __init__(
        self,
        path: Path | None,
        *,
        limit: int = MAX_ACTIONS,
        window_s: float = WINDOW_S,
        clock: Callable[[], float] = time.time,
        lock_wait_s: float = LOCK_WAIT_S,
    ) -> None:
        """Share the count through `path`; with None, count for this process only."""
        super().__init__()
        self._path = path
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        self._lock_wait_s = lock_wait_s
        self._lock = threading.Lock()
        self._own: list[float] = []

    def full(self) -> bool:
        """Return whether the window has no room for one more action; count nothing."""
        return not self._count(take=False)

    def take(self) -> bool:
        """Count one more action now if the window has room; return whether it had."""
        return self._count(take=True)

    def span(self) -> str:
        """Return the window as it is said: "10 minutes", "45 seconds"."""
        minute = 60
        whole = self.window_s >= minute
        count = round(self.window_s / minute) if whole else round(self.window_s)
        return f"{count} {'minute' if whole else 'second'}{'' if count == 1 else 's'}"

    def refusal(self) -> str:
        """Return what the model reads of an action that had no place in the window."""
        return contract.GATE["refused"]["limit"]["text"].format(limit=self.limit, span=self.span())

    def _count(self, *, take: bool) -> bool:
        """Return whether the window has room, and with `take` count one action in it."""
        with self._lock:
            now = self._clock()
            self._own = self._recent(self._own, now)
            # Both counts must allow it: the shared one may have been emptied or damaged.
            own = len(self._own) < self.limit
            allowed = own
            if self._path is not None:
                try:
                    shared, now = self._shared(self._path, take=take and own)
                    allowed = shared and own
                except OSError as exc:
                    log.warning(
                        "the action count in %s could not be used: %s", self._path.name, exc
                    )
                    now = self._clock()  # after the wait, which may have run its whole length
            if allowed and take:
                self._own.append(now)
            return allowed

    def _recent(self, times: Iterable[float], now: float) -> list[float]:
        """Return the times still inside the window, a time later than now taken as now."""
        return [moment for t in times if now - (moment := min(t, now)) < self.window_s]

    def _shared(self, path: Path, *, take: bool) -> tuple[bool, float]:
        """Return whether the shared file's window has room and the time it was judged at.

        With `take` one place is counted in it. The clock is read once the lock is won, not before
        the wait: a wait of up to `lock_wait_s` would otherwise date the place that much early.

        Raises:
            OSError: the file cannot be opened, is a link or not a regular file, stays locked
                longer than `lock_wait_s` (`TimeoutError`), or the write fails.
        """
        if not take and not os.path.lexists(path):
            return True, self._clock()  # nobody counted yet, and a look leaves no file
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | O_NOFOLLOW | O_CLOEXEC
        fd = os.open(path, flags, _PRIVATE)
        try:
            self._lock_file(fd, path)
            status = os.fstat(fd)
            if not stat.S_ISREG(status.st_mode):
                msg = f"{path} is not a regular file"
                raise OSError(msg)
            if HAS_POSIX_PERMS and stat.S_IMODE(status.st_mode) != _PRIVATE:
                fchmod_if_supported(fd, _PRIVATE)
            now = self._clock()
            read = self._read(fd, path)
            taken = self._recent(read or [], now)
            allowed = len(taken) < self.limit
            if allowed and take:
                taken.append(now)
            if taken != read:  # a place taken, times aged out or set back to now, or damage
                _overwrite(fd, taken)
            return allowed, now
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)

    def _lock_file(self, fd: int, path: Path) -> None:
        """Lock the open file for this process, waiting `lock_wait_s` at most.

        Raises:
            TimeoutError: another process held the lock all that time.
        """
        deadline = time.monotonic() + self._lock_wait_s
        while True:
            try:
                flock_exclusive(fd, nonblocking=True)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    msg = f"{path} stayed locked for {self._lock_wait_s} s"
                    raise TimeoutError(msg) from None
                time.sleep(_LOCK_POLL_S)
            else:
                return

    @staticmethod
    def _read(fd: int, path: Path) -> list[float] | None:
        """Return the times in the shared file, [] for none; None when it is damaged."""
        if os.fstat(fd).st_size > _MAX_BYTES:  # no count is that long, and it may not fit in memory
            log.warning("the action count in %s was too large; it starts again", path.name)
            return None
        raw = b""
        while len(raw) <= _MAX_BYTES and (chunk := os.read(fd, 65536)):
            raw += chunk
        if not raw:
            return []
        try:
            taken = obj(json.loads(raw)).get("taken")
            values = cast("list[object]", taken) if isinstance(taken, list) else None
            times = (
                None
                if values is None
                else [
                    float(t)
                    for t in values
                    if isinstance(t, int | float) and not isinstance(t, bool)
                ]
            )
        except ValueError, OverflowError, RecursionError:
            times = None
        if times is None:
            log.warning("the action count in %s was damaged; it starts again", path.name)
        return times


def _overwrite(fd: int, taken: list[float]) -> None:
    """Write the count over the file from its start, then cut the file to that length.

    A write that fails part way leaves the old count, or old bytes behind new ones (damaged: the
    next reader starts again), never an empty file the other processes take for no actions.
    """
    data = json.dumps({"taken": taken}).encode("ascii")
    os.lseek(fd, 0, os.SEEK_SET)
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]
    os.ftruncate(fd, len(data))
