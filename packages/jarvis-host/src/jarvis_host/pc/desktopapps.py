"""The programs installed on this PC, read from their desktop entries, for `open_app`.

A desktop entry (the freedesktop.org Desktop Entry Specification) names an installed program
the way the app launcher shows it. Jarvis starts one as Omarchy's menu does, with
`uwsm-app -- <entry id>`, and knows its window by the entry's `StartupWMClass`, or else by the
entry id. Hidden entries (`NoDisplay`, `Hidden`) and anything but an application are left out.
An entry in the owner's own folder hides one of the same id from the system's, as the spec says.
"""

import configparser
import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Final, override

from jarvis import contract
from jarvis.config import AppConfig

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

log = logging.getLogger(__name__)

MAX_ENTRIES: Final[int] = contract.DESKTOP["limits"]["entries"]
MAX_ENTRY_BYTES: Final[int] = contract.DESKTOP["limits"]["entry_bytes"]
MAX_NAME: Final[int] = contract.DESKTOP["limits"]["name"]
LAUNCH: Final = tuple(contract.DESKTOP["launch"])  # what starts a program, before its own name
_SECTION = "Desktop Entry"
_GAME_RUNNER: Final = re.compile(contract.DESKTOP["games"]["runner"])


def application_dirs(environ: Mapping[str, str] = os.environ) -> list[Path]:
    """Return the folders desktop entries live in, the owner's own first (XDG Base Directory)."""
    home = Path(environ.get("HOME") or Path.home())
    data_home = Path(environ.get("XDG_DATA_HOME") or home / ".local/share")
    data_dirs = (environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    return [data_home / "applications", *(Path(d) / "applications" for d in data_dirs if d)]


def installed_apps(dirs: Iterable[Path]) -> dict[str, AppConfig]:
    """Return each launchable installed program by its lowercase name, as `open_app` opens it."""
    seen_ids: set[str] = set()
    apps: dict[str, AppConfig] = {}
    count = 0
    for folder in dirs:
        try:
            paths = sorted(folder.rglob("*.desktop"))
        except OSError:
            continue
        for path in paths:
            entry_id = "-".join(path.relative_to(folder).parts)
            if entry_id in seen_ids:
                continue  # the owner's own entry of that id wins
            seen_ids.add(entry_id)
            count += 1
            if count > MAX_ENTRIES:
                return apps
            found = _entry(path, entry_id)
            if found is not None and found[0] not in apps:
                apps[found[0]] = found[1]
    return apps


class _Parser(configparser.ConfigParser):
    """A parser that keeps a key's case, as the spec's keys are case-sensitive."""

    @override
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def _section(path: Path) -> configparser.SectionProxy | None:
    """Return the entry's `[Desktop Entry]` group; None for a file too big or unreadable."""
    try:
        if path.stat().st_size > MAX_ENTRY_BYTES:
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    parser = _Parser(interpolation=None, strict=False)
    try:
        parser.read_string(text)
    except configparser.Error:
        return None
    return parser[_SECTION] if parser.has_section(_SECTION) else None


def _entry(path: Path, entry_id: str) -> tuple[str, AppConfig] | None:
    """Read one desktop entry; None for one that is hidden, unreadable or not an application."""
    entry = _section(path)
    if entry is None:
        return None
    hidden = {entry.get(k, "").strip().lower() for k in ("NoDisplay", "Hidden")}
    name = " ".join(entry.get("Name", "").split())
    if entry.get("Type", "").strip() != "Application" or "true" in hidden or not name:
        return None
    stem = entry_id.removesuffix(".desktop")
    klass = entry.get("StartupWMClass", "").strip()
    names = {klass} if klass else {stem, stem.rsplit(".", 1)[-1]}
    window = "^(?:" + "|".join(sorted(re.escape(n) for n in names if n)) + ")$"
    try:
        app = AppConfig(command=[*LAUNCH, entry_id], window=window)
    except ValueError as exc:
        log.debug("a desktop entry was left out: %s", exc)
        return None
    return name[:MAX_NAME].lower(), app


def program_is_game(klass: str, dirs: Iterable[Path]) -> bool | None:
    """Return whether the installed program whose windows have class `klass` is a game.

    The program is the one whose entry has that `StartupWMClass` or entry id, entries no menu
    shows included. None: no entry is, so it is not known. A game is one in the `Game` category, or
    one Wine or Steam starts.
    """
    wanted = klass.casefold()
    found: bool | None = None
    for count, path in enumerate(_entry_paths(dirs)):
        if count >= MAX_ENTRIES:
            break
        named = wanted in {path.stem.casefold(), path.stem.rsplit(".", 1)[-1].casefold()}
        entry = _section(path)
        if entry is None or not (
            named or entry.get("StartupWMClass", "").strip().casefold() == wanted
        ):
            continue
        command = entry.get("Exec", "").casefold()
        if "Game" in entry.get("Categories", "").split(";") or _GAME_RUNNER.search(command):
            return True
        found = False
    return found


def _entry_paths(dirs: Iterable[Path]) -> Iterator[Path]:
    """Yield every desktop entry in `dirs`; a folder that cannot be read has none."""
    for folder in dirs:
        try:
            yield from sorted(folder.rglob("*.desktop"))
        except OSError:
            continue
