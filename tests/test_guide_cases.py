"""Python lists, writes out and reads guides as the shared cases say.

`contracts/cases/skills.json` holds the cases. The Rust tests of the same file are in
`host-rs/tools-guides/tests/cases.rs`.
"""

import json
import operator
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from jarvis.config import PluginsConfig
from jarvis_host import plugins, skills

if TYPE_CHECKING:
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
        "always_on": [[channel, list(on)] for channel, on in loaded.active],
    }

    assert found == {name: case["found"][name] for name in found}
