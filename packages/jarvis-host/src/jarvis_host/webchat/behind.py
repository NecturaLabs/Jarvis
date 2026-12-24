"""What `jarvis-web` asks of Python, which it starts behind itself (ADR 0070).

The program serves Jarvis Web. What only this process knows or does it asks for here (`ANSWERS`,
`HOLDS`), over a private socket that is this process's standard input. This process asks nothing.
When either of the two ends, the other reads the end of the socket, and ends too.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import json
import logging
import os
import socket
import sys
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from jarvis import __version__, profiles
from jarvis.config import ConfigError
from jarvis_host import paths as host_paths
from jarvis_host.webchat import front_reply, maintenance, turn_worker
from jarvis_host.webchat.pagefiles import UI_BUILD
from jarvis_host.webchat.profile import settings
from jarvis_host.webchat.program import PROTOCOL
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.webchat.chat import ChatService

LOG = logging.getLogger(__name__)
LARGEST_QUESTION: Final = 64 * 1024

type Question = dict[str, object]


@dataclass(frozen=True, slots=True)
class Site:
    """What the program's questions are about."""

    root: Path  # the folder with all that the site keeps
    chat: ChatService
    spotify: bool = False  # whether accounts can link Spotify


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


def _status(site: Site, _question: Question) -> dict[str, object]:
    """Report, to anyone, whether Jarvis can answer now: no names, paths or profiles."""
    status = site.chat.model_status()
    return {
        "online": True,
        "maintenance": maintenance.on(site.root),
        "model": {"reachable": status.reachable, "state": status.state},
        "line": None,  # the program fills in how many requests wait
        "speech": site.chat.speech is not None,
        "version": __version__,
        "ui_build": UI_BUILD,
    }


def _assistant_name(root: Path) -> str:
    """Return the name the profile gave its assistant, or "" when its settings can't be read."""
    try:
        return settings(root).persona.name
    except ConfigError, OSError:
        return ""


def _abilities(site: Site, question: Question) -> dict[str, object]:
    """Say what the service can do and, for an account that accepted the terms, what it runs."""
    chat = site.chat
    can: dict[str, object] = {
        "sandbox": chat.sandbox is not None,
        "vision": chat.vision_enabled(),
    }
    if question["opens"]:
        can["assistant"] = _assistant_name(site.root / "profiles" / str(question["profile"]))
    if question["profile"] is not None:
        can |= {"context_window": chat.model_status().context, "spotify": site.spotify}
    return can


def _model_words(site: Site, question: Question) -> dict[str, object]:
    """Return the model's name, and its own word for a thinking effort."""
    model, effort = site.chat.model, question["effort"]
    return {
        "model": model.config.model,
        "effort": None if effort is None else model.route_effort(str(effort)),
        "bias": dict(model.bias()),
    }


def _workspace(site: Site, question: Question) -> dict[str, object]:
    """Mount an account's workspace, and say where it is or why there is none."""
    profile = str(question["profile"])
    if site.chat.sandbox is None:
        return {"why": "none"}
    workspaces = site.chat.sandbox.workspaces
    try:
        folder = workspaces.mount(profile)
    except WorkspaceError:
        return {"why": "not-mounted"}
    used = workspaces.used(profile) if question.get("counts") else None
    return {"folder": str(folder.absolute()), "used": used}


# What the program may ask, which only this process's memory can tell.
ANSWERS: Final[dict[str, Callable[[Site, Question], object]]] = {
    "status": _status,
    "abilities": _abilities,
    "model": _model_words,
    "workspaces": lambda site, _question: site.chat.sandbox is not None,
    "workspace": _workspace,
}

# What it may ask with a socket: something done for it until that closes.
HOLDS: Final[dict[str, Callable[[Site, Question, socket.socket], None]]] = {
    "work": turn_worker.work,
    "spoken": front_reply.spoken,
}


def _say(link: socket.socket, question: Question, answer: object) -> None:
    with contextlib.suppress(OSError):
        try:
            link.sendall(f"{question['ask']} {json.dumps(answer)}".encode())
        except OSError as exc:
            if exc.errno != errno.EMSGSIZE:
                raise
            link.sendall(f"{question['ask']} null".encode())


class Behind:
    """Answers what the program asks, until one of the two ends."""

    def __init__(self, site: Site, link: socket.socket) -> None:
        """Answer about `site` for the program at the other end of `link`."""
        self.site = site
        self._link = link

    def serve_forever(self) -> None:
        """Tell the program that it may serve, and answer what it asks until its end closes."""
        with contextlib.suppress(OSError):  # it ended meanwhile, or `shutdown` was first
            self._link.sendall(json.dumps({"protocol": PROTOCOL}).encode())
        while True:
            try:
                said, sockets, _, _ = socket.recv_fds(self._link, LARGEST_QUESTION, 1)
            except OSError:
                return
            if not said:
                return
            question = json.loads(said)
            if sockets:
                os.set_inheritable(sockets[0], False)  # ruff: ignore[boolean-positional-value-in-call] - as sockets made here are
                held = socket.socket(fileno=sockets[0])
                hold = HOLDS[question["what"]]
                self._answer(held.close, hold, self.site, question, held)
            elif question["what"] in HOLDS:  # no descriptor was left for its socket
                LOG.error("A web request came without its socket: too many files are open.")
            else:
                refuse = functools.partial(_say, self._link, question, None)
                self._answer(refuse, self._tell, question)

    def shutdown(self) -> None:
        """End the socket, from which the program knows that this process ends."""
        with contextlib.suppress(OSError):
            self._link.shutdown(socket.SHUT_RDWR)

    @staticmethod
    def _answer[*Given](
        refuse: Callable[[], None], answer: Callable[[*Given], None], *given: *Given
    ) -> None:
        """Answer a question of the program on a thread of its own."""
        teller = threading.Thread(target=answer, args=given, name="jarvis-web-answer", daemon=True)
        try:
            teller.start()
        except RuntimeError:  # no thread to be had
            refuse()

    def _tell(self, question: Question) -> None:
        answer: object = None  # the program says that it has none
        try:
            answer = ANSWERS[str(question["what"])](self.site, question)
        finally:
            _say(self._link, question, answer)
