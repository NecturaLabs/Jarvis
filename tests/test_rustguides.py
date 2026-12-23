"""Which side answers for the guides, and Python going on when the program does not."""

import os
from typing import TYPE_CHECKING, Any

import pytest
from guide_trees import Trees
from scripted_program import scripts

from jarvis.config import Config, PluginsConfig
from jarvis.config_tools import ToolsConfig
from jarvis.operations import OperationError, validate_args
from jarvis.policy import Origin
from jarvis_host import app, osskills, plugins, rustguides, skills
from jarvis_host.rustguides import Guides, Prompt, RustGuides, guides_for

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from scripted_program import Make, Scripted

    from jarvis.operations import Operation, Result

GUIDE = {"name": "mine", "description": "D.", "body": "Theirs.\n", "kind": "own", "requires": []}
SHIPPED = GUIDE | {"name": "pc", "kind": "shipped", "requires": ["pc_stats"]}
PLUGIN = GUIDE | {"name": "tidy:x", "kind": "plugin"}
READ = {
    "desktop": [SHIPPED, GUIDE, PLUGIN],
    "web": [SHIPPED],
    "left_out": [],
    "plugins": {
        "guides": [PLUGIN],
        "notes": [],
        "sections": [["tidy:x", "Always.\n"]],
        "active": [["chat", ["tidy:x"]], ["voice", []], ["coding", []]],
    },
    "omarchy": {
        "guides": [{"name": "omarchy", "description": "O.", "files": ["SKILL.md"]}],
        "left_out": [["omarchy", "more.md"]],
    },
}
VALUES = {"x": "1"}


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    folder = tmp_path / "program"
    folder.mkdir()
    with scripts(folder, monkeypatch) as make:
        yield make


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - no test reads this PC's
def _places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = Trees(4)
    tree.plain = True
    own = tmp_path / "config" / "jarvis" / "skills"
    own.parent.mkdir(parents=True)
    tree.own(own)
    (tmp_path / "omarchy" / "omarchy").mkdir(parents=True)
    guide = tmp_path / "omarchy" / "omarchy" / "SKILL.md"
    guide.write_text("---\ndescription: Python's.\n---\nText.\n", encoding="utf-8")
    for path in (tmp_path / "omarchy", guide.parent):
        path.chmod(0o755)
    guide.chmod(0o644)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(osskills, "ROOT", tmp_path / "omarchy")
    monkeypatch.setattr(osskills, "OWNER", os.getuid())


def _both(script: Scripted, tmp_path: Path) -> tuple[RustGuides, Guides]:
    config = Config(data_dir=tmp_path / "data")
    render = app.offered_lines
    return RustGuides(config, render, script.link), Guides(config, render)


def _run(operation: Operation, args: dict[str, Any]) -> Result:
    return operation.run(validate_args(operation, args))


def test_the_program_lists_once_and_answers_for_both_tools_and_the_prompt(
    program: Make, tmp_path: Path
) -> None:
    given = {"text": "Said.", "note": "N.", "origin": "plugin_skill"}
    script = program(
        f"answer(hear(), done={READ!r})\n"
        "answer(hear(), done='The list.')\n"
        f"answer(hear(), done={given!r})\n"
        f"answer(hear(), done={given | {'origin': 'os_skill'}!r})\nhear()\n"
    )
    guides, _ = _both(script, tmp_path)
    prompt = Prompt("chat", offered=frozenset({"read_skill"}))

    assert [guides.section(prompt), guides.section(prompt)] == ["The list."] * 2
    assert guides.loaded().text("chat") == "\nAlways.\n"
    offered = frozenset({"read_skill"})
    (read,) = guides.read_skill(3000, VALUES, web=False, offered=offered)
    (of_omarchy,) = guides.os_skill(3000, "chat", coding=False)
    first = _run(read, {"name": "tidy:x", "part": 2})
    second = _run(of_omarchy, {"file": "omarchy/SKILL.md"})

    assert read.parameters["properties"]["name"]["enum"] == ["mine", "tidy:x"]
    assert (first.text, first.note, first.origin) == ("Said.", "N.", Origin.PLUGIN_SKILL)
    assert second.origin is Origin.OS_SKILL
    listing, written, reading, omarchy = script.told[1:]
    assert listing["setting"] == {
        "own": str(tmp_path / "config/jarvis/skills"),
        "plugins": str(tmp_path / "data/plugins"),
        "settings": PluginsConfig().model_dump(mode="json"),
        "omarchy": {"root": str(tmp_path / "omarchy"), "owner": os.getuid()},
    }
    assert written["args"]["always_on"] == ["tidy:x"]
    assert reading["args"] == {"part": 2}
    assert reading["setting"] == {
        "guide": {"name": "tidy:x", "body": "Theirs.\n", "kind": "plugin"},
        "values": VALUES,
        "offered": ["read_skill"],
        "room": 3000,
    }
    assert omarchy["args"] == {"file": "omarchy/SKILL.md", "part": 1, "version": None}
    assert omarchy["setting"]["listed"] == ["omarchy/SKILL.md"]


