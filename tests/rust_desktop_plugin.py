"""Runs the tests of the window tools with the Rust program at work (ADR 0072).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_desktop_plugin
tests/test_pc_windows.py`. A test's own windows are served on a private socket, as Hyprland serves
its own, so the program never meets the desktop of the PC. A list that it has no answer for fails
the test, where Jarvis would go on in Python.
"""

import itertools
import json
import socket
import threading
from typing import TYPE_CHECKING, Any, override

import pytest
import test_pc_windows
from rust_relay import Relay

from jarvis.operations import OperationError
from jarvis_host.pc import rustdesktop, windows
from jarvis_host.pc.rustdesktop import RustWindows

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from jarvis_host.pc.windows import Desktop, Monitor, Seen, Win
    from jarvis_host.toolprogram import ToolProgram


class _Nowhere:
    """No network: the desktop tools ask for none."""

    @staticmethod
    def resolve(host: str, port: int) -> list[str]:
        """Find nothing.

        Raises:
            socket.gaierror: always.
        """
        raise socket.gaierror(host, port)

    @staticmethod
    def connect(address: str, port: int, name: str, offered: str) -> None:
        """Refuse every connection.

        Raises:
            ConnectionRefusedError: always.
        """
        raise ConnectionRefusedError(address, port, name, offered)

    @staticmethod
    def answer(connection: None, stream: socket.socket) -> None:
        """Say nothing."""


def _client(w: Win) -> dict[str, object]:
    """Return a window as Hyprland lists it."""
    return {
        "address": w.address,
        "mapped": True,
        "at": [w.x, w.y],
        "size": [w.width, w.height],
        "workspace": {"address": w.workspace, "name": w.workspace},
        "floating": w.floating,
        "monitor": w.monitor,
        "class": w.klass,
        "title": w.title,
        "pid": w.pid,
        "fullscreen": 2 if w.fullscreen else 0,
        "fullscreenClient": 0,
        "tags": ["game*"] if w.game else [],
        "focusHistoryID": 0 if w.focused else 1,
        "contentType": "none",
        "stableId": w.stable,
    }


def _monitor(m: Monitor) -> dict[str, object]:
    return {
        "id": m.id,
        "name": m.name,
        "x": m.x,
        "y": m.y,
        "width": round(m.width * m.scale),
        "height": round(m.height * m.scale),
        "scale": m.scale,
        "transform": 0,
        "focused": m.focused,
        "activeWorkspace": {"address": m.workspace, "name": m.workspace},
        "specialWorkspace": {"address": m.special, "name": m.special},
    }


class Hyprland:
    """A socket in `folder` that answers for a test's own desktop."""

    def __init__(self, desktop: Desktop, folder: Path) -> None:
        """Listen."""
        super().__init__()
        self._desktop = desktop
        self.path = folder / ".socket.sock"
        self._server = socket.socket(socket.AF_UNIX)
        self._server.bind(str(self.path))
        self._server.listen()
        self._serving = threading.Thread(target=self._serve, daemon=True)
        self._serving.start()

    def close(self) -> None:
        """Stop listening."""
        self._server.shutdown(socket.SHUT_RDWR)
        self._serving.join()
        self._server.close()

    def _serve(self) -> None:
        while True:
            try:
                stream, _ = self._server.accept()
            except OSError:
                return
            with stream:
                stream.sendall(self._answer(stream.recv(65536).decode()).encode())

    def _answer(self, asked: str) -> str:
        try:
            match asked:
                case "j/clients":
                    return json.dumps([_client(w) for w in self._desktop.windows()])
                case "j/monitors":
                    return json.dumps([_monitor(m) for m in self._desktop.monitors()])
                case _:
                    return "unknown request"
        except OperationError:
            return ""


@pytest.fixture(scope="session")
def desktop_program(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ToolProgram]:
    """Give the one program of the run: it keeps nothing between two calls."""
    relay = Relay(_Nowhere(), tmp_path_factory.mktemp("relay"))
    yield relay.program
    relay.close()


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_windows(
    desktop_program: ToolProgram,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    served: list[Hyprland] = []
    folder = tmp_path_factory.mktemp("hyprland")
    numbers = itertools.count()

    class Windows(RustWindows):
        """The window tools of one test. Python lists no window."""

        def __init__(self, desktop: Desktop, **given: Any) -> None:  # ruff: ignore[any-type] - as `WindowOps` takes them
            super().__init__(desktop_program)
            windows.WindowOps.__init__(self, desktop, **given)
            own = folder / str(next(numbers))
            own.mkdir()
            self._served = Hyprland(desktop, own)
            served.append(self._served)

        @override
        def look(self, args: dict[str, Any]) -> Seen:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(rustdesktop.hyprland, "socket_path", lambda: self._served.path)
                patch.setattr(windows.WindowOps, "look", _python)
                return super().look(args)

    monkeypatch.setattr(test_pc_windows, "WindowOps", Windows)
    yield
    for one in served:
        one.close()


def _python(_ops: windows.WindowOps, args: dict[str, Any]) -> Seen:
    pytest.fail(f"the program did not list the windows of {args}")
