"""What Jarvis keeps about the owner: who can read it, and for how long."""

import contextlib
import shlex
import stat
from typing import TYPE_CHECKING

from jarvis import paths

if TYPE_CHECKING:
    from pathlib import Path

GROUP_AND_OTHERS = 0o077


def _mode(path: Path) -> int | None:
    """Return the permission bits of `path` (through a link), None when it cannot be read."""
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None


def open_to_others() -> list[Path]:
    """Return the private places of Jarvis that group or others can use.

    They are the config folder and the files in it (never the owner's skills inside it), the state
    folder and the model server's log. What else Jarvis writes in the state folder is private
    where it is written; these are checked because versions before made them open.
    """
    config_dir = paths.config_dir()
    places = [config_dir, paths.state_dir()]
    with contextlib.suppress(OSError):
        places += sorted(p for p in config_dir.iterdir() if p.is_file() and not p.is_symlink())
    places.append(paths.strata_log_file())
    return [
        place for place in places if (mode := _mode(place)) is not None and mode & GROUP_AND_OTHERS
    ]


def narrow() -> list[Path]:
    """Take the group and others access off every place `open_to_others` lists; return them.

    A place that cannot be changed (it is not the owner's) is left and not returned.
    """
    narrowed: list[Path] = []
    for place in open_to_others():
        mode = _mode(place)
        if mode is None:
            continue
        try:
            place.chmod(mode & ~GROUP_AND_OTHERS)
        except OSError:
            continue
        narrowed.append(place)
    return narrowed


def doctor_check() -> tuple[bool, str, str]:
    """Return the doctor's check that only the owner can read what Jarvis keeps.

    The doctor never changes anything: the fix it names is the command that narrows what it found
    (the voice service narrows them too when it starts).
    """
    found = open_to_others()
    if not found:
        return True, "config folder, state folder and model log are private", ""
    shown = ", ".join(f"{place} ({_mode(place) or 0:04o})" for place in found)
    fix = "chmod go-rwx " + " ".join(shlex.quote(str(place)) for place in found)
    return False, f"other users can read {shown}", fix
