"""The one engine process a program keeps for all its requests (ADR 0071).

Jarvis Web starts an engine for each request, inside that request's sandbox. The voice service, an
ACP session and `jarvisctl -p` keep one outside any sandbox instead: it gets no folder, so every
tool runs in this process, and no environment. It is started before it is needed, waits without
using the processor, and is started again after a crash with the next request.
"""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from jarvis.jsonutil import json_line, read_json
from jarvis.logline import event
from jarvis_host import hostprogram
from jarvis_host.enginelink import NAME, PROTOCOL, problem
from jarvis_host.hostprogram import START_S, end, hang_up, log_level

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path
    from typing import BinaryIO

LOG = logging.getLogger(__name__)

SEND_S: Final = 5.0  # the most a write may wait for an engine that does not read
LAST_S: Final = 2.0  # for it to end by itself
CRASHES: Final = 3  # in `CRASH_WINDOW_S`: more, and it is not started again for a while
CRASH_WINDOW_S: Final = 60.0


class EngineLostError(Exception):
    """There is no engine to answer: it did not start, or it ended during the request."""


class NoEngineError(EngineLostError):
    """The engine did not start, so a request it was to answer did nothing."""


@dataclass(eq=False, slots=True)
class Line:
    """A running engine. `said` holds what it says, and None once it has ended.

    One request at a time reads it, which may also put its own messages there to wake itself.
    """

    process: hostprogram.Process
    link: socket.socket
    said: queue.SimpleQueue[Any] = field(default_factory=queue.SimpleQueue[Any])
    ended: bool = False
    cut_off: bool = False  # nothing can be sent any more, though its end is not seen yet
    _writing: threading.Lock = field(default_factory=threading.Lock)

    def send(self, message: Mapping[str, object]) -> None:
        """Send one message.

        Raises:
            EngineLostError: the engine ended, or did not read for `SEND_S`.
        """
        line = json_line(message)
        try:
            with self._writing:
                self.link.sendall(line)
        except OSError as exc:
            self.cut()  # half a line may have been sent, so nothing can follow it
            raise EngineLostError from exc

    def cut(self) -> None:
        """Hang up; the engine ends with its input, and its reader sees that."""
        self.cut_off = True
        with contextlib.suppress(OSError):
            self.link.shutdown(socket.SHUT_RDWR)


class EngineProgram:
    """The engine at `path`: started when asked for, and again after it ended by itself."""

    def __init__(self, path: Path) -> None:
        """Use the program at `path`, not started yet."""
        super().__init__()
        self._path = path
        self._lock = threading.Lock()
        self._line: Line | None = None
        self._crashes: list[float] = []
        self._file: tuple[int, ...] = ()  # the one it tried last: another starts afresh

    @property
    def pid(self) -> int:
        """The engine's process ID, or 0 while it does not run."""
        line = self._line
        return line.process.pid if line is not None and not line.ended else 0

    def line(self) -> Line:
        """Return the running engine, started if need be.

        One that cannot be started, or crashed too often just now, is a `NoEngineError`.
        """
        with self._lock:
            if self._line is None or self._line.ended or self._line.cut_off:
                self._line = self._start()
            return self._line

    def close(self) -> None:
        """End the engine. A later `line` starts it again."""
        with self._lock:
            line, self._line = self._line, None
        if line is not None:
            line.ended = True
            hang_up(line.link)
            end(line.process, LAST_S)

    def _start(self) -> Line:
        now, file = time.monotonic(), hostprogram.as_it_is(self._path)
        same = file == self._file
        self._crashes = [at for at in self._crashes if same and now - at < CRASH_WINDOW_S]
        self._file = file
        if len(self._crashes) >= CRASHES:
            LOG.error("The engine is left alone for a while: it crashed too often.")
            raise NoEngineError("it crashed too often")
        if why := problem(self._path):
            LOG.error("The engine cannot be used: %s.", hostprogram.nameless(why, self._path))
            raise NoEngineError(why)
        link, theirs = socket.socketpair()
        with theirs:
            try:
                process = hostprogram.start(self._path, theirs, answers=True)
            except OSError as exc:
                link.close()
                self._crashes.append(now)
                LOG.error("The engine does not start: %s.", exc.strerror)  # ruff: ignore[logging-error-instead-of-exception] - the error names the path
                raise NoEngineError from exc
        link.settimeout(START_S)
        reader = link.makefile("rb")
        line = Line(process, link)
        try:
            line.send({"type": "hello", "versions": [PROTOCOL], "log_level": log_level()})
            hello = json.loads(reader.readline())
            ready = hello["type"] == "hello" and hello["version"] == PROTOCOL
        except EngineLostError, OSError, ValueError, LookupError, TypeError:
            ready = False
        if not ready:
            hang_up(link)
            reader.close()
            end(process)
            self._crashes.append(now)
            LOG.error("The engine did not get ready.")
            raise NoEngineError
        # The reader waits for as long as it takes, and only what is sent has a limit.
        link.settimeout(None)
        whole, part = divmod(SEND_S, 1)
        limit = struct.pack("ll", int(whole), int(part * 1_000_000))
        link.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, limit)
        threading.Thread(target=self._listen, args=(line, reader), name=NAME, daemon=True).start()
        return line

    def _listen(self, line: Line, reader: BinaryIO) -> None:
        """Hand on what the engine says until it ends, then say so."""
        try:
            with reader:
                for raw in reader:
                    line.said.put(read_json(raw))
        except ConnectionError:
            pass  # it was killed with a line unread: below says that it ended
        except OSError, ValueError:
            LOG.exception("The engine said something that cannot be read.")
        finally:  # whatever it was: a request that waits hears that there is no more
            with self._lock:
                crashed = not line.ended
                line.ended = True
                if crashed:
                    self._crashes.append(time.monotonic())
            line.said.put(None)
        if crashed:
            hang_up(line.link)
            event(
                LOG,
                "program.ended",
                "The engine ended by itself",
                level=logging.ERROR,
                program=NAME,
                exit=end(line.process, LAST_S),
            )
