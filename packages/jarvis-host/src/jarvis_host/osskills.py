"""Omarchy's OS skills: the guides Omarchy ships for agents, read as reference text.

The program `jarvis-tools` lists and reads them (`rustguides.py`, `host-rs/tools-guides`): only what
the OS installed counts, no link is followed, and the model names a file from a fixed list, never a
path. A file's text is outside text: Omarchy wrote it for coding agents, so Jarvis passes on what
it says and never runs its commands. Here is where they lie, which of them fit a channel, and the
operation `os_skill`.
"""

import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.operations import Operation, OperationError, Result

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

_LIMITS: Final[dict[str, int]] = contract.SKILLS["limits"]["omarchy"]
_FACTS: Final[dict[str, Any]] = contract.SKILLS["omarchy"]
_SAID: Final[dict[str, dict[str, str]]] = contract.SKILLS["said"]
ROOT = Path(_FACTS["root"])
OWNER = 0  # the folders and files must be root's, as the OS packages install them
MAX_FILE_BYTES: Final = _LIMITS["bytes"]
# A part's title and continuation lines and the agent's wrapper, within the tool result's room.
HEADROOM: Final = _LIMITS["headroom"]
MIN_PART_ROOM: Final[int] = contract.SKILLS["limits"]["part"]["least"]  # so a tiny cap never loops
SHORT_BELOW: Final = _LIMITS["short_below"]  # a tool cap under this gets the short note
# Said after every part of every guide (Jarvis's words; owner's decision 11, 2026-11-30).
NOTE: Final[str] = _FACTS["note"]
SHORT_NOTE: Final[str] = _FACTS["short_note"]
# Added for one guide, by its folder name.
NOTES: Final[dict[str, str]] = _FACTS["notes"]


@dataclass(frozen=True, slots=True)
class OsSkill:
    """One installed Omarchy skill: its folder name, description and readable files."""

    name: str
    description: str
    files: tuple[str, ...]


def say_left_out(skill: str, file: str | None = None) -> None:
    """Say in the log that a guide, or one of its files, is not offered."""
    what = f"skill {skill}" if file is None else f"{skill}/{file}"
    log.warning("Omarchy's %s does not fit in the catalog; it is left out", what)


def available(
    found: tuple[OsSkill, ...], channel: str, *, coding: bool = False
) -> tuple[OsSkill, ...]:
    """Return the guides that fit a channel.

    A crash is diagnosed in a window, not by voice; an app is built in coding mode only.
    """
    left_out: set[str] = set(_FACTS["not_by_voice"]) if channel == "voice" else set()
    if not coding:
        left_out |= set(_FACTS["coding_only"])
    return tuple(skill for skill in found if skill.name not in left_out)


def note(skill: str, max_chars: int) -> str:
    """Return Jarvis's note given with every part of a guide, sized to the tool cap.

    It is the part's `Result.note`, which the agent puts after the guide's data wrapper.
    """
    if max_chars < SHORT_BELOW:
        return SHORT_NOTE
    return f"{NOTE}{NOTES.get(skill, '')}"


def part_room(max_chars: int, skill: str | None = None) -> int:
    """Return how many characters of a guide's text one part holds at a tool result's cap.

    `skill` is the guide; without it, the room of the guide with the longest note.
    """
    names = ("", *NOTES) if skill is None else (skill,)
    used = max(len(note(name, max_chars)) + 1 for name in names)  # the line break before it
    return max(MIN_PART_ROOM, max_chars - HEADROOM - used)


def max_parts(max_chars: int) -> int:
    """Return how many parts the largest file allowed can take at a tool result's cap."""
    # A part of nothing but angle brackets holds a quarter of its room, and half of that when
    # it ends at a line end; the first part may hold less, for the list of headings.
    return math.ceil(MAX_FILE_BYTES / (part_room(max_chars) // 8)) + 1


def os_skill_operation(
    skills: tuple[OsSkill, ...],
    *,
    max_chars: int,
    read: Callable[[str, int, str | None], Result],
) -> Operation:
    """Return `os_skill`, which reads one part of one listed file of an Omarchy skill, by `read`."""
    listed = [f"{skill.name}/{file}" for skill in skills for file in skill.files]

    def run(args: dict[str, object]) -> Result:
        key = str(args["file"])
        if key not in listed:
            raise OperationError(_SAID["omarchy"]["missing"])
        version = args.get("version")
        return read(key, int(str(args.get("part", 1))), None if version is None else str(version))

    return Operation.of(
        "os_skill",
        run,
        {"files": sorted(listed), "parts": max_parts(max_chars)},
    )
