"""The record of what Jarvis's installer, `jarvis setup` and `jarvis update --auto on` created.

`jarvis uninstall` removes what this record lists and nothing else (ADR 0019): the user units by
name, the environment the installer synced, the `jarvis` command link it made in `~/.local/bin`
and the model folders Jarvis made. The record is a private file in the state folder; an install
from before it has none, and `jarvis uninstall` then falls back on the known names.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from jarvis import paths
from jarvis.secretfile import read_private, write_private_json

VERSION = 1


class RecordError(ValueError):
    """The install record cannot be read or does not hold what Jarvis writes there."""


def link_file() -> Path:
    """Return where the installer puts the `jarvis` command: `~/.local/bin`, on Omarchy's PATH."""
    return Path.home() / ".local" / "bin" / "jarvis"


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
        msg = f"{record_file()}: {key} must be an absolute path"
        raise RecordError(msg)
    return Path(value)


def _texts(value: object, key: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(v, str) for v in cast("list[object]", value)
    ):
        msg = f"{record_file()}: {key} must be a list of names"
        raise RecordError(msg)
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
        msg = f"cannot read the install record: {exc}"
        raise RecordError(msg) from exc
    if text is None:
        return None
    try:
        loaded: object = json.loads(text)
    except ValueError as exc:
        msg = f"{record_file()} is not JSON: {exc}"
        raise RecordError(msg) from exc
    data = cast("dict[str, object]", loaded) if isinstance(loaded, dict) else {}
    if data.get("version") != VERSION:
        msg = f"{record_file()} is not an install record of version {VERSION}"
        raise RecordError(msg)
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
    """Take units Jarvis removed itself out of the record (`jarvis update --auto off`).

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
