"""What is said of a program or a page when Hyprland, told to start it, does not say that it did.

A stand-in answers on a socket of its own, so nothing is opened.
"""

import contextlib
import json
import socket
import threading
import time
from typing import TYPE_CHECKING, Final

import pytest

from jarvis.config import AppConfig
from jarvis.operations import OperationError, UncertainOutcomeError, request_scope
from jarvis_host.pc import hyprland
from jarvis_host.pc.apps import AppOps, PageOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    type Say = Callable[[socket.socket], None]

SCREEN: Final = [{"activeWorkspace": {"address": "1", "name": "1"}}]
EDITOR: Final = AppConfig(command=["editor"], window="^editor$")
WINDOW: Final = {"address": "0xa1", "workspace": {"address": "1"}, "class": "editor", "pid": 7}


class Desktop:
    """Hyprland with nothing open. `say` answers what it is told to start."""

    def __init__(self, path: Path) -> None:
        """Listen."""
        super().__init__()
        self.say: Say = lambda link: link.sendall(b"ok")
        self.leaves = False  # nobody listens any more once it has told what is on screen
        self.started: list[str] = []
        self._server = socket.socket(socket.AF_UNIX)
        self._server.bind(str(path))
        self._server.listen()
        self._serving = threading.Thread(target=self._serve, daemon=True)
        self._serving.start()

    def close(self) -> None:
        """Stop listening."""
        self._server.close()

    def _serve(self) -> None:
        while True:
            try:
                link, _ = self._server.accept()
            except OSError:
                return
            with link, contextlib.suppress(BrokenPipeError):  # who asked is gone
                asked = link.recv(65536).decode()
                if asked == "j/clients":
                    link.sendall(json.dumps([WINDOW] if self.started else []).encode())
                elif asked == "j/monitors":
                    if self.leaves:
                        self._server.close()
                    link.sendall(json.dumps(SCREEN).encode())
                else:
                    self.started.append(asked)
                    self.say(link)


@pytest.fixture
def desktop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Desktop]:
    path = tmp_path / "s"
    monkeypatch.setattr(hyprland, "socket_path", lambda: path)
    desktop = Desktop(path)
    yield desktop
    desktop.close()


def _open_app() -> str:
    ops = AppOps({"editor": EDITOR}, sleep=lambda _seconds: None)
    with request_scope(foreign=False):
        return ops.open_app({"app": "editor", "where": "1"}).text


def _open_url() -> str:
    with request_scope(foreign=False):
        return PageOps(lambda _args: "https://a.example/").open_url({}).text


TOOLS: Final = pytest.mark.parametrize("open_it", [_open_app, _open_url], ids=["app", "page"])


@TOOLS
@pytest.mark.parametrize(
    "say",
    [lambda _link: None, lambda _link: time.sleep(1), lambda link: link.sendall(b" \n")],
    ids=["it ends", "it is busy", "it says nothing"],
)
def test_nobody_knows_whether_a_start_without_an_answer_opened_something(
    desktop: Desktop, monkeypatch: pytest.MonkeyPatch, open_it: Callable[[], str], say: Say
) -> None:
    monkeypatch.setattr(hyprland, "START_S", 0.3)
    desktop.say = say

    with pytest.raises(UncertainOutcomeError, match="may have been opened"):
        open_it()

    assert len(desktop.started) == 1


@TOOLS
def test_a_start_may_take_longer_than_a_list(desktop: Desktop, open_it: Callable[[], str]) -> None:
    def say(link: socket.socket) -> None:
        time.sleep(hyprland.HYPR_TIMEOUT_S * 2)
        link.sendall(b"ok")

    desktop.say = say

    assert open_it().startswith(("Opened editor", "The page was handed"))
    assert len(desktop.started) == 1


@TOOLS
def test_what_was_refused_or_never_sent_was_not_opened(
    desktop: Desktop, open_it: Callable[[], str]
) -> None:
    desktop.say = lambda link: link.sendall(b"error: no")
    with pytest.raises(OperationError, match="was not opened"):
        open_it()

    desktop.started.clear()
    desktop.leaves = True
    with pytest.raises(OperationError, match="was not opened"):
        open_it()
    assert desktop.started == []
