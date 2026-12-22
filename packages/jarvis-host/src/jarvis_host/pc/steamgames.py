"""The games installed through Steam, read from Steam's own library files, for `open_app`.

Steam lists its library folders in `steamapps/libraryfolders.vdf` and writes one
`appmanifest_<id>.acf` per installed app into each library's `steamapps` folder, both in Valve's
text KeyValues format. A game is started as Steam's own links do, `steam steam://rungameid/<id>`
(through `uwsm-app`, as Omarchy's menu starts a program), and its window is known by the class
Steam gives it, `steam_app_<id>`. Only fully installed apps count (`StateFlags` has bit 4), and
Steam's own tools (Proton, its Linux runtimes, the redistributables) are left out: they are apps
to Steam, but nothing to open.
"""

import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis import contract
from jarvis.config import AppConfig
from jarvis_host.pc.desktopapps import LAUNCH, MAX_NAME

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

log = logging.getLogger(__name__)

MAX_FILE_BYTES: Final[int] = contract.DESKTOP["limits"]["steam_bytes"]
MAX_GAMES: Final[int] = contract.DESKTOP["limits"]["games"]
GAME_LINK: Final[str] = contract.DESKTOP["game_link"]
INSTALLED = 4  # the `StateFlags` bit Steam sets once an app is fully installed
_PAIR = re.compile(r'^\s*"([^"\n]+)"\s+"([^"\n]*)"\s*$', re.MULTILINE)
_TOOLS: Final = re.compile(contract.DESKTOP["games"]["tools"])


def steam_roots(environ: Mapping[str, str] = os.environ) -> list[Path]:
    """Return where Steam keeps its files on Linux: its data folder, and the `~/.steam` link."""
    home = Path(environ.get("HOME") or Path.home())
    data_home = Path(environ.get("XDG_DATA_HOME") or home / ".local/share")
    return [data_home / "Steam", home / ".steam" / "steam"]


def steam_games(roots: Iterable[Path]) -> dict[str, AppConfig]:
    """Return each installed Steam game by its lowercase name, as `open_app` opens it."""
    games: dict[str, AppConfig] = {}
    for library in _libraries(roots):
        try:
            manifests = sorted((library / "steamapps").glob("appmanifest_*.acf"))
        except OSError:
            continue
        for path in manifests:
            found = _game(path)
            if found is not None and found[0] not in games:
                games[found[0]] = found[1]
                if len(games) >= MAX_GAMES:
                    return games
    return games


def _libraries(roots: Iterable[Path]) -> list[Path]:
    """Return every library folder the roots' `libraryfolders.vdf` names, each once."""
    seen: set[Path] = set()
    libraries: list[Path] = []
    for root in roots:
        listed = [root]
        text = _read(root / "steamapps" / "libraryfolders.vdf")
        if text is not None:
            listed += [Path(value) for key, value in _PAIR.findall(text) if key == "path"]
        for library in listed:
            try:
                real = library.resolve()
            except OSError:
                continue
            if real not in seen and (real / "steamapps").is_dir():
                seen.add(real)
                libraries.append(real)
    return libraries


def _game(path: Path) -> tuple[str, AppConfig] | None:
    """Read one app manifest; None for a tool, an unfinished install or an unreadable file."""
    text = _read(path)
    if text is None:
        return None
    fields: dict[str, str] = {}
    for key, value in _PAIR.findall(text):
        fields.setdefault(key, value)  # the app's own keys come first, before nested ones
    appid, name = fields.get("appid", ""), " ".join(fields.get("name", "").split())
    try:
        flags = int(fields.get("StateFlags", "0"))
    except ValueError:
        return None
    if not appid.isdigit() or not name or not flags & INSTALLED or _TOOLS.match(name):
        return None
    try:
        app = AppConfig(
            command=[*LAUNCH, "steam", f"{GAME_LINK}{appid}"],
            window=f"^steam_app_{appid}$",
        )
    except ValueError as exc:
        log.debug("a Steam app was left out: %s", exc)
        return None
    return name[:MAX_NAME].lower(), app


def _read(path: Path) -> str | None:
    """Return a small text file's contents, or None when it is missing, too large or not text."""
    try:
        with path.open("rb") as file:
            data = file.read(MAX_FILE_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_FILE_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None
