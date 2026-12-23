"""Runs the tests of `open_app` and `open_url` with the Rust program at work (ADR 0072).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_apps_plugin
tests/test_pc_apps.py`. A test's own windows are served on a private socket, which also takes what
Hyprland is told to do, so nothing is opened on the PC. The program reads the installed programs
from files made of the ones the test names. It waits for real, and a test's clock goes on with it. A
call that it has no answer for fails the test, where Jarvis would go on in Python.
"""

import itertools
import json
import time
from typing import TYPE_CHECKING, Any, override

import pytest
import test_pc_apps
from rust_desktop_plugin import Hyprland, desktop_program

from jarvis.operations import OperationError
from jarvis_host.pc import apps, rustdesktop
from jarvis_host.pc.rustdesktop import RustApps, RustPages

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from jarvis.config import AppConfig
    from jarvis.operations import Result
    from jarvis_host.pc.apps import Placed
    from jarvis_host.pc.spawned import CallerSpawns
    from jarvis_host.toolprogram import ToolProgram

__all__ = ["desktop_program"]  # the fixture, which pytest finds here
GAME = "steam://rungameid/"


def _client(w: Placed) -> dict[str, object]:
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
                return json.dumps([_client(w) for w in fake.windows()])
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


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_apps(  # ruff: ignore[complex-structure] - the two tools, as each test makes them
    desktop_program: ToolProgram,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    served: list[Hyprland] = []
    folder = tmp_path_factory.mktemp("apps")
    numbers = itertools.count()

    def serve(fake: Any, installed: Mapping[str, AppConfig]) -> tuple[Path, Path]:  # ruff: ignore[any-type] - a test's own
        own = folder / str(next(numbers))
        own.mkdir()
        _install(own, installed)
        served.append(Compositor(fake, own))
        return own, served[-1].path

    def at_work(own: Path, link: Path) -> pytest.MonkeyPatch:
        patch = pytest.MonkeyPatch()
        patch.setattr(rustdesktop.hyprland, "socket_path", lambda: link)
        patch.setattr(rustdesktop, "application_dirs", lambda: [own / "entries"])
        patch.setattr(rustdesktop, "steam_roots", lambda: [own / "steam"])
        for ops, names in (
            (apps.AppOps, ("bind", "open_app")),
            (apps.PageOps, ("hand_over",)),
        ):
            for name in names:
                patch.setattr(ops, name, _python)
        return patch

    class Apps(RustApps):
        """`open_app` of one test. Python opens nothing."""

        def __init__(  # ruff: ignore[too-many-parameters] - as `AppOps` takes them
            self,
            listed: Mapping[str, AppConfig],
            fake: object,
            *,
            clock: Any = None,  # ruff: ignore[any-type] - a test's own
            sleep: object = None,
            spawns: CallerSpawns = apps.SPAWNS,
            installed: Callable[[], Mapping[str, AppConfig]] | None = None,
        ) -> None:
            del sleep
            super().__init__(desktop_program, listed, installed=installed, spawns=spawns)
            self._time = clock
            self._own = serve(fake, {} if installed is None else installed())

        @override
        def bind(self, args: dict[str, Any]) -> dict[str, Any]:
            patch = at_work(*self._own)
            try:
                return super().bind(args)
            finally:
                patch.undo()

        @override
        def open_app(self, args: dict[str, Any]) -> Result:
            patch, began = at_work(*self._own), time.monotonic()
            try:
                return super().open_app(args)
            finally:
                patch.undo()
                if self._time is not None:
                    self._time.now += time.monotonic() - began

    class Pages(RustPages):
        """`open_url` of one test. Python opens nothing."""

        def __init__(self, address: Callable[[dict[str, Any]], str], fake: object) -> None:
            super().__init__(desktop_program, address)
            self._own = serve(fake, {})

        @override
        def hand_over(self, url: str) -> str:
            patch = at_work(*self._own)
            try:
                return super().hand_over(url)
            finally:
                patch.undo()

    monkeypatch.setattr(test_pc_apps, "AppOps", Apps)
    monkeypatch.setattr(test_pc_apps, "PageOps", Pages)
    yield
    for one in served:
        one.close()


def _python(_ops: object, args: object) -> Any:  # ruff: ignore[any-type] - never returns
    pytest.fail(f"the program did not do {args}")
