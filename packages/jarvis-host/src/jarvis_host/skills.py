"""Jarvis's skills: instructions for a kind of task, read when the model needs them.

Each skill is a Markdown file that opens with a `description:` line. Jarvis ships its own in
`prompts/skills/`; the owner may add theirs as `<name>.md` files in Jarvis's config folder
(`~/.config/jarvis/skills/`), the same trust as the config file itself: their own words, which
guide the model but never widen what an operation may do, since every boundary is in code. The
program `jarvis-tools` lists them in the prompt and reads them (`rustguides.py`); here are what the
shipped ones say of the owner's settings, and the operation `read_skill`.

The files are read here too, for `jarvisctl doctor`, which says which of the owner's were left out
and why. An owner's file counts only when the folder and the file are the owner's, writable by
nobody else, opened without following a link, and within the size limits; a name a shipped skill
has is kept for the shipped one.

Skills from plugin marketplaces (`plugins.py`) join them, named `plugin:skill`, so a name never
clashes with the two kinds above.
"""

import errno
import math
import os
import re
import stat
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract, paths
from jarvis.operations import Operation, Result, inert_chars
from jarvis_host.pc import stats
from jarvis_host.pc.workspace import files_in_use, workspace_in_use

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import Config

_FRONT = re.compile(r"\A---\n(?P<head>.*?)\n---\n(?P<body>.*)\Z", re.DOTALL)
_DESCRIPTION = re.compile(r"^description:\s*(?P<text>.+)$", re.MULTILINE)
_REQUIRES = re.compile(r"^requires:[ \t]*(?P<text>.*)$", re.MULTILINE)
_TOOL = re.compile(r"[a-z][a-z0-9_]{0,39}")
_SENTENCE = re.compile(r"[.!?](?=\s)")
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_LIMITS: Final[dict[str, dict[str, int]]] = contract.SKILLS["limits"]
_SAID: Final[dict[str, dict[str, str]]] = contract.SKILLS["said"]
# Why a file is not read, for the owner's skills and the plugins'.
FILE_SAID: Final = _SAID["file"]
MAX_OWNER_SKILLS: Final = _LIMITS["own"]["count"]
MAX_DESCRIPTION_CHARS: Final = _LIMITS["own"]["description"]  # one owner skill's line in the prompt
# All owner skills' lines together, so the prompt keeps its size.
MAX_DESCRIPTIONS_CHARS: Final = _LIMITS["own"]["descriptions"]
MAX_BODY_BYTES: Final = _LIMITS["own"]["bytes"]  # one owner skill, read whole as one tool result
_DOCTOR: Final[dict[str, Any]] = contract.doctor()
MAX_SKIPPED_NOTES: Final[int] = _DOCTOR[
    "most_skipped"
]  # the most files `jarvisctl doctor` names as left out
# Written by Jarvis around every plugin skill's text, so third-party text is read as what it is
# and cannot pass its own end or the owner's words off as Jarvis's.
GUIDANCE: Final = _SAID["read"]["guidance"]
CLOSING: Final = _SAID["read"]["closing"]
WRAPPER_CHARS: Final = _LIMITS["part"]["wrapper"]  # the marks the agent puts round a result
PART_NOTE_CHARS: Final = _LIMITS["part"]["note"]  # the line that says which part this is
MIN_PART_ROOM: Final = _LIMITS["part"]["least"]  # so a tiny cap never loops
# Jarvis's own words about a plugin skill that is not meant for it as written, by the skill's
# name: after the guidance line of an always-on skill, and after the wrapper of one read with
# `read_skill`, where text inside it could pass for Jarvis's (ADR 0027).
CAVEATS: Final[dict[str, str]] = contract.SKILLS["caveats"]
REPORT_CAVEAT: Final = CAVEATS["ponytail:ponytail-audit"]
_REPLACEABLE: Final = frozenset(contract.SKILLS["shipped"]["may_be_replaced"])
_WEB_PURPOSES: Final[dict[str, str]] = contract.SKILLS["web"]["purposes"]


