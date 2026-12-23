"""What a request heard in PC audio opened, which is all such a request may change or stop.

Under the owner's grant the people in a call may open programs (`open_app`); they may move,
focus, float or close a window, or stop a program, only when one of their own requests opened it
(#81, ADR 0031). The record lives as long as the voice service, and only `open_app` adds to it.

Each entry is an identity, not a label: Hyprland reuses window addresses and the kernel reuses
PIDs, so a window is known by its address, stable id, class and PID, and a program by its PID and
start time. A PID that was already running before the program was asked to open (a
single-instance program that only showed a new window) is not the call's to stop.

A window of the program that shows after the start need not be the call's: the owner may open the
same program in that moment. So the program is started with a mark of its own in its environment,
which all that it starts has too, and only a window of a process with that mark is the call's
(`carries`).
"""

import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

PROC = Path("/proc")
MARK: Final[str] = contract.DESKTOP["mark"]
STAT_START = 19  # the start time's place among the fields after the command name in /proc/PID/stat


@dataclass(frozen=True, slots=True)
class WindowId:
    """What tells one window apart from a later one at the same address."""

    address: str
    stable: str  # Hyprland's stable id, "" when it gave none
    klass: str
    pid: int


def process_start(pid: int, proc: Path = PROC) -> int | None:
    """Return when `pid` started, in clock ticks since boot (as /proc says); None once gone."""
    try:
        stat = (proc / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields = stat.rpartition(")")[2].split()
    try:
        return int(fields[STAT_START])
    except IndexError, ValueError:
        return None


def carries(pid: int, mark: str, proc: Path = PROC) -> bool:
    """Whether `pid` was started with `mark` in its environment. Not known counts as no."""
    try:
        environment = (proc / str(pid) / "environ").read_bytes()
    except OSError:
        return False
    return f"{MARK}={mark}".encode() in environment.split(b"\0")


def boot_ticks() -> int:
    """Return the time since boot in the clock ticks /proc counts a process's start in."""
    return int(time.clock_gettime(time.CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK"))


class CallerSpawns:
    """The windows and programs that requests heard in PC audio opened, by identity."""

    def __init__(
        self,
        *,
        started: Callable[[int], int | None] = process_start,
        now: Callable[[], int] = boot_ticks,
    ) -> None:
        """Start with nothing opened; `started` and `now` read the process clock (tests fake it)."""
        super().__init__()
        self._lock = threading.Lock()
        self._started = started
        self._now = now
        self._windows: set[WindowId] = set()
        self._pids: dict[int, int] = {}  # PID: its start time

    def moment(self) -> int:
        """Return now, to pass to `add` as `since`: taken just before the program is started."""
        return self._now()

    def add(self, window: WindowId, *, since: int) -> None:
        """Remember a window a request heard in PC audio opened, and its program if it is new.

        The program is remembered only when it started at or after `since`: one already running
        was the owner's before the call asked for anything.
        """
        start = self._started(window.pid) if window.pid > 1 else None
        with self._lock:
            if window.address:
                self._windows.add(window)
            if start is not None and start >= since:
                self._pids[window.pid] = start

    def opened_window(self, window: WindowId) -> bool:
        """Whether a request heard in PC audio opened this very window."""
        with self._lock:
            return window in self._windows

    def opened(self) -> list[WindowId]:
        """Return every window that requests heard in PC audio opened and that is not forgotten."""
        with self._lock:
            return list(self._windows)

    def opened_process(self, pid: int, start: int) -> bool:
        """Whether a request heard in PC audio opened the program `pid` that started at `start`.

        An entry for the same PID with another start time is a program that ended: forgotten.
        """
        with self._lock:
            known = self._pids.get(pid)
            if known is not None and known != start:
                del self._pids[pid]
            return known == start

    def keep_only(self, listed: Iterable[WindowId]) -> None:
        """Forget the windows that are no longer open, given every window open now."""
        now = set(listed)
        with self._lock:
            self._windows &= now


SPAWNS = CallerSpawns()  # the voice service's own record, shared by the tools that read it
