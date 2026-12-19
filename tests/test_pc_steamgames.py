"""The games installed through Steam, read from Steam's library files for `open_app`."""

from typing import TYPE_CHECKING

from jarvis_host.pc.steamgames import steam_games

if TYPE_CHECKING:
    from pathlib import Path


def _manifest(library: Path, appid: str, name: str, flags: str = "4") -> None:
    apps = library / "steamapps"
    apps.mkdir(parents=True, exist_ok=True)
    (apps / f"appmanifest_{appid}.acf").write_text(
        '"AppState"\n{\n'
        f'\t"appid"\t\t"{appid}"\n'
        '\t"universe"\t\t"1"\n'
        f'\t"name"\t\t"{name}"\n'
        f'\t"StateFlags"\t\t"{flags}"\n'
        '\t"UserConfig"\n\t{\n\t\t"name"\t\t"not the name"\n\t}\n'
        "}\n",
        encoding="utf-8",
    )


def _steam(tmp_path: Path, *libraries: Path) -> Path:
    root = tmp_path / "Steam"
    (root / "steamapps").mkdir(parents=True)
    folders = "".join(
        f'\t"{n}"\n\t{{\n\t\t"path"\t\t"{lib}"\n\t\t"apps"\n\t\t{{\n\t\t}}\n\t}}\n'
        for n, lib in enumerate([root, *libraries])
    )
    (root / "steamapps" / "libraryfolders.vdf").write_text(
        f'"libraryfolders"\n{{\n{folders}}}\n', encoding="utf-8"
    )
    return root


def test_installed_games_in_every_library_open_through_steam(tmp_path: Path) -> None:
    # 2026-12-09: asked to launch a game through Steam, Jarvis could only offer to open Steam:
    # a game Steam installs has no launcher entry unless the owner makes a shortcut.
    other = tmp_path / "games"
    root = _steam(tmp_path, other)
    _manifest(root, "620", "Portal 2")
    _manifest(other, "1145360", "Hades")

    games = steam_games([root])

    assert sorted(games) == ["hades", "portal 2"]
    hades = games["hades"]
    assert hades.command == ["uwsm-app", "--", "steam", "steam://rungameid/1145360"]
    assert hades.window == "^steam_app_1145360$"


def test_steams_own_tools_and_unfinished_installs_are_left_out(tmp_path: Path) -> None:
    root = _steam(tmp_path)
    _manifest(root, "1493710", "Proton Experimental")
    _manifest(root, "1628350", "Steam Linux Runtime 3.0 (sniper)")
    _manifest(root, "228980", "Steamworks Common Redistributables")
    _manifest(root, "70", "Half-Life", flags="1026")  # still downloading
    _manifest(root, "400", "Portal")

    assert sorted(steam_games([root])) == ["portal"]


def test_no_steam_or_a_broken_file_gives_no_games(tmp_path: Path) -> None:
    root = _steam(tmp_path)
    (root / "steamapps" / "appmanifest_9.acf").write_bytes(b"\xff\xfe not text")
    _manifest(root, "x1", "Not An Id")

    assert steam_games([tmp_path / "nowhere"]) == {}
    assert steam_games([root]) == {}


def test_a_library_listed_twice_is_read_once(tmp_path: Path) -> None:
    root = _steam(tmp_path, tmp_path / "Steam")
    _manifest(root, "400", "Portal")

    assert list(steam_games([root, root])) == ["portal"]
