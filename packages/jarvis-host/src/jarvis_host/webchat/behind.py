"""The Python server behind a `jarvis-web` that was started by itself (ADR 0070).

There the program is first: it reads the settings, holds the address and starts this process for
what only Python does yet. Its private socket is this process's standard input. When either ends,
the other reads the end of the socket, and ends too.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
from typing import TYPE_CHECKING, Self

from jarvis import profiles
from jarvis_host import paths as host_paths
from jarvis_host.webchat import front
from jarvis_host.webchat.program_line import ProgramLine
from jarvis_host.webchat.server import Server
from jarvis_host.webchat.transport import alt_svc

if TYPE_CHECKING:
    from types import TracebackType

    from jarvis_host.webchat.server import Site


def choose_folders() -> None:
    """Use the host's folders and the profile the owner chose, as `jarvisctl` does for a command."""
    host_paths.activate()
    if left := profiles.start_process():
        print(f"jarvisctl: {left}", file=sys.stderr)


def link_of_program() -> socket.socket | None:
    """Take the program's socket from the standard input, None when that is something else.

    What this process starts later gets nothing to read there.
    """
    try:
        link = socket.socket(fileno=os.dup(0))
    except OSError:
        return None
    if (link.family, link.type) != (socket.AF_UNIX, socket.SOCK_SEQPACKET):
        link.close()
        return None
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)
    return link


class Behind(front.Relay):
    """Answers what the program hands on, until one of the two ends."""

    def __init__(self, site: Site, link: socket.socket, *, port: int, secure: bool) -> None:
        """Serve `site` for the program at the other end of `link`, which holds `port`."""
        backend = Server(0, site, bind=False)
        if secure:
            backend.alt_svc = alt_svc(port)
        super().__init__(backend)
        # Before anyone asks: HTML that comes to the artifacts from now on is no page (ADR 0085).
        site.artifact_store().prepare()
        self._link = link
        # From before its first request on, so that no moment has two that may start one.
        site.chat.keeper = None if site.auth_store is None else ProgramLine(link)

    def serve_forever(self) -> None:
        """Tell the program that it may serve, and answer what it hands on until one of them ends.

        Only now, as the program passes a stop on from here on, and that must find its handler.
        """
        with contextlib.suppress(OSError):  # it ended meanwhile, or `shutdown` was first
            self._link.sendall(json.dumps({"protocol": front.PROTOCOL}).encode())
        self.relay(self._link)
        if self.site.chat.keeper is None:  # else the program keeps the requests
            self.site.chat.drain()

    def shutdown(self) -> None:
        """End the socket: the program then lets the replies under way reach their readers."""
        with contextlib.suppress(OSError):
            self._link.shutdown(socket.SHUT_RDWR)

    def __enter__(self) -> Self:
        """Return the server."""
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        """Stop."""
        self.shutdown()
        self._link.close()
        self._backend.server_close()
