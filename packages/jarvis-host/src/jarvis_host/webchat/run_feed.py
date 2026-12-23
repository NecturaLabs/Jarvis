"""A run's events for the Rust program, which passes them on to every page that follows the run.

The program asks once for each page, and takes the events once for each run
(`host-rs/web/src/runs/`).
"""

import contextlib
import select
from typing import TYPE_CHECKING

from jarvis_host.webchat import run_control
from jarvis_host.webchat.runs import PING_S, Run, event_line
from jarvis_host.webchat.store import Chats

if TYPE_CHECKING:
    import socket

    from jarvis_host.webchat.server import Site


_PING = event_line({"type": "ping"})


def feed(site: Site, question: dict[str, object], held: socket.socket) -> None:
    """Say which run a page follows, and send its events when the program has none of them yet.

    The first line is `end` and the one event that says what became of the request, or `run` and
    what names it. The program then asks for the events, or closes `held`. Those that are kept in
    memory come first, up to an empty line, and then each new one. Another empty line says that
    the run is over: the end of `held` without one is a break.
    """
    history = Chats(site.root / "profiles" / str(question["profile"]) / "chat.sqlite3")
    request = question["request"]
    with held, contextlib.suppress(OSError):  # the program ended, or no page follows any more
        run = run_control.followed(
            site.chat, history, str(question["chat"]), "" if request is None else str(request)
        )
        if not isinstance(run, Run):
            held.sendall(b"end " + event_line(run))
            return
        named = run.info() | {"file": None if run.file is None else str(run.file.absolute())}
        held.sendall(b"run " + event_line(named))
        if held.recv(1):
            _send(run, held)


def _send(run: Run, held: socket.socket) -> None:
    sub = run.relay()
    try:
        for line in run.backlog(sub.after, sub.high):
            held.sendall(line)
        held.sendall(b"\n")
        for line in sub.live(PING_S):
            if line is not None:
                held.sendall(line)
            elif select.select([held], [], [], 0)[0]:  # it says nothing more: that is its end
                return
            else:  # so that the program knows that this process is well
                held.sendall(_PING)
        if not sub.dropped:
            held.sendall(b"\n")
    finally:
        run.unsubscribe(sub)
