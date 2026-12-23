"""The guides the model reads, by the Rust program `jarvis-tools`.

The program reads every guide from the disk, writes their list for the prompt, and answers
`read_skill` and `os_skill`. Python says where the guides lie and which tools are offered, and keeps
what the program read, once per process: the list and the texts are then of one time, also when the
program starts again. Without an answer no guide is listed, and one asked for is not read.
"""

from __future__ import annotations

import functools
import json
import logging
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from jarvis import contract
from jarvis.config import PluginsConfig
from jarvis.operations import Operation, OperationError, Result
from jarvis.policy import Origin
from jarvis_host import osskills, plugins, skills
from jarvis_host.osskills import OsSkill
from jarvis_host.plugins import Loaded
from jarvis_host.skills import Skill

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from jarvis.config import Config
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "guides"  # the program keeps nothing between two calls
WITHIN_S: Final = 10.0  # for a program that hangs


class _Form(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True, frozen=True)


class _Guide(_Form):
    name: str
    description: str
    body: str
    kind: Literal["shipped", "own", "plugin"]
    requires: tuple[str, ...]

    def skill(self) -> Skill:
        return Skill(
            self.name,
            self.description,
            self.body,
            owner=self.kind == "own",
            plugin=self.kind == "plugin",
            requires=self.requires,
        )


class _Plugins(_Form):
    guides: tuple[_Guide, ...]
    notes: tuple[str, ...]
    sections: tuple[tuple[str, str], ...]
    active: tuple[tuple[str, tuple[str, ...]], ...]


class _OsGuide(_Form):
    name: str
    description: str
    files: tuple[str, ...]


class _Omarchy(_Form):
    guides: tuple[_OsGuide, ...]
    left_out: tuple[tuple[str, str | None], ...]


class _All(_Form):
    desktop: tuple[_Guide, ...]
    web: tuple[_Guide, ...]
    left_out: list[str]
    plugins: _Plugins
    omarchy: _Omarchy


class _Read(_Form):
    text: str
    note: str
    origin: Literal[Origin.TOOL_STATUS, Origin.PLUGIN_SKILL, Origin.OS_SKILL]


class Listed:
    """Every guide there is, as it was read when it was first asked for."""

    def __init__(self, read: _All) -> None:
        """Take what the program read."""
        super().__init__()
        self.desktop = tuple(guide.skill() for guide in read.desktop)
        self.web = tuple(guide.skill() for guide in read.web)
        self.left_out = read.left_out  # of the owner's folder, and why
        self.plugins = Loaded(
            tuple(guide.skill() for guide in read.plugins.guides),
            read.plugins.notes,
            read.plugins.sections,
            read.plugins.active,
        )
        self.omarchy = tuple(
            OsSkill(guide.name, guide.description, guide.files) for guide in read.omarchy.guides
        )
        for skill, file in read.omarchy.left_out:
            osskills.say_left_out(skill, file)


def ask(
    program: ToolProgram, name: str, args: dict[str, Any], setting: dict[str, Any] | None = None
) -> Any:  # ruff: ignore[any-type] - each call's answer has a form of its own
    """Return what the program answers, None without an answer.

    Raises:
        OperationError: it says why it cannot.
    """
    try:
        said = program.call(name, args, session=SESSION, within=WITHIN_S, setting=setting)
    except TimeoutError:
        return None
    if not said:
        return None
    if (failed := said.get("failed")) is not None:
        raise OperationError(failed["text"])
    return said.get("done")


@dataclass(frozen=True, slots=True)
class Places:
    """Where the guides lie, besides those that come with Jarvis."""

    own: Path  # the folder of the owner's own
    data_dir: Path  # with the plugins below it
    settings: str  # `[plugins]`, in JSON
    omarchy: Path
    owner: int  # whose Omarchy's must be


def everything(program: ToolProgram, places: Places) -> Listed | None:
    """Return the guides in `places` as the program reads them, None without an answer."""
    settings = PluginsConfig.model_validate_json(places.settings)
    if settings.enabled:
        plugins.recover(places.data_dir)
    setting = {
        "own": str(places.own),
        "plugins": str(plugins.plugins_root(places.data_dir)),
        "settings": settings.model_dump(mode="json"),
        "omarchy": {"root": str(places.omarchy), "owner": places.owner},
    }
    said = ask(program, "list_guides", {}, setting)
    if said is None:
        return None
    try:
        return Listed(_All.model_validate(said))
    except ValidationError:
        LOG.exception("The guides from jarvis-tools have another form, so none are listed.")
        return None


@functools.cache  # once per process; without an answer the next prompt asks again
def _everything_once(program: ToolProgram, places: Places) -> Listed:
    if (read := everything(program, places)) is None:
        raise LookupError
    return read


_NONE = Listed(
    _All(
        desktop=(),
        web=(),
        left_out=[],
        plugins=_Plugins(guides=(), notes=(), sections=(), active=()),
        omarchy=_Omarchy(guides=(), left_out=()),
    )
)


@dataclass(frozen=True, slots=True)
class Prompt:
    """The prompt that a list of guides is for."""

    channel: str
    web: bool = False
    coding: bool = False
    offered: frozenset[str] | None = None  # the tools the model has; None: any
    reads: bool = True  # whether `read_skill` is one of them

    @property
    def slot(self) -> str:
        """The name its always-on skills have: coding work has its own."""
        return "coding" if self.coding else self.channel