@pytest.mark.parametrize(
    "body", ["", "hear()\n", "answer(hear())\n" * 9, "answer(hear(), done={'other': 1})\n" * 9]
)
def test_python_answers_when_the_program_does_not(program: Make, tmp_path: Path, body: str) -> None:
    script = program(body)
    if not body:
        script.path.unlink()
    rust, python = _both(script, tmp_path)
    prompt = Prompt("voice", offered=frozenset({"pc_stats"}))
    offered = frozenset({"pc_stats"})

    assert python.section(prompt)
    assert rust.section(prompt) == python.section(prompt)
    assert (rust.loaded(), rust.catalog()) == (python.loaded(), python.catalog())
    for web in (True, False):
        assert rust.every(web=web) == python.every(web=web)
        ((one,), (other,)) = (
            side.read_skill(900, VALUES, web=web, offered=offered) for side in (rust, python)
        )
        assert one.parameters == other.parameters
        assert _run(one, {"name": "pc"}) == _run(other, {"name": "pc"})
    ((one,), (other,)) = (side.os_skill(900, "chat", coding=False) for side in (rust, python))
    assert _run(one, {"file": "omarchy/SKILL.md"}) == _run(other, {"file": "omarchy/SKILL.md"})


def test_why_a_guide_is_not_read_is_said_as_python_says_it(program: Make, tmp_path: Path) -> None:
    failed = {"kind": "operation", "text": "pc has only 1 parts."}
    script = program(f"answer(hear(), done={READ!r})\nanswer(hear(), failed={failed!r})\nhear()\n")
    (read,) = _both(script, tmp_path)[0].read_skill(3000, VALUES, web=True)

    with pytest.raises(OperationError, match="pc has only 1 parts"):
        _run(read, {"name": "pc", "part": 2})


@pytest.mark.parametrize(("name", "origin"), [("tidy:x", "tool_status"), ("mine", "plugin_skill")])
def test_text_of_another_origin_than_the_guide_has_is_not_taken(
    program: Make, tmp_path: Path, name: str, origin: str
) -> None:
    given = {"text": "Said.", "note": "", "origin": origin}
    script = program(f"answer(hear(), done={READ!r})\nanswer(hear(), done={given!r})\nhear()\n")
    (read,) = _both(script, tmp_path)[0].read_skill(3000, VALUES, web=False)

    said = _run(read, {"name": name})

    assert "Theirs." in said.text
    assert (said.origin is Origin.PLUGIN_SKILL) == (name == "tidy:x")


def test_the_setting_chooses_the_side(tmp_path: Path) -> None:
    build = str(tmp_path / "jarvis-tools")
    rust = Config(tools=ToolsConfig(program=build))

    assert ToolsConfig.without_program().guides == "python"
    python = Config(tools=ToolsConfig(guides="python"))
    assert type(guides_for(python, app.offered_lines)) is Guides
    assert type(guides_for(rust, app.offered_lines)) is RustGuides


def test_the_prompt_and_the_tools_ask_the_chosen_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    def section(_self: Guides, prompt: Prompt) -> str:
        asked.append(prompt.channel)
        return "- The guides of the chosen side.\n"

    monkeypatch.setattr(rustguides.Guides, "section", section)

    assert "- The guides of the chosen side.\n" in app.system_prompt(Config(), "chat")
    assert asked == ["chat"]
    assert skills.MAX_BODY_BYTES == plugins.MAX_SKILL_BYTES  # one bound for the parts of both
