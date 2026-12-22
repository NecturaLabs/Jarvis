"""The windows and programs Python finds, from the cases the Rust program is held to as well
(`contracts/cases/desktop.json`, `host-rs/tools-desktop/tests/cases.rs`)."""

import contextlib
import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

import pytest
from PIL import Image

from jarvis import contract
from jarvis.operations import OperationError, OperationRefusedError, request_scope
from jarvis_host.pc import crashrisk, hyprland
from jarvis_host.pc.crashrisk import may_be_game
from jarvis_host.pc.desktopapps import installed_apps, program_is_game
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.processes import Window
from jarvis_host.pc.screenshot import CaptureError, ScreenshotOps
from jarvis_host.pc.spawned import CallerSpawns, WindowId
from jarvis_host.pc.steamgames import steam_games
from jarvis_host.pc.windows import WindowOps

if TYPE_CHECKING:
    from collections.abc import Iterable

FILE: Final = Path(__file__).parent.parent / "contracts" / "cases" / "desktop.json"
CASES: Final[dict[str, Any]] = json.loads(FILE.read_text("utf-8"))


def _write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.replace("<root>", str(root)).encode())


class _Spawns(CallerSpawns):
    """Keeps which windows were said to be open."""

    open: list[list[object]] | None = None

    @override
    def keep_only(self, listed: Iterable[WindowId]) -> None:
        self.open = [[one.address, one.stable, one.klass, one.pid] for one in listed]


@pytest.mark.parametrize("case", CASES["windows"])
def test_windows_are_listed_as_the_cases_say(
    case: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = {b"j/clients": case["clients"], b"j/monitors": case["monitors"]}
    monkeypatch.setattr(hyprland, "socket_path", lambda: Path("/nonexistent"))
    monkeypatch.setattr(hyprland, "ask", lambda _path, request, _limit: answers[request].encode())
    args = {} if case["workspace"] is None else {"workspace": case["workspace"]}
    spawns = _Spawns()
    ops = WindowOps(spawns=spawns)

    if "failed" in case["answer"]:
        with pytest.raises(OperationError) as caught:
            ops.look(args)
        assert {"failed": str(caught.value), "open": spawns.open} == case["answer"]
        return
    seen = ops.look(args)

    assert {
        "text": seen.text,
        "note": seen.note,
        "windows": [asdict(window) for window in seen.windows],
        "open": spawns.open,
    } == case["answer"]


@pytest.mark.parametrize("case", CASES["programs"])
def test_programs_are_found_as_the_cases_say(
    case: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, case["files"])
    folders = [tmp_path / name for name in case["folders"]]
    monkeypatch.setattr(crashrisk, "application_dirs", lambda: folders)
    crashrisk.known_game.cache_clear()

    apps = {name: app.model_dump() for name, app in installed_apps(folders).items()}

    assert apps == case["installed"]
    for klass, game in case["games"]:
        assert program_is_game(klass, folders) is game, klass
    for klass, marked, spared in case["spared"]:
        assert may_be_game(Window(1, "", klass, game=marked)) is spared, klass


@pytest.mark.parametrize("case", CASES["steam"])
def test_steams_games_are_found_as_the_cases_say(case: dict[str, Any], tmp_path: Path) -> None:
    _write(tmp_path, case["files"])

    games = steam_games(tmp_path / name for name in case["roots"])

    assert {name: app.model_dump() for name, app in games.items()} == case["games"]


def test_files_that_are_too_large_are_passed_over(tmp_path: Path) -> None:
    entry = "[Desktop Entry]\nType=Application\nName=Editor\nExec=editor\n#"
    game = '"AppState"\n{\n"appid" "620"\n"name" "Portal"\n"StateFlags" "4"\n}\n'
    limits = contract.DESKTOP["limits"]
    for more, found in ((0, {"editor", "portal"}), (1, set[str]())):
        _write(
            tmp_path,
            {
                "a/editor.desktop": entry.ljust(limits["entry_bytes"] + more),
                "steamapps/appmanifest_620.acf": game.ljust(limits["steam_bytes"] + more),
            },
        )
        assert {*installed_apps([tmp_path / "a"]), *steam_games([tmp_path])} == found


@pytest.mark.parametrize(("caller", "may"), CASES["callers"])
def test_only_those_who_may_get_a_picture(caller: dict[str, Any], *, may: bool) -> None:
    with request_scope(foreign=False) as request:
        asks = replace(request, **caller)
        with contextlib.nullcontext() if may else pytest.raises(OperationRefusedError):
            refuse_unless_owner(asks, "ask", allow_delegated=True, allow_scheduled=True)


@pytest.mark.parametrize("case", CASES["screenshots"])
def test_pictures_are_those_of_the_cases(
    case: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers = {b"j/clients": case["clients"], b"j/monitors": case["monitors"]}
    monkeypatch.setattr(hyprland, "socket_path", lambda: Path("/nonexistent"))
    monkeypatch.setattr(hyprland, "ask", lambda _path, request, _limit: answers[request].encode())

    def capture(args: list[str]) -> bytes:
        picture = bytes.fromhex(case["pictures"].get(args[1] if args else "screen", ""))
        if not picture:
            raise CaptureError(contract.DESKTOP["said"]["screenshot"]["error"])
        return picture

    shots = ScreenshotOps(WindowOps(), tmp_path / "saved", capture=capture, copy=lambda _: True)
    if "failed" in case["answer"]:
        with pytest.raises(OperationError) as caught:
            shots.take(case["asked"])
        assert str(caught.value) == case["answer"]["failed"]
        assert not (tmp_path / "saved").exists()
        return
    taken = shots.take(case["asked"])

    with Image.open(taken.path) as saved:
        picture = saved.convert("RGB")
    assert taken.what == case["answer"]["what"]
    assert list(picture.size) == case["answer"]["size"]
    assert picture.tobytes().hex() == case["answer"]["pixels"]
