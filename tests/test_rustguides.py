"""What the program is asked for the guides, and what is said without its answer."""

import fcntl
import os
from typing import TYPE_CHECKING, Any

import pytest
from scripted_program import scripts

from jarvis import paths
from jarvis.config import Config, PluginsConfig
from jarvis.operations import OperationError, validate_args
from jarvis.policy import Origin
from jarvis_host import app, osskills, rustguides
from jarvis_host.rustguides import Guides, Prompt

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
    (tmp_path / "omarchy" / "omarchy").mkdir(parents=True)
    guide = tmp_path / "omarchy" / "omarchy" / "SKILL.md"
    guide.write_text("---\ndescription: Python's.\n---\nText.\n", encoding="utf-8")
    for path in (tmp_path / "omarchy", guide.parent):
        path.chmod(0o755)
    guide.chmod(0o644)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(osskills, "ROOT", tmp_path / "omarchy")
    monkeypatch.setattr(osskills, "OWNER", os.getuid())


def _guides(script: Scripted, tmp_path: Path) -> Guides:
    return Guides(Config(data_dir=tmp_path / "data"), script.link)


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
    guides = _guides(script, tmp_path)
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
def test_no_guide_is_listed_without_an_answer(program: Make, tmp_path: Path, body: str) -> None:
    script = program(body)
    if not body:
        script.path.unlink()
    guides = _guides(script, tmp_path)

    assert not guides.section(Prompt("voice"))
    assert not guides.loaded().text("chat")
    assert (guides.every(web=True), guides.every(web=False), guides.catalog()) == ((), (), ())
    assert guides.read_skill(900, VALUES, web=False) == []
    assert guides.os_skill(900, "chat", coding=False) == []


def _after_a_cut_short_update(tmp_path: Path) -> tuple[Path, Config]:
    """Return where a plugin belongs, with only its old copy beside, and settings that enable it."""
    place = tmp_path / "data" / "plugins" / "marketplaces" / "example.org--a--b"
    old = place.with_name(f".{place.name}.old")
    old.mkdir(parents=True)
    (old / "kept").touch()
    enabled = PluginsConfig(enabled=["tidy@market"])
    return place, Config(data_dir=tmp_path / "data", plugins=enabled)


def test_a_plugin_an_update_lost_half_way_is_put_back_before_the_guides_are_read(
    program: Make, tmp_path: Path
) -> None:
    place, config = _after_a_cut_short_update(tmp_path)
    linked = place.parent.with_name("sources")
    linked.symlink_to(tmp_path)  # what a link leads to is not Jarvis's to change
    (tmp_path / ".x.old").mkdir()
    newer = place.with_name("newer")
    newer.mkdir()
    place.with_name(".newer.old").mkdir()
    script = program(f"answer(hear(), done={READ!r})\nhear()\n")

    Guides(config, script.link).catalog()

    assert (place / "kept").is_file()
    assert (tmp_path / ".x.old").is_dir()
    assert newer.with_name(".newer.old").is_dir()


def test_a_plugin_in_the_middle_of_an_update_is_left_alone(program: Make, tmp_path: Path) -> None:
    place, config = _after_a_cut_short_update(tmp_path)
    lock = paths.state_dir() / "plugins.lock"
    lock.parent.mkdir(parents=True)
    script = program(f"answer(hear(), done={READ!r})\nhear()\n")

    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        Guides(config, script.link).catalog()

    assert not place.exists()


def test_the_guides_are_asked_for_again_until_they_were_listed(
    program: Make, tmp_path: Path
) -> None:
    script = program(f"answer(hear())\nanswer(hear(), done={READ!r})\nhear()\n")
    guides = _guides(script, tmp_path)

    assert guides.catalog() == ()
    assert [guide.name for guide in guides.catalog()] == ["omarchy"]
    assert [guide.name for guide in guides.every(web=True)] == ["pc"]


@pytest.mark.parametrize("answer", ["answer(hear())", "answer(hear(), done={'other': 1})"])
def test_a_guide_without_an_answer_is_not_read(program: Make, tmp_path: Path, answer: str) -> None:
    script = program(f"answer(hear(), done={READ!r})\n{answer}\n{answer}\nhear()\n")
    guides = _guides(script, tmp_path)
    (read,) = guides.read_skill(3000, VALUES, web=False)
    (of_omarchy,) = guides.os_skill(3000, "chat", coding=False)

    for asked, args in ((read, {"name": "pc"}), (of_omarchy, {"file": "omarchy/SKILL.md"})):
        with pytest.raises(OperationError, match="could not be read just now"):
            _run(asked, args)


def test_why_a_guide_is_not_read_is_said(program: Make, tmp_path: Path) -> None:
    failed = {"kind": "operation", "text": "pc has only 1 parts."}
    script = program(f"answer(hear(), done={READ!r})\nanswer(hear(), failed={failed!r})\nhear()\n")
    (read,) = _guides(script, tmp_path).read_skill(3000, VALUES, web=True)

    with pytest.raises(OperationError, match="pc has only 1 parts"):
        _run(read, {"name": "pc", "part": 2})


@pytest.mark.parametrize(("name", "origin"), [("tidy:x", "tool_status"), ("mine", "plugin_skill")])
def test_text_of_another_origin_than_the_guide_has_is_not_taken(
    program: Make, tmp_path: Path, name: str, origin: str
) -> None:
    given = {"text": "Said.", "note": "", "origin": origin}
    script = program(f"answer(hear(), done={READ!r})\nanswer(hear(), done={given!r})\nhear()\n")
    (read,) = _guides(script, tmp_path).read_skill(3000, VALUES, web=False)

    with pytest.raises(OperationError, match="could not be read just now"):
        _run(read, {"name": name})


def test_the_prompt_asks_for_the_guides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    def section(_self: Guides, prompt: Prompt) -> str:
        asked.append(prompt.channel)
        return "- The guides of the program.\n"

    monkeypatch.setattr(rustguides.Guides, "section", section)

    assert "- The guides of the program.\n" in app.system_prompt(Config(), "chat")
    assert asked == ["chat"]
