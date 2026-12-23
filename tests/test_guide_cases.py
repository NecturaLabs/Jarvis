"""Python lists, writes out and reads guides as the shared cases say.

`contracts/cases/skills.json` holds the cases. The Rust tests of the same file are in
`host-rs/tools-guides/tests/cases.rs`.
"""

import json
import operator
import os
from pathlib import Path
from typing import Any

import pytest

from jarvis.config import PluginsConfig
from jarvis.operations import OperationError, Result
from jarvis_host import app, osskills, plugins, skills
from jarvis_host.osskills import OsSkill
from jarvis_host.rustguides import Prompt
from jarvis_host.skills import Skill

CASES: dict[str, list[dict[str, Any]]] = json.loads(
    Path("contracts/cases/skills.json").read_text(encoding="utf-8")
)
ME = os.getuid()


def filled(text: str | list[Any]) -> str:
    """Return a text of a case: as it is, or in pieces that are each repeated."""
    if isinstance(text, str):
        return text
    return "".join(piece * times for piece, times in text)


def write(files: list[Any], folder: Path) -> None:
    """Make the files of a case: each a path with a text, a mode or what a link leads to."""
    for one in files:
        path = folder / one["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        if "link" in one:
            path.symlink_to(folder / one["link"])
        elif "text" in one:
            path.write_bytes(filled(one["text"]).encode())
        else:
            path.mkdir(exist_ok=True)
    for path in folder.rglob("*"):
        if not path.is_symlink():
            path.chmod(0o755 if path.is_dir() else 0o644)
    for one in files:
        if "mode" in one:
            (folder / one["path"]).chmod(int(one["mode"], 8))


def _row(skill: Skill) -> list[object]:
    return [skill.name, skill.description, len(skill.body), list(skill.requires)]


def _said(result: Result) -> list[str]:
    return [result.text, result.note, result.origin.value]


@pytest.mark.parametrize("case", CASES["listed"], ids=operator.itemgetter("about"))
def test_guides_are_listed_as_the_shared_cases_say(case: dict[str, Any], tmp_path: Path) -> None:
    write(case["files"], tmp_path)
    settings = PluginsConfig.model_validate(case["settings"])

    own, left_out = skills.owner_skills(tmp_path / "own")
    loaded = plugins.load(settings, tmp_path)
    found = {
        "own": [_row(skill) for skill in own],
        "left_out": [why.replace(str(tmp_path), "") for why in left_out],
        "plugins": [_row(skill) for skill in loaded.skills],
        "notes": list(loaded.notes),
        "listed": [s.name for s in skills.available(tmp_path / "own", extra=loaded.skills)],
        "always_on": [[channel, list(on)] for channel, on in loaded.active],
        "omarchy": [
            [skill.name, skill.description, list(skill.files)]
            for skill in osskills.installed(tmp_path / "omarchy", ME)
        ],
    }

    assert found == case["found"]


@pytest.mark.parametrize("case", CASES["prompts"], ids=operator.itemgetter("about"))
def test_the_prompt_lists_guides_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    asked = case["asked"]
    prompt = Prompt(asked["channel"], web=asked["web"], coding=asked["coding"])
    found = tuple(
        Skill(
            one["name"],
            one["description"],
            "",
            owner=one["kind"] == "own",
            plugin=one["kind"] == "plugin",
            requires=tuple(one["requires"]),
        )
        for one in asked["guides"]
    )
    offered = asked["offered"]
    usable = skills.usable(found, None if offered is None else offered.__contains__)
    listed = tuple(s for s in usable if asked["reads"] and s.name not in asked["always_on"])
    catalog = tuple(OsSkill(one["name"], one["description"], ()) for one in asked["omarchy"])
    shown = osskills.available(catalog, prompt.channel, coding=prompt.coding)

    text = (
        skills.web_section(listed)
        if prompt.web
        else skills.prompt_section(listed) + osskills.prompt_section(shown)
    )

    assert text == case["text"]


@pytest.mark.parametrize("case", CASES["read"], ids=operator.itemgetter("about"))
def test_a_guide_is_read_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    setting = case["setting"]
    skill = None
    if (guide := setting["guide"]) is not None:
        kind, body = guide["kind"], filled(guide["body"])
        if kind == "shipped" and setting["offered"] is not None:
            body = app.offered_lines(body, frozenset(setting["offered"]))
        skill = Skill(guide["name"], "", body, owner=kind == "own", plugin=kind == "plugin")

    try:
        said: object = _said(
            skills.read_part(
                skill, case["part"], max_chars=setting["room"], values=setting["values"]
            )
        )
    except OperationError as exc:
        said = str(exc)

    assert said == case["said"]


@pytest.mark.parametrize("case", CASES["omarchy"], ids=operator.itemgetter("about"))
def test_a_file_of_omarchy_is_read_as_the_shared_cases_say(
    case: dict[str, Any], tmp_path: Path
) -> None:
    write(case["files"], tmp_path)
    asked = case["asked"]
    place = osskills.Place(case["room"], tmp_path / "omarchy", ME)

    try:
        said: object = _said(
            osskills.read_part(asked["file"], asked["part"], asked["version"], place)
        )
    except OperationError as exc:
        said = str(exc)

    assert said == case["said"]
