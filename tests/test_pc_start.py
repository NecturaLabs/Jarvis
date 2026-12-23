"""What is said when Hyprland is told to start or change something and does not say that it did.

A stand-in answers on a socket of its own, so nothing is opened.
"""

import contextlib
import json
import socket
import threading
import time
from typing import TYPE_CHECKING, Final, override

import pytest

from jarvis.config import AppConfig
from jarvis.operations import (
    OperationError,
    OperationStoppedError,
    UncertainOutcomeError,
    request_scope,
)
from jarvis_host.pc import hyprland
from jarvis_host.pc.apps import AppOps, PageOps
from jarvis_host.pc.windows import WindowOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis.operations import Result

    type Say = Callable[[socket.socket], None]

SCREEN: Final = [
    {
        "id": 0,
        "name": "DP-1",
        "x": 0,
        "y": 0,
        "width": 80,
        "height": 60,
        "scale": 1.0,
        "activeWorkspace": {"address": "1", "name": "1"},
        "specialWorkspace": {"address": "", "name": ""},
    }
]
EDITOR: Final = AppConfig(command=["editor"], window="^editor$")
WINDOW: Final[dict[str, object]] = {
    "address": "0xa1",
    "workspace": {"address": "1"},
    "class": "editor",
    "pid": 7,
}


class Desktop:
    """Hyprland with nothing open. `say` answers what it is told to start."""

    def __init__(self, path: Path) -> None:
        """Listen."""
        super().__init__()
        self.say: Say = lambda link: link.sendall(b"ok")
        self.leaves = False  # nobody listens any more once it has told which windows are open
        self.listed = False  # it has told which windows are open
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
                    self.listed = True
                    if self.leaves:
                        self._server.close()
                    link.sendall(json.dumps(self._lists()).encode())
                elif asked == "j/monitors":
                    link.sendall(json.dumps(SCREEN).encode())
                else:
                    self.started.append(asked)
                    self.say(link)

    def _lists(self) -> list[dict[str, object]]:
        return [WINDOW] if self.started else []


@pytest.fixture
def desktop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Desktop]:
    path = tmp_path / "s"
    monkeypatch.setattr(hyprland, "socket_path", lambda: path)
    desktop = Desktop(path)
    yield desktop
    desktop.close()


def _open_app(cancelled: Callable[[], bool] = lambda: False) -> str:
    ops = AppOps({"editor": EDITOR}, sleep=lambda _seconds: None)
    with request_scope(foreign=False, cancelled=cancelled):
        return ops.open_app({"app": "editor", "where": "1"}).text


def _open_url(cancelled: Callable[[], bool] = lambda: False) -> str:
    with request_scope(foreign=False, cancelled=cancelled):
        return PageOps(lambda _args: "https://a.example/").open_url({}).text


SILENT: Final = pytest.mark.parametrize(
    "say",
    [lambda _link: None, lambda _link: time.sleep(1), lambda link: link.sendall(b" \n")],
    ids=["it ends", "it is busy", "it says nothing"],
)
TOOLS: Final = pytest.mark.parametrize("open_it", [_open_app, _open_url], ids=["app", "page"])


@TOOLS
@SILENT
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


@TOOLS
def test_nothing_is_opened_for_a_request_that_ended_before_the_start(
    desktop: Desktop, open_it: Callable[[Callable[[], bool]], str]
) -> None:
    with pytest.raises(OperationStoppedError, match="was stopped before it began"):
        open_it(lambda: desktop.listed)

    assert desktop.started == []


LISTED: Final[dict[str, object]] = {
    "address": "0xa1",
    "stableId": "1a",
    "mapped": True,
    "workspace": {"address": "1", "name": "1"},
    "class": "editor",
    "title": "Notes",
    "monitor": 0,
    "at": [0, 0],
    "size": [80, 60],
    "pid": 7,
    "focusHistoryID": 0,
}


class Windows(Desktop):
    """Hyprland with one window open, which `does` what it is told, answered or not."""

    def __init__(self, path: Path) -> None:
        """Show the window."""
        super().__init__(path)
        self.windows: list[dict[str, object]] = [dict(LISTED)]
        self.does = True

    @override
    def _lists(self) -> list[dict[str, object]]:
        if self.does and any("window.close" in told for told in self.started):
            return []
        if self.does and any("window.move" in told for told in self.started):
            return [{**LISTED, "workspace": {"address": "3", "name": "3"}}]
        return self.windows


@pytest.fixture
def windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Windows]:
    path = tmp_path / "s"
    monkeypatch.setattr(hyprland, "socket_path", lambda: path)
    desktop = Windows(path)
    yield desktop
    desktop.close()


def _close() -> Result:
    return WindowOps().close({"program": "editor"})


def _move() -> Result:
    return WindowOps().act({"program": "editor", "action": "move", "workspace": "3"})


CHANGES: Final = pytest.mark.parametrize("change", [_close, _move], ids=["close", "move"])


@CHANGES
@SILENT
def test_a_change_without_an_answer_is_looked_at(
    windows: Windows, change: Callable[[], Result], say: Say
) -> None:
    windows.say = say

    with request_scope(foreign=False):
        result = change()

    assert result.ok
    assert result.text in {"Closed the editor window.", "Moved the editor window on workspace 3."}
    assert len(windows.started) == 1


@CHANGES
def test_a_change_without_an_answer_that_does_not_show_is_uncertain(
    windows: Windows, change: Callable[[], Result]
) -> None:
    windows.say = lambda _link: None
    windows.does = False

    with request_scope(foreign=False):
        result = change()

    assert result.text.startswith("Uncertain: ")
    assert (result.ok, result.acted) == (False, True)


@CHANGES
def test_a_change_that_was_refused_was_not_made(
    windows: Windows, change: Callable[[], Result]
) -> None:
    windows.say = lambda link: link.sendall(b"error: no")

    with request_scope(foreign=False), pytest.raises(OperationError, match="did not take"):
        change()
