"""The guides as the program lists, writes out and reads them, for tests.

`skills`, `osskills` and `plugins` are those modules of Jarvis with the program's work beside them.
A test that uses it needs the test build (`JARVIS_TOOLS_RELAYED=<host-rs
target>/release/examples/relayed`) and is skipped without.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import contract
from jarvis.config import PluginsConfig
from jarvis_host import osskills as _osskills
from jarvis_host import plugins as _plugins
from jarvis_host import rustguides
from jarvis_host import skills as _skills
from jarvis_host.rustguides import Given, Places, Prompt

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from jarvis.operations import Operation, Result
    from jarvis_host.osskills import OsSkill
    from jarvis_host.plugins import Loaded
    from jarvis_host.skills import Skill
    from jarvis_host.toolprogram import ToolProgram

NONE: Final = Path("/nonexistent/guides")
_EMPTY: Final = Places(NONE, NONE, PluginsConfig().model_dump_json(), NONE, 0)
_LIMITS: Final[dict[str, int]] = contract.SKILLS["limits"]["omarchy"]
_OWN: Final[dict[str, int]] = contract.SKILLS["limits"]["own"]
_PROGRAM: list[ToolProgram] = []  # the one of the module that runs: it keeps nothing between calls
_LOADED: dict[tuple[Skill, ...], Places] = {}  # where the plugins' guides of a test were read


@pytest.fixture(scope="module", autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test here asks it
def guides_program(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Start the program for the tests of a module."""
    if not RELAYED:
        yield
        return
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("relay"))
    _PROGRAM.append(relay.program)
    yield
    _PROGRAM.clear()
    _LOADED.clear()
    relay.close()


def _program() -> ToolProgram:
    if not _PROGRAM:
        pytest.skip("needs the program's test build")
    return _PROGRAM[0]


def read(places: Places) -> rustguides.Listed:
    """Return every guide there."""
    found = rustguides.everything(_program(), places)
    if found is None:
        pytest.fail("the program did not list the guides")
    return found


def _section(prompt: Prompt, found: tuple[Skill, ...], catalog: tuple[OsSkill, ...]) -> str:
    said = rustguides.section(_program(), prompt, found, catalog, ())
    if said is None:
        pytest.fail("the program did not write the list of guides")
    return said


class _Skills:
    """`jarvis_host.skills`, and what the program does with those guides."""

    MAX_OWNER_SKILLS = _OWN["count"]
    MAX_DESCRIPTION_CHARS = _OWN["description"]
    MAX_DESCRIPTIONS_CHARS = _OWN["descriptions"]

    def __getattr__(self, name: str) -> Any:  # ruff: ignore[any-type] - whatever the module has
        return getattr(_skills, name)

    @staticmethod
    def owner_skills(folder: Path | None = None) -> tuple[tuple[Skill, ...], list[str]]:
        """Return the owner's own guides, and why others are left out."""
        found = read(replace(_EMPTY, own=_skills.owner_folder() if folder is None else folder))
        return tuple(skill for skill in found.desktop if skill.owner), found.left_out

    @staticmethod
    def shipped() -> tuple[Skill, ...]:
        """Return Jarvis's own guides, by name."""
        found = read(_EMPTY)
        every = {skill.name: skill for skill in (*found.web, *found.desktop)}
        return tuple(every[name] for name in sorted(every))

    @staticmethod
    def of_web() -> tuple[Skill, ...]:
        """Return the guides that Jarvis Web may read."""
        return read(_EMPTY).web

    @staticmethod
    def available(
        folder: Path | None = None, *, extra: tuple[Skill, ...] = ()
    ) -> tuple[Skill, ...]:
        """Return every guide on this PC, with the plugins' of a `plugins.load`."""
        _program()  # without which nothing was loaded by it
        places = _LOADED[extra] if extra else _EMPTY
        own = _skills.owner_folder() if folder is None else folder
        return read(replace(places, own=own)).desktop

    @staticmethod
    def prompt_section(found: tuple[Skill, ...]) -> str:
        """Return the prompt's list of guides."""
        return _section(Prompt("chat", coding=True), found, ())

    @staticmethod
    def text(skill: Skill, values: Mapping[str, str] | None) -> str:
        """Return the whole text of a guide, filled in."""
        return rustguides.read_guide(_program(), skill, 1, Given(None, values)).text

    @staticmethod
    def skill_operation(
        found: tuple[Skill, ...],
        max_chars: int | None = None,
        *,
        values: Mapping[str, str] | None = None,
    ) -> Operation:
        """Return `read_skill`."""
        program = _program()

        def part(skill: Skill | None, number: int) -> Result:
            return rustguides.read_guide(program, skill, number, Given(max_chars, values))

        return _skills.skill_operation(found, max_chars, read=part)


class _Plugins:
    """`jarvis_host.plugins`, and what the program reads of the plugins that were downloaded."""

    def __getattr__(self, name: str) -> Any:  # ruff: ignore[any-type] - whatever the module has
        return getattr(_plugins, name)

    @staticmethod
    def load(settings: PluginsConfig, data_dir: Path) -> Loaded:
        """Return the guides of the enabled plugins, with notes on what is left out."""
        _program()  # before the settings, as a test without it is skipped
        places = replace(_EMPTY, data_dir=data_dir, settings=settings.model_dump_json())
        loaded = read(places).plugins
        _LOADED[loaded.skills] = places
        return loaded


class _OsSkills:
    """`jarvis_host.osskills`, and what the program does with those guides."""

    MAX_CATALOG_CHARS = _LIMITS["catalog"]
    MAX_DESCRIPTION_CHARS = _LIMITS["description"]
    MAX_SUMMARY_CHARS = _LIMITS["summary"]
    INDEX_CHARS = _LIMITS["index"]
    INDEX_LEAD: str = contract.SKILLS["said"]["omarchy"]["headings"]
    SUMMARIES: Final[dict[str, str]] = contract.SKILLS["omarchy"]["summaries"]
    MIN_TOOL_TEXT_CHARS = 500  # the lowest `tool_text_chars` the config allows

    def __getattr__(self, name: str) -> Any:  # ruff: ignore[any-type] - whatever the module has
        return getattr(_osskills, name)

    @staticmethod
    def installed(root: Path, owner: int) -> tuple[OsSkill, ...]:
        """Return the guides in `root`."""
        return read(replace(_EMPTY, omarchy=root, owner=owner)).omarchy

    @staticmethod
    def prompt_section(found: tuple[OsSkill, ...]) -> str:
        """Return the prompt's list of these guides."""
        return _section(Prompt("chat", coding=True), (), found)

    def summary(self, skill: OsSkill) -> str:
        """Return what the prompt says a guide is about."""
        row = f"  - {skill.name}: "
        lines = self.prompt_section((skill,)).splitlines()
        return next(line.removeprefix(row) for line in lines if line.startswith(row))

    def catalog_chars(self, skill: OsSkill) -> int:
        """Return what a guide takes of the catalog: its prompt line and its schema entries."""
        entries = sum(len(skill.name) + len(file) + 4 for file in skill.files)
        return len(skill.name) + len(self.summary(skill)) + 6 + entries

    @staticmethod
    def os_skill_operation(
        found: tuple[OsSkill, ...], *, max_chars: int, root: Path, owner: int
    ) -> Operation:
        """Return `os_skill`."""
        part = rustguides.os_reader(_program(), found, max_chars, root, owner)
        return _osskills.os_skill_operation(found, max_chars=max_chars, read=part)


skills = _Skills()
plugins = _Plugins()
osskills = _OsSkills()
__all__ = ["guides_program", "osskills", "plugins", "read", "skills"]
