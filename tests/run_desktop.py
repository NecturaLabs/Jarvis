"""The tools of the desktop over the program `jarvis-tools`, on a desktop that a test makes up.

The program's test build (`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed`) meets a
test's own windows on a private socket, as Hyprland serves its own, small scripts in place of `grim`
and `wl-copy`, and files that say which programs are installed. So it never meets the desktop of the
PC. It waits for real, and a test's clock goes on with it. A test that has the program do something
is skipped without that build. A test module lists the fixture `pc_programs` in its `__all__`.
"""

from __future__ import annotations

import base64
import itertools
import json
import random
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol, cast, override

import pytest
from rust_relay import RELAYED, Nowhere, Relay, World

from jarvis.operations import OperationError
from jarvis_host.pc import apps, screenshot, windows
from jarvis_host.pc.spawned import SPAWNS, WindowId
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from datetime import datetime

    from jarvis.config import AppConfig
    from jarvis.operations import Result
    from jarvis.pictures import PictureCache
    from jarvis_host.pc.spawned import CallerSpawns
    from jarvis_host.pc.windows import Win

# An editor that is installed, and no game.
EDITOR: Final = "[Desktop Entry]\nType=Application\nName=An Editor\n"
GAME: Final = "steam://rungameid/"


class CaptureError(Exception):
    """A test's `grim` takes no picture."""


@dataclass(frozen=True, slots=True)
class Monitor:
    """One monitor: its place in the layout, its scale and the workspaces it shows now."""

    id: int
    name: str
    x: int
    y: int
    width: int  # in layout units (pixels divided by the scale)
    height: int
    focused: bool
    workspace: str
    special: str  # the special workspace shown over it, "" when none
    scale: float = 1.0


@dataclass(frozen=True, slots=True)
class Placed:
    """One window as `open_app` looks at it: its address, workspace name, class and title."""

    address: str
    workspace: str
    klass: str
    title: str
    fullscreen: bool = False
    game: bool = False  # Hyprland lists it as one
    pid: int = 0
    stable: str = ""  # Hyprland's stable id, "" when it gave none

    @property
    def identity(self) -> WindowId:
        """What tells this window apart from a later one at the same address."""
        return WindowId(self.address, self.stable, self.klass, self.pid)


class Desktop(Protocol):
    """What a test says of its compositor."""

    def windows(self) -> list[Win]:
        """Return the windows, or raise `OperationError` when they cannot be read."""
        ...

    def monitors(self) -> list[Monitor]:
        """Return the monitors, or raise `OperationError`."""
        ...

    def run(self, lua: str) -> bool:
        """Do what Hyprland is told; True when it took it."""
        ...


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


@dataclass(frozen=True, slots=True)
class Disk:
    """One file system: the name it is shown by, and its size and use in bytes."""

    name: str
    total: int
    used: int


class _NeedsBuild(ToolProgram):
    """Stands where the test build is missing: a test that asks it is skipped."""

    @override
    def call(self, name: str, args: dict[str, Any], **_given: Any) -> dict[str, Any]:
        pytest.skip(f"needs the program's test build (JARVIS_TOOLS_RELAYED) for {name}")


@dataclass
class Pc:
    """What the program is told of the PC of the test at work, and what serves it."""

    folder: Path = Path("/nonexistent")
    program: ToolProgram | None = None
    pause: Callable[[float], None] = time.sleep  # what happens while something is measured
    disks: dict[str, Disk] = field(default_factory=dict[str, Disk])
    ends: list[Callable[[], None]] = field(default_factory=list["Callable[[], None]"])

    def wait(self, seconds: float) -> None:
        """Have happen what does while something is measured."""
        self.pause(seconds)

    def space(self, folder: str) -> tuple[int, int] | None:
        """Return the bytes of a folder's disk: all, and used."""
        disk = self.disks.get(folder)
        return None if disk is None else (disk.total, disk.used)


PC: Final = Pc()
_COUNT = itertools.count()


def own_folder() -> Path:
    """Return a new folder of the test."""
    folder = PC.folder / str(next(_COUNT))
    folder.mkdir()
    return folder


def program() -> ToolProgram:
    """Return the one program of the test: it keeps nothing between two calls."""
    if PC.program is None and RELAYED:
        world = World(
            now=time.monotonic,
            sleep=time.sleep,
            rng=random.SystemRandom(),
            pause=PC.wait,
            space=PC.space,
        )
        relay = Relay(Nowhere(), own_folder(), world)
        PC.program = relay.program
        PC.ends.append(relay.close)
    return PC.program or _NeedsBuild(Path("/nonexistent"))


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - each test of the module asks it
def pc_programs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """End what serves the PC of one test after it."""
    PC.folder, PC.pause = tmp_path_factory.mktemp("pc"), time.sleep
    yield
    while PC.ends:
        PC.ends.pop()()
    PC.program = None
    PC.disks.clear()


def _placed(w: Placed) -> dict[str, object]:
    """Return a window as Hyprland lists it."""
    return {
        "address": w.address,
        "workspace": {"address": w.workspace, "name": w.workspace},
        "class": w.klass,
        "title": w.title,
        "pid": w.pid,
        "fullscreen": 2 if w.fullscreen else 0,
        "tags": ["game"] if w.game else [],
        "stableId": w.stable,
    }