@dataclass(frozen=True, slots=True)
class Skill:
    """One skill: shipped with Jarvis, the owner's (`owner`) or a plugin's (`plugin`).

    `requires` names the tools the skill needs; a channel that lacks one does not list it.
    """

    name: str
    description: str
    body: str
    owner: bool = False
    plugin: bool = False
    requires: tuple[str, ...] = ()


def tool_names(text: str) -> tuple[str, ...]:
    """Return the tool names a `requires:` value lists, separated by commas or spaces."""
    return tuple(name for name in re.split(r"[\s,]+", text.strip()) if _TOOL.fullmatch(name))


def usable(found: tuple[Skill, ...], has: Callable[[str], bool] | None) -> tuple[Skill, ...]:
    """Return the skills whose `requires` tools `has` all says are offered (all when None)."""
    if has is None:
        return found
    return tuple(skill for skill in found if all(has(name) for name in skill.requires))


def cut_at_word(text: str, limit: int) -> str:
    """Return `text` cut to `limit` characters at a sentence end, else at a word end.

    Never in the middle of a word unless one word is longer than the limit; "…" ends a cut that
    leaves a sentence unfinished.
    """
    if len(text) <= limit:
        return text
    ends = [found.end() for found in _SENTENCE.finditer(text[: limit + 1]) if found.end() <= limit]
    if ends and ends[-1] >= limit // 2:
        return text[: ends[-1]]
    room = limit - 1  # the "…"
    head = text[:room]
    if text[room] != " " and " " in head:  # inside a word: back up to the word before it
        head = head.rsplit(" ", 1)[0]
    return head.rstrip(" ,;:-") + "…"


def third_party(
    skill: Skill, argument: str = "", *, body: str | None = None, caveat: bool = True
) -> str:
    """Return a plugin skill's text between the lines Jarvis writes (`GUIDANCE`, `CLOSING`).

    `argument` is the owner's one line for the skill, said under the heading. `body` is the part
    of the text to give (all of it by default). Without `caveat`, Jarvis's note on the skill
    (`CAVEATS`) is left for the caller to give outside the text.
    """
    plugin = skill.name.partition(":")[0]
    active = _SAID["read"]["active"].format(name=skill.name, argument=argument)
    said = f"\n{active}" if argument else ""
    words = f"\n{CAVEATS[skill.name]}" if caveat and skill.name in CAVEATS else ""
    head = f"{GUIDANCE.format(plugin=plugin)}{words}{said}\n\n"
    tail = f"\n{CLOSING.format(plugin=plugin)}\n"
    return f"{head}{skill.body if body is None else body}{tail}"


def _parsed(name: str, text: str, *, owner: bool = False) -> Skill | None:
    parts = _FRONT.match(text)
    described = _DESCRIPTION.search(parts["head"]) if parts else None
    if parts is None or described is None:
        return None
    needs = _REQUIRES.search(parts["head"])
    return Skill(
        name,
        described["text"].strip(),
        parts["body"],
        owner,
        requires=tool_names(needs["text"]) if needs else (),
    )


@cache
def shipped() -> tuple[Skill, ...]:
    """Return the skills shipped with Jarvis, by name."""
    folder = files("jarvis").joinpath("prompts/skills")
    found: list[Skill] = []
    for entry in sorted(folder.iterdir(), key=lambda item: item.name):
        if not entry.name.endswith(".md"):
            continue
        skill = _parsed(entry.name.removesuffix(".md"), entry.read_text(encoding="utf-8"))
        if skill is not None:
            found.append(skill)
    return tuple(found)


def owner_folder() -> Path:
    """Return the folder the owner's own skills live in."""
    return paths.config_dir() / "skills"


