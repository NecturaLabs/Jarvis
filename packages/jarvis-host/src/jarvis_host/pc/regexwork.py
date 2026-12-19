"""Regular expressions matched in a child process, so a slow one can be stopped at a deadline.

Python's `re` backtracks, and one search can take minutes on a line it cannot match; it holds the
interpreter's lock throughout, so no check of the time in this process can run meanwhile. The
child runs only the standard library (`-I -S`): it compiles the pattern, then answers each batch
of lines with the numbers of those that match and where. It reads no file and has no other input;
the lines come from `search_files`, after its boundary checks. Past the deadline it is killed.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import subprocess
import sys
import time
from typing import IO, TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

# Kept to the standard library and to one job: the parent decides everything else.
_CHILD = """
import json, re, sys
first = json.loads(sys.stdin.readline())
pattern = re.compile(first["pattern"], re.IGNORECASE if first["fold"] else 0)
for raw in sys.stdin:
    batch = json.loads(raw)
    found = []
    for index, line in enumerate(batch["lines"]):
        hit = pattern.search(line)
        if hit:
            found.append([index, hit.start()])
            if len(found) >= batch["room"]:
                break
    sys.stdout.write(json.dumps(found) + "\\n")
    sys.stdout.flush()
"""


class MatchTimeoutError(TimeoutError):
    """The child did not answer before the deadline; it has been stopped."""


class RegexWorker:
    """One child that matches one pattern, for the length of one search."""

    def __init__(
        self, pattern: str, *, fold: bool, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """Start the child for `pattern` (already compiled once here, so known to be valid)."""
        super().__init__()
        self._clock = clock
        self._process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _CHILD],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={"PATH": os.defpath, "LANG": "C.UTF-8"},
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            self._send({"pattern": pattern, "fold": fold})
        except BaseException:
            self.close()  # the child is started: it must not outlive a first message that failed
            raise

    def search(self, lines: list[str], room: int, deadline: float) -> list[tuple[int, int]]:
        """Return (line number, match start) of the lines that match, at most `room` of them.

        Raises:
            MatchTimeoutError: the child had not answered by `deadline` (`clock`'s time).
        """
        self._send({"lines": lines, "room": max(1, room)})
        out = self._pipe(self._process.stdout)
        answer = ""
        while not answer.endswith("\n"):
            left = deadline - self._clock()
            ready, _, _ = select.select([out], [], [], max(0.0, left))
            if not ready:
                self.close()
                raise MatchTimeoutError
            chunk = out.readline()
            if not chunk:  # the child ended: treat it as out of time, the search stops either way
                self.close()
                raise MatchTimeoutError
            answer += chunk
        return [(int(n), int(start)) for n, start in json.loads(answer)]

    def close(self) -> None:
        """Stop the child, at once."""
        if self._process.poll() is None:
            self._process.kill()
        self._process.wait()
        for stream in (self._process.stdin, self._process.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):  # closing a broken pipe flushes into it
                    stream.close()

    def _send(self, message: dict[str, object]) -> None:
        stdin = self._pipe(self._process.stdin)
        stdin.write(json.dumps(message) + "\n")
        stdin.flush()

    @staticmethod
    def _pipe[T: IO[str]](stream: T | None) -> T:
        if stream is None:  # never: both are pipes
            msg = "the matcher child has no pipe"
            raise RuntimeError(msg)
        return stream