class Compositor(Hyprland):
    """Answers for a test's `FakeHyprland`, and tells it what Hyprland is told to do."""

    @override
    def _answer(self, asked: str) -> str:
        fake: Any = self._desktop
        try:
            if asked == "j/clients":
                return json.dumps([_placed(w) for w in fake.windows()])
            if asked == "j/monitors":
                shown = [{"address": name, "name": name} for name in fake.showing()]
                return json.dumps([{"activeWorkspace": one} for one in shown or [{}]])
        except OperationError:
            return ""
        told = asked.removeprefix("eval ")
        return "ok" if told != asked and fake.run(told) else "error: no"


def _install(folder: Path, installed: Mapping[str, AppConfig]) -> None:
    """Write the files that say that these programs are installed, and a hidden editor's."""
    entries, games = folder / "entries", folder / "steam" / "steamapps"
    entries.mkdir()
    games.mkdir(parents=True)
    kind = "[Desktop Entry]\nType=Application\n"
    (entries / "editor.desktop").write_text(f"{kind}Name=An Editor\nNoDisplay=true\n")
    for name, app in installed.items():
        started = app.command[-1]
        if started.startswith(GAME):
            number = started.removeprefix(GAME)
            fields = {"appid": number, "name": name, "StateFlags": "4"}
            lines = "\n".join(f'"{key}" "{value}"' for key, value in fields.items())
            (games / f"appmanifest_{number}.acf").write_text(f'"AppState"\n{{\n{lines}\n}}\n')
        else:
            (entries / started).write_text(f"{kind}Name={name}\n")


class _At(ToolProgram):
    """The program of the test, told of the test's own desktop whatever Jarvis tells it."""

    def __init__(self, **place: object) -> None:
        super().__init__(Path("/nonexistent"))
        self._place = place

    @override
    def call(
        self,
        name: str,
        args: dict[str, Any],
        *,
        setting: dict[str, Any] | None = None,
        **given: Any,
    ) -> dict[str, Any] | None:
        return program().call(name, args, setting={**(setting or {}), **self._place}, **given)


class WindowOps(windows.WindowOps):
    """The window tools of one test, with an editor installed that is no game."""

    def __init__(
        self,
        desktop: Desktop,
        *,
        spawns: CallerSpawns = SPAWNS,
        **_time: object,  # a test's clock: the program waits for real
    ) -> None:
        """Serve `desktop`."""
        folder = own_folder()
        (folder / "editor.desktop").write_text(EDITOR, encoding="utf-8")
        served = Hyprland(desktop, folder)
        PC.ends.append(served.close)
        self.desktop, self.socket = desktop, served.path
        place = {"socket": str(served.path), "entries": [str(folder)], "steam": []}
        super().__init__(_At(**place), spawns=spawns)


class ScreenshotOps(screenshot.ScreenshotOps):
    """`pc_screenshot` of one test, at the time that `now` tells."""

    def __init__(  # ruff: ignore[too-many-parameters] - what a test says of its screen
        self,
        its: WindowOps,
        folder: Path,
        *,
        shown_pictures: PictureCache | None = None,
        capture: Callable[[list[str]], bytes],
        copy: Callable[[bytes], bool],
        now: Callable[[], datetime],
    ) -> None:
        """Have `capture` stand for `grim`, and `copy` for `wl-copy`."""
        path = own_folder()
        PC.ends.append(Programs(path, capture, copy).close)
        place = {"socket": str(its.socket), "environment": {"PATH": str(path)}}
        super().__init__(_At(**place), its, folder, shown_pictures=shown_pictures, now=now)


def _on(fake: object, installed: Mapping[str, AppConfig]) -> _At:
    """Return the program on a test's desktop with these programs installed."""
    folder = own_folder()
    _install(folder, installed)
    served = Compositor(cast("Any", fake), folder)
    PC.ends.append(served.close)
    return _At(
        socket=str(served.path),
        entries=[str(folder / "entries")],
        steam=[str(folder / "steam")],
    )


class AppOps(apps.AppOps):
    """`open_app` of one test. Its clock goes on by as much as the program took."""

    def __init__(  # ruff: ignore[too-many-parameters] - what a test says of its PC
        self,
        listed: Mapping[str, AppConfig],
        fake: object,
        *,
        clock: Any = None,  # ruff: ignore[any-type] - a test's own
        sleep: object = None,
        spawns: CallerSpawns = SPAWNS,
        installed: Callable[[], Mapping[str, AppConfig]] | None = None,
    ) -> None:
        """Serve `fake`."""
        del sleep
        at = _on(fake, {} if installed is None else installed())
        super().__init__(at, listed, installed=installed is not None, spawns=spawns)
        self._time = clock

    @override
    def open_app(self, args: dict[str, Any]) -> Result:
        began = time.monotonic()
        try:
            return super().open_app(args)
        finally:
            if self._time is not None:
                self._time.now += time.monotonic() - began


class PageOps(apps.PageOps):
    """`open_url` of one test."""

    def __init__(self, address: Callable[[dict[str, Any]], str], fake: object) -> None:
        """Serve `fake`."""
        super().__init__(_on(fake, {}), address)
