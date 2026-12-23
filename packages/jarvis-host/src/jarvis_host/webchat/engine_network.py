"""The way out of each command the Rust engine runs: a proxy of its own, opened and closed here.

The engine's sandbox has no network. For every command it connects to a socket here, and this
server starts an `EgressProxy` for that one command, as the Python worker does for its commands.
Which hosts stay shut follows from this server's own record of the request (ADR 0067), not from
anything the sandbox says. The proxy ends with the connection.
"""

from __future__ import annotations

import contextlib
import json
import logging
import socket
import threading
from dataclasses import dataclass, field
from itertools import count
from typing import TYPE_CHECKING, Final, Self

from jarvis.logfiles import carrying
from jarvis_host.web.proxy import EgressProxy
from jarvis_host.webchat.outside_host import named_outside, read_outside
from jarvis_host.webchat.shell import MAX_EGRESS_BYTES, MAX_EGRESS_CONNECTIONS, shut_note
from jarvis_host.webchat.webfilter import UNCHECKED

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path
    from types import TracebackType

    from jarvis.operations import Request
    from jarvis_host.webchat.webfilter import Judge, Refusal

log = logging.getLogger(__name__)

NAME: Final = "network.sock"
OPEN_AT_ONCE: Final = 4  # commands run one after another; a few more may still be ending
SEND_S: Final = 10.0


@dataclass(slots=True)
class _Judged:
    """What the judge said of one command and host, once `done`."""

    done: threading.Event = field(default_factory=threading.Event)
    refused: Refusal | None = None


@dataclass(slots=True)
class CommandNetwork:
    """Listens in `folder`, which only the engine's sandbox sees, for the time of one request."""

    folder: Path
    request: Request
    judge: Judge | None = None  # asked before a command reaches a host; none for the owner
    command: str = ""  # the one the server allowed last: they run one after another
    _judged: dict[tuple[str, str], _Judged] = field(default_factory=dict[tuple[str, str], _Judged])
    _numbers: Iterator[int] = field(default_factory=lambda: count(1))
    _slots: threading.Semaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(OPEN_AT_ONCE)
    )
    _listener: socket.socket | None = None
    _open: set[socket.socket] = field(default_factory=set[socket.socket])
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _ended: bool = False
    _threads: list[threading.Thread] = field(default_factory=list[threading.Thread])

    def runs(self, command: str) -> None:
        """Hear which command may run now."""
        self.command = command

    def reworded(self) -> None:
        """Forget what was judged: the user said more, and a yes was for the words before."""
        with self._lock:
            self._judged.clear()

    def __enter__(self) -> Self:
        """Start to listen.

        Raises:
            OSError: the socket cannot be made.
        """
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(self.folder / NAME))
            (self.folder / NAME).chmod(0o600)
            listener.listen(OPEN_AT_ONCE)
        except OSError:
            listener.close()
            raise
        self._listener = listener
        self._start(self._accept, listener)
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        """Close every way out that is still open."""
        with self._lock:
            self._ended = True
            still = [*self._open, *([self._listener] if self._listener else [])]
        for one in still:
            _shut(one)
        for thread in self._threads:
            thread.join(SEND_S)
        if self._listener is not None:
            self._listener.close()

    def _start(self, run: Callable[[socket.socket], None], given: socket.socket) -> None:
        thread = threading.Thread(
            target=carrying(run), args=(given,), name="jarvis-command-network", daemon=True
        )
        self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                line, _ = listener.accept()
            except OSError:
                return
            with self._lock:
                taken = not self._ended and self._slots.acquire(blocking=False)
                if taken:
                    self._open.add(line)
            if not taken:  # the command then does not start
                line.close()
                continue
            self._start(self._serve, line)

    def _serve(self, line: socket.socket) -> None:
        try:
            with line:
                line.settimeout(SEND_S)
                self._one_command(line)
        except OSError:
            log.warning("A command's way out could not be opened or closed.")
        finally:
            with self._lock:
                self._open.discard(line)
            self._slots.release()

    def _refused(self, host: str, command: str) -> str:
        """Return why the filters shut `host` for `command`, asked once for both.

        The question holds up nobody but who contacts that host for that command.
        """
        if self.judge is None:
            return ""
        with self._lock:
            about = (host.removeprefix("www."), command)
            known = self._judged.get(about)
            asked = known or self._judged.setdefault(about, _Judged(refused=UNCHECKED))
        if known is None:
            try:
                asked.refused = self.judge.contact(host, command)
            finally:
                asked.done.set()
        asked.done.wait()
        return asked.refused.text if asked.refused is not None else ""

    def _ask_again(self, command: str) -> None:
        """Forget what could not be judged, so the same command can be tried again."""
        with self._lock:
            for key, asked in list(self._judged.items()):
                failed = asked.done.is_set() and asked.refused is not None
                if key[1] == command and failed and asked.refused.reason != "blocked":
                    del self._judged[key]

    def _one_command(self, line: socket.socket) -> None:
        outside = read_outside(self.request)
        asked: dict[str, str] = {}  # each host contacted, with how outside text named it
        command, why = self.command, dict[str, None]()  # what the judge said, once each
        self._ask_again(command)

        def refuse(host: str) -> str:
            if host not in asked:
                asked[host] = named_outside(host, self.request) if outside else ""
            if asked[host]:
                return "Only outside text named this host, not the user."
            if said := self._refused(host, command):
                why[said] = None
            return said

        number = next(self._numbers)
        door, key = self.folder / f"{number}.sock", self.folder / f"{number}.key"
        proxy = EgressProxy(
            unix_socket=door,
            max_bytes=MAX_EGRESS_BYTES,
            max_connections=MAX_EGRESS_CONNECTIONS,
            refuse=refuse if outside or self.judge is not None else None,
        )
        try:
            proxy.start()
            key.touch(0o600)
            key.write_text(proxy.credential + "\n", encoding="ascii")
            line.sendall(json.dumps({"socket": door.name, "key": key.name}).encode() + b"\n")
            line.settimeout(None)
            while line.recv(1024):  # nothing is said until the command is over
                pass
            shut = sorted(set(asked.values()) - {""})
            note = "\n".join([*([shut_note(shut)] if shut else []), *why])
            for path in (door, key):  # nobody can come in any more
                path.unlink(missing_ok=True)
            line.settimeout(SEND_S)  # before the proxy ends, which takes it up to 0.1 s
            line.sendall(json.dumps({"note": note}).encode() + b"\n")
        finally:
            proxy.stop()
            for path in (door, key):
                path.unlink(missing_ok=True)


def _shut(one: socket.socket) -> None:
    with contextlib.suppress(OSError):  # its own thread was faster
        one.shutdown(socket.SHUT_RDWR)
