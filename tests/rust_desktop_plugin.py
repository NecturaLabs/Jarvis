"""Runs the tests of the window tools with the Rust program at work (ADR 0072).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_desktop_plugin
tests/test_pc_windows.py tests/test_pc_screenshot.py`. A test's own windows are served on a private
socket, as Hyprland serves its own, and small scripts stand in for `grim` and `wl-copy`, so the
program never meets the desktop of the PC. A call that it has no answer for fails the test, where
Jarvis would go on in Python.
"""

import base64
import contextlib
import itertools
import json
import socket
import sys
import threading
from typing import TYPE_CHECKING, Any, override

import pytest
import test_pc_screenshot
import test_pc_windows
from rust_relay import Relay

from jarvis.operations import OperationError
from jarvis_host.pc import rustdesktop, screenshot, windows
from jarvis_host.pc.rustdesktop import RustScreenshots, RustWindows
from jarvis_host.pc.screenshot import CaptureError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from datetime import datetime
    from pathlib import Path

    from jarvis.operations import Result
    from jarvis.pictures import PictureCache
    from jarvis_host.pc.screenshot import Taken
    from jarvis_host.pc.windows import Desktop, Monitor, Seen, Win
    from jarvis_host.toolprogram import ToolProgram


# An editor that is installed, and no game.
EDITOR = "[Desktop Entry]\nType=Application\nName=An Editor\n"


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
                case _ if (told := asked.removeprefix("eval ")) != asked:
                    return "ok" if self._desktop.run(told) else "error: no"
                case _:
                    return "unknown request"
        except OperationError:
            return ""


_STAND_IN = f"""#!{sys.executable} -IS
import base64, json, os, socket, sys
link = socket.socket(socket.AF_UNIX)
link.connect(os.path.join(os.path.dirname(__file__), "link"))
data = sys.stdin.buffer.read() if NAME == "wl-copy" else b""
said = dict(name=NAME, args=sys.argv[1:], data=base64.b64encode(data).decode())
link.sendall(json.dumps(said).encode() + b"\\n")
answer = json.loads(link.makefile().readline())
sys.stdout.buffer.write(base64.b64decode(answer["data"]))
sys.exit(answer["status"])
"""


class Programs:
    """`grim` and `wl-copy` for one test, in a folder for `PATH`: what they do is the test's."""

    def __init__(
        self, folder: Path, capture: Callable[[list[str]], bytes], copy: Callable[[bytes], bool]
    ) -> None:
        """Write the scripts and listen for them."""
        super().__init__()
        self._capture, self._copy = capture, copy
        for name in ("grim", "wl-copy"):
            script = folder / name
            script.write_text(_STAND_IN.replace("NAME", repr(name)), encoding="utf-8")
            script.chmod(0o700)
        self._server = socket.socket(socket.AF_UNIX)
        self._server.bind(str(folder / "link"))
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
            with stream, stream.makefile("rw") as lines:
                said = json.loads(lines.readline())
                lines.write(json.dumps(self._answer(said)) + "\n")

    def _answer(self, said: dict[str, Any]) -> dict[str, object]:
        if said["name"] == "wl-copy":
            if said["args"] != ["--type", "image/png"]:
                return {"status": 2, "data": ""}
            return {"status": 0 if self._copy(base64.b64decode(said["data"])) else 1, "data": ""}
        match said["args"]:
            case ["-t", "png", *what, "-"]:
                pass
            case _:
                return {"status": 2, "data": ""}
        try:
            data = self._capture(what)
        except CaptureError:
            return {"status": 1, "data": ""}
        return {"status": 0, "data": base64.b64encode(data).decode()}


@pytest.fixture(scope="session")
def desktop_program(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ToolProgram]:
    """Give the one program of the run: it keeps nothing between two calls."""
    relay = Relay(_Nowhere(), tmp_path_factory.mktemp("relay"))
    yield relay.program
    relay.close()


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_windows(  # ruff: ignore[complex-structure] - the tools, as each test makes them
    desktop_program: ToolProgram,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    served: list[Hyprland | Programs] = []
    folder = tmp_path_factory.mktemp("hyprland")
    numbers = itertools.count()

    class Windows(RustWindows):
        """The window tools of one test. Python lists no window."""

        def __init__(self, desktop: Desktop, **given: Any) -> None:  # ruff: ignore[any-type] - as `WindowOps` takes them
            super().__init__(desktop_program)
            windows.WindowOps.__init__(self, desktop, **given)
            own = folder / str(next(numbers))
            own.mkdir()
            self.served = Hyprland(desktop, own)
            served.append(self.served)
            (own / "editor.desktop").write_text(EDITOR, encoding="utf-8")
            self._entries = own

        @contextlib.contextmanager
        def _at_work(self, name: str) -> Generator[None]:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(rustdesktop.hyprland, "socket_path", lambda: self.served.path)
                patch.setattr(rustdesktop, "application_dirs", lambda: [self._entries])
                patch.setattr(rustdesktop, "steam_roots", list)
                patch.setattr(windows.WindowOps, name, _python)
                yield

        @override
        def look(self, args: dict[str, Any]) -> Seen:
            with self._at_work("look"):
                return super().look(args)

        @override
        def bind(self, args: dict[str, Any]) -> dict[str, Any]:
            with self._at_work("bind"):
                return super().bind(args)

        @override
        def act(self, args: dict[str, Any]) -> Result:
            with self._at_work("act"):
                return super().act(args)

        @override
        def bind_close(self, args: dict[str, Any]) -> dict[str, Any]:
            with self._at_work("bind_close"):
                return super().bind_close(args)

        @override
        def close(self, args: dict[str, Any]) -> Result:
            with self._at_work("close"):
                return super().close(args)

    class Screenshots(RustScreenshots):
        """The screenshots of one test. Python takes none."""

        def __init__(  # ruff: ignore[too-many-parameters] - as `ScreenshotOps` takes them
            self,
            its: Windows,
            place: Path,
            *,
            shown_pictures: PictureCache | None = None,
            capture: Callable[[list[str]], bytes],
            copy: Callable[[bytes], bool],
            now: Callable[[], datetime],
        ) -> None:
            super().__init__(desktop_program, its, place, shown_pictures=shown_pictures)
            self._now = now
            self._socket = its.served.path
            self._path = folder / f"path-{next(numbers)}"
            self._path.mkdir()
            served.append(Programs(self._path, capture, copy))

        @override
        def take(self, args: dict[str, Any]) -> Taken:
            with pytest.MonkeyPatch.context() as patch:
                patch.setenv("PATH", str(self._path))
                patch.setattr(rustdesktop.hyprland, "socket_path", lambda: self._socket)
                patch.setattr(screenshot.ScreenshotOps, "take", _python)
                return super().take(args)

    monkeypatch.setattr(test_pc_windows, "WindowOps", Windows)
    monkeypatch.setattr(test_pc_screenshot, "WindowOps", Windows)
    monkeypatch.setattr(test_pc_screenshot, "ScreenshotOps", Screenshots)
    yield
    for one in served:
        one.close()


def _python(_ops: object, args: dict[str, Any]) -> Any:  # ruff: ignore[any-type] - never returns
    pytest.fail(f"the program did not do {args}")
