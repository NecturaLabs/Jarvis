"""The windows and programs Python finds, from the cases the Rust program is held to as well
(`contracts/cases/desktop.json`, `host-rs/tools-desktop/tests/cases.rs`)."""

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any, Final

import pytest

from jarvis.operations import OperationError
from jarvis_host.pc import crashrisk, hyprland
from jarvis_host.pc.crashrisk import may_be_game
from jarvis_host.pc.desktopapps import installed_apps, program_is_game
from jarvis_host.pc.processes import Window
from jarvis_host.pc.steamgames import steam_games
from jarvis_host.pc.windows import WindowOps

FILE: Final = Path(__file__).parent.parent / "contracts" / "cases" / "desktop.json"
CASES: Final[dict[str, Any]] = json.loads(FILE.read_text("utf-8"))


def _write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.replace("<root>", str(root)).encode())


@pytest.mark.parametrize("case", CASES["windows"])
def test_windows_are_listed_as_the_cases_say(
    case: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = {b"j/clients": case["clients"], b"j/monitors": case["monitors"]}
    monkeypatch.setattr(hyprland, "socket_path", lambda: Path("/nonexistent"))
    monkeypatch.setattr(hyprland, "ask", lambda _path, request, _limit: answers[request].encode())
    args = {} if case["workspace"] is None else {"workspace": case["workspace"]}

    if "failed" in case["answer"]:
        with pytest.raises(OperationError) as caught:
            WindowOps().look(args)
        assert str(caught.value) == case["answer"]["failed"]
        return
    seen = WindowOps().look(args)

    assert {
        "text": seen.text,
        "note": seen.note,
        "windows": [asdict(window) for window in seen.windows],
        "open": [[one.address, one.stable, one.klass, one.pid] for one in seen.open],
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
