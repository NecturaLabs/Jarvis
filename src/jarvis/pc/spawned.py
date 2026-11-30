"""What a request heard in PC audio opened, which is all such a request may close or stop.

Under the owner's grant the people in a call may open programs (`open_app`); they may close a
window or stop a program only when one of their own requests opened it (#81). The record lives
as long as the voice service, and only `open_app` adds to it.
"""

import threading


class CallerSpawns:
    """The windows (by address) and processes (by PID) that requests heard in PC audio opened."""

    def __init__(self) -> None:
        """Start with nothing opened from PC audio."""
        super().__init__()
        self._lock = threading.Lock()
        self._windows: set[str] = set()
        self._pids: set[int] = set()

    def add(self, address: str, pid: int) -> None:
        """Remember a window a request heard in PC audio opened, and its program's PID."""
        with self._lock:
            if address:
                self._windows.add(address)
            if pid > 1:
                self._pids.add(pid)

    def opened_window(self, address: str) -> bool:
        """Whether a request heard in PC audio opened the window at `address`."""
        with self._lock:
            return address in self._windows

    def opened_process(self, pid: int) -> bool:
        """Whether a request heard in PC audio opened the program with `pid`."""
        with self._lock:
            return pid in self._pids


SPAWNS = CallerSpawns()  # the voice service's own record, shared by the tools that read it
