"""The record of what the installer, `jarvisctl setup` and `jarvisctl update --auto on` created.

`jarvisctl uninstall` goes by this record (ADR 0019): it removes the user units by name, the
environment the installer synced and the `jarvisctl` command link it made in `~/.local/bin`. The
model folders Jarvis made are listed too, and stay. The record is a private file in the state
folder; an install from before it has none, and `jarvisctl uninstall` then falls back on the known
names.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from jarvis import paths
from jarvis.secretfile import read_private, write_private_json
from jarvis_host.services import said

VERSION = 1


class RecordError(ValueError):
    """The install record cannot be read or does not hold what Jarvis writes there."""


def link_file() -> Path:
    """Return the installer's command path under ~/.local/bin."""
    return Path.home() / ".local" / "bin" / "jarvisctl"


def real_place(path: Path) -> Path:
    """Return `path` with the links on the way to it followed, but not one at its own name.

    A checkout reached through a linked folder has two paths, and this is the same for both.
    """
    return path.parent.resolve() / path.name


def record_file() -> Path:
    """Return the install record, `installed.json` in the state folder."""
    return paths.state_dir() / "installed.json"


@dataclass(frozen=True, slots=True)
class Installed:
    """What one install created: unit names, the environment, the command link, model folders."""

    units: tuple[str, ...] = ()
    venv: Path | None = None
    link: Path | None = None
    folders: tuple[Path, ...] = ()

    def as_json(self) -> dict[str, object]:
        """Return the record as the file holds it."""
        return {
            "version": VERSION,
            "units": list(self.units),
            "venv": str(self.venv or ""),
            "link": str(self.link or ""),
            "folders": [str(folder) for folder in self.folders],
        }


def _path(value: object, key: str) -> Path | None:
    if not value:
        return None
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise RecordError(said("record_path", path=record_file(), key=key))
    return Path(value)


def _texts(value: object, key: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(v, str) for v in cast("list[object]", value)
    ):
        raise RecordError(said("record_names", path=record_file(), key=key))
    return cast("list[str]", value)


def read() -> Installed | None:
    """Return the install record, or None when there is none (an install from before it).

    Raises:
        RecordError: the file is not a private file of the owner's, or not a record this
            release writes.
    """
    try:
        text = read_private(record_file())
    except OSError as exc:
        raise RecordError(said("record_unread", why=exc)) from exc
    if text is None:
        return None
    try:
        loaded: object = json.loads(text)
    except ValueError as exc:
        raise RecordError(said("record_no_json", path=record_file(), why=exc)) from exc
    data = cast("dict[str, object]", loaded) if isinstance(loaded, dict) else {}
    if data.get("version") != VERSION:
        raise RecordError(said("record_version", path=record_file(), version=VERSION))
    folders = [_path(f, "folders") for f in _texts(data.get("folders", []), "folders")]
    return Installed(
        units=tuple(_texts(data.get("units", []), "units")),
        venv=_path(data.get("venv", ""), "venv"),
        link=_path(data.get("link", ""), "link"),
        folders=tuple(f for f in folders if f is not None),
    )


def record(
    *,
    units: tuple[str, ...] = (),
    venv: Path | None = None,
    link: Path | None = None,
    folders: tuple[Path, ...] = (),
) -> None:
    """Add what was just created to the record; what it held already stays.

    An unreadable record is replaced: it can no longer say what it held. An `OSError` says the
    record cannot be written.
    """
    try:
        known = read() or Installed()
    except RecordError:
        known = Installed()
    updated = Installed(
        units=tuple(dict.fromkeys((*known.units, *units))),
        venv=venv or known.venv,
        link=link or known.link,
        folders=tuple(dict.fromkeys((*known.folders, *folders))),
    )
    if updated != known or not record_file().exists():
        write_private_json(record_file(), updated.as_json())


def drop_units(*units: str) -> None:
    """Take units Jarvis removed itself out of the record (`jarvisctl update --auto off`).

    An `OSError` says the record cannot be written.
    """
    try:
        known = read()
    except RecordError:
        return
    if known is None or not set(units) & set(known.units):
        return
    kept = tuple(unit for unit in known.units if unit not in units)
    write_private_json(
        record_file(),
        Installed(kept, known.venv, known.link, known.folders).as_json(),
    )