def _private(info: os.stat_result) -> bool:
    """Return whether a folder or file is the owner's and writable by nobody else."""
    return info.st_uid == os.getuid() and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _read_owned(folder: int, name: str) -> str:
    """Return one owner skill file's text, read without following a link.

    Raises:
        ValueError: it is not a regular file of the owner's, is writable by others, is too big,
            or is not UTF-8 text.
    """
    try:
        fd = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC,
            dir_fd=folder,
        )
    except OSError as error:
        msg = FILE_SAID["link" if error.errno == errno.ELOOP else "unreadable"]
        raise ValueError(msg) from error
    too_large = FILE_SAID["large"].format(limit=MAX_BODY_BYTES)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(FILE_SAID["kind"])
        if not _private(info):
            raise ValueError(_SAID["own"]["shared"])
        if info.st_size > MAX_BODY_BYTES:
            raise ValueError(too_large)
        data = os.read(fd, MAX_BODY_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_BODY_BYTES:
        raise ValueError(too_large)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(FILE_SAID["text"]) from error


def owner_skills(folder: Path | None = None) -> tuple[tuple[Skill, ...], list[str]]:
    """Return the owner's skills in `folder` (theirs by default) and why any file was left out.

    A missing folder is no skills and no complaint.
    """
    where = owner_folder() if folder is None else folder
    try:
        fd = os.open(where, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return (), []
    except OSError:
        return (), [_SAID["own"]["folder"].format(folder=where)]
    try:
        if not _private(os.fstat(fd)):
            return (), [_SAID["own"]["folder_shared"].format(folder=where)]
        names = sorted(os.listdir(fd))  # ruff: ignore[os-listdir] - the folder opened without a link
        # Adding the Web guide must not displace an existing desktop skill of the same name.
        taken = {skill.name for skill in shipped()} - _REPLACEABLE
        found: list[Skill] = []
        skipped: list[str] = []
        room = MAX_DESCRIPTIONS_CHARS
        for entry in names:
            if not entry.endswith(".md"):
                continue
            name = entry.removesuffix(".md")
            why = _why_not(name, taken, len(found))
            skill: Skill | None = None
            if not why:
                try:
                    skill = _parsed(name, _read_owned(fd, entry), owner=True)
                except ValueError as error:
                    why = str(error)
                else:
                    why = _why_not_skill(skill, room)
            if why or skill is None:
                skipped.append(f"{shown_name(entry)}: {why}")
                continue
            found.append(skill)
            room -= len(skill.description)
        return tuple(found), skipped
    finally:
        os.close(fd)


def shown_name(entry: str) -> str:
    """Return a file name as it can be printed: control characters escaped."""
    return entry if entry.isprintable() else repr(entry)


def _why_not(name: str, taken: set[str], count: int) -> str:
    if not _NAME.fullmatch(name):
        return _SAID["own"]["name"]
    if name in taken:
        return _SAID["own"]["taken"]
    if count >= MAX_OWNER_SKILLS:
        return _SAID["own"]["count"].format(limit=MAX_OWNER_SKILLS)
    return ""


def _why_not_skill(skill: Skill | None, room: int) -> str:
    if skill is None:
        return _SAID["own"]["front"]
    if len(skill.description) > MAX_DESCRIPTION_CHARS:
        return _SAID["own"]["description"].format(limit=MAX_DESCRIPTION_CHARS)
    if len(skill.description) > room:
        return _SAID["own"]["descriptions"].format(limit=MAX_DESCRIPTIONS_CHARS)
    return ""


def doctor_notes(folder: Path | None = None) -> list[str]:
    """Return `jarvisctl doctor`'s notes on the owner's skills: how many, and any left out."""
    mine, skipped = owner_skills(folder)
    where = owner_folder() if folder is None else folder
    said: dict[str, str] = _DOCTOR["said"]
    notes = [said["skills"].format(count=len(mine), folder=where)] if mine else []
    shown = [said["skill_left_out"].format(why=line) for line in skipped[:MAX_SKIPPED_NOTES]]
    if (more := len(skipped) - MAX_SKIPPED_NOTES) > 0:
        shown.append(said["skills_left_out"].format(count=more))
    return [*notes, *shown]


def web_purpose(skill: Skill) -> str:
    """Describe what a shipped guide covers on Web."""
    return _WEB_PURPOSES.get(skill.name, skill.description)


def values_for(config: Config, *, part_chars: int, home: Path | None = None) -> dict[str, str]:
    """Return what the shipped skills fill in from the owner's settings: folders, limits, model.

    Every `{name}` in a shipped skill is a key here (a test keeps them so).
    """
    said = _SAID["values"]
    base = home or Path.home()
    files_ = files_in_use(config.files)
    shut = paths.protected_dirs()

    def shown(roots: list[str]) -> str:
        outer = [  # a folder inside another one listed adds nothing
            root
            for root in dict.fromkeys(roots)
            if not any(
                other != root and (root + "/").startswith(other.rstrip("/") + "/")
                for other in roots
            )
        ]
        names = [f"`{'~/' if root == '~' else root}`" for root in outer]
        if not names:
            return said["nowhere"]
        return ", ".join(names[:-1]) + (said["and"] if len(names) > 1 else "") + names[-1]

    in_use = workspace_in_use(files_, base)
    read = [*files_.read_roots, *([files_.workspace] if in_use else [])]
    write = [*files_.write_roots, *([files_.workspace] if in_use else [])]
    workspace_only = (
        in_use
        and list(dict.fromkeys(read)) == [files_.workspace]
        and list(dict.fromkeys(write)) == [files_.workspace]
    )
    opened = [
        f"`~/{entry}`"
        for entry in files_.hidden_allow
        if not any((base / entry).is_relative_to(folder) for folder in shut)
    ]
    workspace_rule = (
        said["workspace"].format(folder=files_.workspace) if in_use else said["no_workspace"]
    )
    path_rule = (
        said["only_workspace"].format(folder=files_.workspace)
        if workspace_only
        else said["paths"].format(workspace=workspace_rule)
    )
    return {
        "read_folders": shown(read),
        "write_folders": shown(write),
        "workspace_rule": workspace_rule,
        "path_rule": path_rule,
        "settings_rule": (
            said["hidden"].format(opened=", ".join(opened)) if opened else said["no_hidden"]
        ),
        "part_chars": str(part_chars),
        "hot_c": str(stats.HOT_C),
        "full_percent": str(round(stats.NEARLY_FULL * 100)),
        "model_vram": said["model"] if config.strata.mode == "local" else "",
    }


def _frame(skill: Skill) -> int:
    """Return how many characters Jarvis's own words around a plugin skill's text take."""
    return (
        inert_chars(third_party(skill, body="", caveat=False))
        + len(CAVEATS.get(skill.name, ""))
        + 1
    )


def skill_operation(
    skills: tuple[Skill, ...],
    max_chars: int | None = None,
    *,
    read: Callable[[Skill | None, int], Result],
) -> Operation:
    """Return `read_skill`, which gives the model one listed skill's instructions, by `read`.

    With `max_chars` (the channel's tool text cap), a skill that does not fit is read in parts,
    each ending at a line end, and a plugin skill's closing line is kept in every part.
    """
    by_name = {skill.name: skill for skill in skills}
    frame = max((_frame(s) for s in skills if s.plugin), default=0)
    room = (
        None
        if max_chars is None
        else max(MIN_PART_ROOM, max_chars - PART_NOTE_CHARS - WRAPPER_CHARS - frame)
    )
    # The most parts a skill can take: one of nothing but angle brackets, four characters each,
    # each part ending at a line end in its second half.
    most = 1 if room is None else math.ceil(MAX_BODY_BYTES / max(1, room // 8))

    def run(args: dict[str, object]) -> Result:
        return read(by_name.get(str(args["name"])), int(str(args.get("part", 1))))

    return Operation.of(
        "read_skill",
        run,
        {"names": sorted(by_name), "parts": most},
    )