def section(
    program: ToolProgram,
    prompt: Prompt,
    found: tuple[Skill, ...],
    catalog: tuple[OsSkill, ...],
    always_on: tuple[str, ...],
) -> str | None:
    """Return the prompt's list of guides as the program writes it, None without an answer."""
    asked = {
        "guides": [
            {
                "name": skill.name,
                "description": skill.description,
                "kind": _kind(skill),
                "requires": skill.requires,
            }
            for skill in found
        ],
        "omarchy": [asdict(skill) for skill in catalog],
        "web": prompt.web,
        "channel": prompt.channel,
        "coding": prompt.coding,
        "offered": None if prompt.offered is None else sorted(prompt.offered),
        "reads": prompt.reads,
        "always_on": always_on,
    }
    try:
        return _written(program, json.dumps(asked))
    except LookupError:
        return None


@functools.lru_cache(
    maxsize=64
)  # a prompt is written for each request, and its list seldom changes
def _written(program: ToolProgram, asked: str) -> str:
    said = ask(program, "guides_prompt", json.loads(asked))
    if not isinstance(said, str):
        raise LookupError  # ruff: ignore[type-check-without-type-error] - no answer, which is not kept
    return said


def _kind(skill: Skill) -> str:
    return "own" if skill.owner else "plugin" if skill.plugin else "shipped"


@dataclass(frozen=True, slots=True)
class Given:
    """What a guide is given out by: its room, what fills its places, and the tools offered."""

    max_chars: int | None
    values: Mapping[str, str] | None = None
    offered: frozenset[str] | None = None


def read_guide(program: ToolProgram, skill: Skill | None, part: int, give: Given) -> Result:
    """Return a part of a guide as the program gives it.

    Raises:
        OperationError: it says why it cannot, or gives no answer that fits the guide.
    """
    guide = None
    if skill is not None:
        guide = {"name": skill.name, "body": skill.body, "kind": _kind(skill)}
    setting = {
        "guide": guide,
        "values": None if give.values is None else dict(give.values),
        "offered": None if give.offered is None else sorted(give.offered),
        "room": give.max_chars,
    }
    said = _result(ask(program, "read_skill", {"part": part}, setting))
    outside = skill is not None and skill.plugin
    if said is None or (said.origin is Origin.PLUGIN_SKILL) is not outside:
        raise OperationError(_no_answer())
    return said


def _no_answer() -> str:
    return contract.SKILLS["said"]["read"]["no_answer"]


def os_reader(
    program: ToolProgram, found: tuple[OsSkill, ...], max_chars: int, root: Path, owner: int
) -> Callable[[str, int, str | None], Result]:
    """Return what reads a part of a file of `found`."""
    setting = {
        "root": str(root),
        "owner": owner,
        "listed": [f"{skill.name}/{file}" for skill in found for file in skill.files],
        "room": max_chars,
    }

    def read(key: str, part: int, version: str | None) -> Result:
        args = {"file": key, "part": part, "version": version}
        said = _result(ask(program, "os_skill", args, setting))
        if said is not None and said.origin is Origin.OS_SKILL:
            return said
        raise OperationError(_no_answer())

    return read


def _result(said: object) -> Result | None:
    if said is None:
        return None
    try:
        read = _Read.model_validate(said)
    except ValidationError:
        LOG.exception("A guide from jarvis-tools has another form.")
        return None
    return Result(read.text, Origin(read.origin), note=read.note)


class Guides:
    """The guides for one configuration, read and written out by the program."""

    def __init__(self, config: Config, program: ToolProgram) -> None:
        """Ask `program` for the guides of `config`."""
        super().__init__()
        self._config = config
        self._program = program
        self._root, self._owner = osskills.ROOT, osskills.OWNER

    def _read(self) -> Listed:
        settings = self._config.plugins.model_dump_json()
        own, data = skills.owner_folder().absolute(), self._config.data_dir.absolute()
        places = Places(own, data, settings, self._root, self._owner)
        try:
            return _everything_once(self._program, places)
        except LookupError:
            return _NONE

    def loaded(self) -> Loaded:
        """Return what the enabled plugins give."""
        return self._read().plugins

    def every(self, *, web: bool) -> tuple[Skill, ...]:
        """Return the guides `read_skill` may give, whatever tools they need."""
        return self._read().web if web else self._read().desktop

    def catalog(self) -> tuple[OsSkill, ...]:
        """Return Omarchy's guides, for every channel."""
        return self._read().omarchy

    def section(self, prompt: Prompt) -> str:
        """Return the prompt's list of guides, "" when there are none."""
        found, catalog = self.every(web=prompt.web), () if prompt.web else self.catalog()
        on = self.loaded().always_on(prompt.slot)  # their text is in the prompt already
        return section(self._program, prompt, found, catalog, on) or ""

    def read_skill(
        self,
        max_chars: int,
        values: Mapping[str, str],
        *,
        web: bool,
        offered: frozenset[str] | None = None,
    ) -> list[Operation]:
        """Return `read_skill`, or nothing when no guide is left to read.

        With `offered`, the tools the model has, guides that need another are left out, and so are
        the points of a guide that name one.
        """
        found = self.every(web=web)
        if offered is not None:
            found = skills.usable(found, offered.__contains__)
        give = Given(max_chars, values, offered)

        def read(skill: Skill | None, part: int) -> Result:
            return read_guide(self._program, skill, part, give)

        return [skills.skill_operation(found, max_chars, read=read)] if found else []

    def os_skill(self, max_chars: int, channel: str, *, coding: bool) -> list[Operation]:
        """Return `os_skill`, or nothing when Omarchy has no guide for the channel."""
        found = osskills.available(self.catalog(), channel, coding=coding)
        read = os_reader(self._program, found, max_chars, self._root, self._owner)
        return [osskills.os_skill_operation(found, max_chars=max_chars, read=read)] if found else []


def guides_for(config: Config) -> Guides:
    """Return the guides of `config`."""
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return Guides(config, toolprogram.shared(toolprogram.chosen(config.tools)))
