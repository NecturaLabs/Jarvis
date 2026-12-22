"""Which fullscreen windows are left alone: all but those known to be a program that is no game."""

from typing import TYPE_CHECKING

import pytest

from jarvis_host.pc import crashrisk, hyprland
from jarvis_host.pc.apps import HyprlandCompositor
from jarvis_host.pc.crashrisk import marked_game, may_be_game
from jarvis_host.pc.processes import Window, hyprland_windows
from jarvis_host.pc.windows import HyprlandDesktop

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - the PC's own programs stay out
def _programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Install an editor, a chat program, a native game and one that Wine starts."""
    entries = {
        "editor": "Name=Editor\nExec=editor\nCategories=Development;\nStartupWMClass=Editor-Main",
        "org.example.Chat": "Name=Chat\nExec=chat",
        "hidden-tool": "Name=Tool\nExec=tool\nNoDisplay=true",
        "chess": "Name=Chess\nExec=chess\nCategories=Game;BoardGame;",
        "launcher": "Name=Launcher\nExec=env WINEPREFIX=/x wine launcher.exe\nCategories=Utility;",
        "shortcut": "Name=Shortcut\nExec=steam steam://rungameid/620\nCategories=Utility;",
    }
    for name, body in entries.items():
        (tmp_path / f"{name}.desktop").write_text(
            f"[Desktop Entry]\nType=Application\n{body}\n", encoding="utf-8"
        )
    monkeypatch.setattr(crashrisk, "application_dirs", lambda: [tmp_path, tmp_path / "missing"])
    crashrisk.known_game.cache_clear()  # another test's programs are not this one's


@pytest.mark.parametrize(
    "klass", ["Editor-Main", "editor", "org.example.Chat", "chat", "hidden-tool"]
)
def test_an_installed_program_that_is_no_game_is_not_spared(klass: str) -> None:
    # 2026-12-09: a fullscreen editor counted as a game, so nothing opened on any workspace.
    assert not may_be_game(Window(1, "", klass))


@pytest.mark.parametrize("klass", ["org.omarchy.btop", "chrome-example.com__-Default"])
def test_omarchys_terminals_and_web_apps_are_not_spared(klass: str) -> None:
    assert not may_be_game(Window(1, "", klass))


@pytest.mark.parametrize("klass", ["chess", "launcher", "shortcut"])
def test_an_installed_game_and_what_wine_or_steam_starts_are_spared(klass: str) -> None:
    assert may_be_game(Window(1, "", klass))


@pytest.mark.parametrize("klass", ["", "unheard-of", "steam_app_620", "gamescope", "Game.EXE"])
def test_a_window_whose_program_is_not_known_is_spared(klass: str) -> None:
    assert may_be_game(Window(1, "", klass))


def test_a_windows_program_is_spared_though_an_entry_names_its_class(tmp_path: Path) -> None:
    (tmp_path / "tool.exe.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Tool\nExec=tool\n", encoding="utf-8"
    )

    assert may_be_game(Window(1, "", "tool.exe"))


@pytest.mark.parametrize("marks", [{"tags": ["shown", "game*"]}, {"contentType": "game"}])
def test_a_window_hyprland_lists_as_a_game_is_spared_whatever_its_class(
    marks: dict[str, object], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Omarchy tags game windows, a native one included whose entry names no category.
    client: dict[str, object] = {
        "address": "0x1",
        "mapped": True,
        "class": "editor",
        "workspace": {"name": "3"},
        "fullscreen": 2,
        **marks,
    }
    monkeypatch.setattr(hyprland, "listing", lambda *_: [client])
    monkeypatch.setattr(hyprland, "socket_path", lambda: tmp_path)

    read = [
        *HyprlandCompositor.windows(),
        *HyprlandDesktop.windows(),
        *hyprland_windows(),
    ]

    assert [may_be_game(window) for window in read] == [True, True, True]


@pytest.mark.parametrize("tags", [None, "game", [], ["game-launcher*", 3]])
def test_other_tags_mark_no_game(tags: object) -> None:
    assert not marked_game({"tags": tags, "contentType": "none"})


def test_a_renamed_workspace_is_known_by_its_number(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Hyprland 0.57 lists a workspace by its address, and `name` is what the owner called it.
    # Read by name, a fullscreen game there was missed and a window could be moved beside it.
    place = {"address": "3", "id": 3, "type": "normal", "name": "play"}
    game: dict[str, object] = {"class": "a_game", "address": "0x1", "mapped": True, "fullscreen": 2}
    game["workspace"] = place
    monitor: dict[str, object] = {"id": 0, "name": "DP-1", "x": 0, "y": 0, "width": 9, "height": 9}
    monitor |= {"scale": 1.0, "activeWorkspace": place, "specialWorkspace": {"address": ""}}
    answers = {b"j/clients": [game], b"j/monitors": [monitor]}
    monkeypatch.setattr(hyprland, "listing", lambda request, *_: answers[request])
    monkeypatch.setattr(hyprland, "socket_path", lambda: tmp_path)

    assert [window.workspace for window in HyprlandCompositor.windows()] == ["3"]
    assert [window.workspace for window in HyprlandDesktop.windows()] == ["3"]
    assert [window.workspace for window in hyprland_windows()] == ["3"]
    assert HyprlandCompositor.showing() == {"3"}
    assert [(m.workspace, m.special) for m in HyprlandDesktop.monitors()] == [("3", "")]
