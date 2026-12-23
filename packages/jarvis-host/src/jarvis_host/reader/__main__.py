"""The entry point of `jarvis-reader`, which `jarvis-web` starts with a socket as standard input.

The first packet says what the owner set. Each one after it is a question with a socket for its
answer, in the format of the speech process (`speechproc/wire.py`). The process ends when its own
socket closes: `jarvis-web` closes it after a minute without a question, or is gone.
"""

from __future__ import annotations

import json
import logging
import os
import select
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis import logfiles
from jarvis.config import ResearchConfig, ToolsConfig
from jarvis.operations import OperationStoppedError
from jarvis_host.reader import questions
from jarvis_host.reader.browsing import Browsing
from jarvis_host.reader.lookups import LookUps
from jarvis_host.reader.pages import Pages
from jarvis_host.reader.sites import may_reach
from jarvis_host.speechproc import wire
from jarvis_host.webchat import childio

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

LOG = logging.getLogger(__name__)
NAME: Final = "jarvis-reader"
LARGEST: Final = 256 * 1024  # bytes of one packet
LAST_S: Final = 20.0  # for the look-ups under way to close what they opened, once it is to end


def look_up(ups: LookUps, question: dict[str, Any], held: socket.socket) -> None:
    """Do one look-up and say what it gave, unless the program leaves first."""
    line = wire.Wire(held)
    left = select.poll()
    left.register(held, select.POLLRDHUP)

    def stopped() -> bool:
        return bool(left.poll(0))

    def leaves(addresses: Sequence[str]) -> list[str]:
        return may_reach(line, addresses)

    request, account = str(question["request"]), str(question["profile"])
    labels = logfiles.request_labels(channel="web", source="http", request=request, account=account)
    with labels:
        try:
            judged = leaves if question["judged"] is True else None
            said = ups.look_up(str(question["name"]), question["args"], judged, stopped)
            text = str(said.pop("text", ""))
            # Half an emoji can be in a page, and in no answer.
            line.send(said, text.encode("utf-8", "replace"))
        except wire.WireError, OperationStoppedError:
            pass  # the program is gone, or no longer wants it
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - its words may repeat what was asked
            kind = type(exc).__name__
            LOG.error("A look-up broke off: %s", kind)  # ruff: ignore[logging-error-instead-of-exception] - as above
        finally:
            line.close()


# What the program asks for, by its name. The tools of a web request will have theirs here.
ANSWERS: Final[dict[str, Callable[[LookUps, dict[str, Any], socket.socket], None]]] = {
    "look_up": look_up,
    "page": questions.page,
    "fetch": questions.fetch,
    "browse": questions.browse,
    "browser": questions.browser,
}


def serve(link: socket.socket, ups: LookUps) -> None:
    """Answer each question on a thread of its own, until the program closes `link`."""
    running: list[threading.Thread] = []
    while True:
        try:
            said, held, _, _ = socket.recv_fds(link, LARGEST, 1, socket.MSG_CMSG_CLOEXEC)
        except OSError:
            break
        if not said:
            break
        running = [one for one in running if one.is_alive()]
        for sock in [socket.socket(fileno=one) for one in held]:
            question = json.loads(said)
            what = question["what"]
            answer = threading.Thread(
                target=ANSWERS[what], args=(ups, question, sock), name=what, daemon=True
            )
            try:
                answer.start()
            except RuntimeError:  # no thread to be had: the program hears its socket close
                sock.close()
            else:
                running.append(answer)
    until = time.monotonic() + LAST_S
    for one in running:  # each sees that nobody waits for it
        one.join(max(0.0, until - time.monotonic()))


def main() -> int:
    """Serve the socket given as standard input."""
    childio.log_to_server(NAME)
    # A stop reaches `jarvis-web`, too, which may still wait for a look-up. A handler, since what
    # this process starts would go on ignoring what is ignored here.
    for one in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(one, lambda *_: None)
    link = socket.socket(fileno=os.dup(0))
    with Path(os.devnull).open("rb") as nothing:
        os.dup2(nothing.fileno(), 0)
    said = link.recv(LARGEST)
    if not said:
        return 0
    told = json.loads(said)
    childio.log_at(told["log_level"])
    pages = Pages()
    browser = told["browser"]
    ups = LookUps(
        pages,
        ResearchConfig.model_validate(told["research"]),
        ToolsConfig.model_validate(told["tools"]),
        frozenset(told["denied"]),
        Browsing(browser["program"], Path(browser["files"]), pages) if browser else None,
    )
    try:
        serve(link, ups)
    finally:
        pages.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
