"""Jarvis's skills: instructions for a kind of task, read when the model needs them.

Each skill is a Markdown file that opens with a `description:` line. Jarvis ships its own in
`contracts/guides/`; the owner may add theirs as `<name>.md` files in Jarvis's config folder
(`~/.config/jarvis/skills/`), the same trust as the config file itself: their own words, which
guide the model but never widen what an operation may do, since every boundary is in code. The
program `jarvis-tools` lists them in the prompt and reads them (`rustguides.py`); here are what the
shipped ones say of the owner's settings, and the operation `read_skill`.

Skills from plugin marketplaces (`plugins.py`) join them, named `plugin:skill`, so a name never
clashes with the two kinds above.
"""

import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis import contract, paths
from jarvis.operations import Operation, Result, inert_chars
from jarvis_host.pc import stats
from jarvis_host.pc.workspace import files_in_use, workspace_in_use

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import Config

_LIMITS: Final[dict[str, dict[str, int]]] = contract.SKILLS["limits"]
_SAID: Final[dict[str, dict[str, str]]] = contract.SKILLS["said"]
MAX_BODY_BYTES: Final = _LIMITS["own"]["bytes"]  # one owner skill, read whole as one tool result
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


def usable(found: tuple[Skill, ...], has: Callable[[str], bool] | None) -> tuple[Skill, ...]:
    """Return the skills whose `requires` tools `has` all says are offered (all when None)."""
    if has is None:
        return found
    return tuple(skill for skill in found if all(has(name) for name in skill.requires))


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


def owner_folder() -> Path:
    """Return the folder the owner's own skills live in."""
    return paths.config_dir() / "skills"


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
