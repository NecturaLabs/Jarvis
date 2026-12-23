"""Runs the tests of the guides with the Rust program behind them.

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_guides_plugin
tests/test_skills.py tests/test_osskills.py tests/test_plugins.py`. The functions a test calls are
Python's by name, and the program lists, writes out and reads. A call it has no answer for fails the
test, where Jarvis would go on in Python. The number of calls it answered is said at the end.
"""

import functools
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from rust_relay import Nowhere, Relay

from jarvis.config import PluginsConfig
from jarvis_host import osskills, plugins, rustguides, skills
from jarvis_host.rustguides import Given, Places, Prompt

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from jarvis.operations import Operation, Result
    from jarvis_host.osskills import OsSkill
    from jarvis_host.plugins import Loaded
    from jarvis_host.skills import Skill
    from jarvis_host.toolprogram import ToolProgram

ANSWERED: list[str] = []
NONE = Path("/nonexistent/guides")
# These put something in the place of a function of Python's to look at Python itself.
_IN_PYTHON = {"test_a_reader_during_an_update_sees_the_old_text_or_the_new_never_a_mix"}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        if item.name in _IN_PYTHON:
            item.add_marker(pytest.mark.skip(reason="replaces a function of Python's"))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {len(ANSWERED)} calls")


@pytest.fixture(scope="session")
def guides_program(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ToolProgram]:
    """Give the one program of the run: it keeps nothing between two calls."""
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("relay"))
    yield relay.program
    relay.close()


def sure[T](answer: T | None, what: str) -> T:
    """Return what the program answered, which must be something."""
    if answer is None:
        pytest.fail(f"the program has no answer to {what}")
    ANSWERED.append(what)
    return answer


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_guides(guides_program: ToolProgram, monkeypatch: pytest.MonkeyPatch) -> None:
    none = Places(NONE, NONE, PluginsConfig().model_dump_json(), NONE, 0)

    def read(places: Places) -> rustguides.Listed:
        return sure(rustguides.everything(guides_program, places), "list_guides")

    def owner_skills(folder: Path | None = None) -> tuple[tuple[Skill, ...], list[str]]:
        found = read(replace(none, own=skills.owner_folder() if folder is None else folder))
        return tuple(skill for skill in found.desktop if skill.owner), found.left_out

    def load(settings: PluginsConfig, data_dir: Path) -> Loaded:
        return read(replace(none, data_dir=data_dir, settings=settings.model_dump_json())).plugins

    def installed(root: Path, owner: int = 0) -> tuple[OsSkill, ...]:
        return read(replace(none, omarchy=root, owner=owner)).omarchy

    def section(prompt: Prompt, found: tuple[Skill, ...], catalog: tuple[OsSkill, ...]) -> str:
        said = rustguides.section(guides_program, prompt, found, catalog, ())
        return sure(said, "guides_prompt")

    def skill_operation(
        found: tuple[Skill, ...],
        max_chars: int | None = None,
        *,
        values: Mapping[str, str] | None = None,
    ) -> Operation:
        def part(skill: Skill | None, number: int) -> Result:
            give = Given(max_chars, values)
            return sure(rustguides.read_guide(guides_program, skill, number, give), "read_skill")

        return python_operation(found, max_chars, values=values, read=part)

    def os_skill_operation(
        found: tuple[OsSkill, ...], *, max_chars: int, root: Path, owner: int
    ) -> Operation:
        part = rustguides.os_reader(guides_program, found, max_chars, root, owner)

        def counted(key: str, number: int, version: str | None) -> Result:
            ANSWERED.append("os_skill")
            return part(key, number, version)

        return python_os_operation(found, max_chars=max_chars, root=root, owner=owner, read=counted)

    python_operation = skills.skill_operation
    python_os_operation = osskills.os_skill_operation
    desktop, web = Prompt("chat", coding=True), Prompt("chat", web=True)
    monkeypatch.setattr(skills, "owner_skills", owner_skills)
    monkeypatch.setattr(plugins, "load", load)
    monkeypatch.setattr(osskills, "installed", functools.cache(installed))
    monkeypatch.setattr(skills, "prompt_section", lambda found: section(desktop, found, ()))
    monkeypatch.setattr(skills, "web_section", lambda found: section(web, found, ()))
    monkeypatch.setattr(osskills, "prompt_section", lambda found: section(desktop, (), found))
    monkeypatch.setattr(skills, "skill_operation", skill_operation)
    monkeypatch.setattr(osskills, "os_skill_operation", os_skill_operation)
    monkeypatch.setattr(osskills, "read_part", _python)
    monkeypatch.setattr(skills, "read_part", _python)


def _python(*asked: object, **_more: object) -> None:
    pytest.fail(f"the program did not answer for {asked}")
