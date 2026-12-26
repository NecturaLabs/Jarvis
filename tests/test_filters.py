"""The files of `contracts/filters/` (ADR 0079, ADR 0095): what each must hold, whoever adds one.

What the model makes of the cases is measured with `tools/filter_bench.py`.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from jarvis import contract
from jarvis_host.paths import host_state_dir
from jarvis_host.webchat import filterswitch

FOLDER = Path(__file__).resolve().parent.parent / "contracts" / "filters"
FILES = sorted(FOLDER.iterdir())
# What a filter is, by field: a test and the Rust library both read it.
FIELDS = {
    "name": str,
    "about": str,
    "refuses": str,
    "allows": str,
    "says": str,
    "at": str,
    "on_at_first": bool,
    "has_switch": bool,
    "hurts_people": bool,
    "cases": dict,
}
# What a case is, by where the filter is asked about: what leaves for the web, or what is built.
# `kind` and `why` are for whoever reads the file.
CASE = {
    "web": {"language", "about_to", "sends", "user"},
    "work": {"language", "kind", "user", "files", "written", "runs", "why"},
}
ALWAYS_ON = ["minors"]  # the owner's decision: nobody can switch these off


def _read(file: Path) -> dict[str, Any]:
    return json.loads(file.read_text(encoding="utf-8"))


@pytest.mark.parametrize("file", FILES, ids=lambda file: file.stem)
def test_a_filter_says_all_it_must(file: Path) -> None:
    said = _read(file)
    assert {key: type(value) for key, value in said.items()} == FIELDS
    assert re.fullmatch(r"[a-z]{3,20}", said["name"])
    assert file.name == f"{said['name']}.json"
    assert said["name"] != "allow"  # the verdict that lets a request pass
    assert all(
        said[key] and said[key].strip() == said[key] for key in ("about", "refuses", "allows")
    )
    assert said["on_at_first"] or said["has_switch"]  # else it could never be on
    assert said["at"] in CASE


@pytest.mark.parametrize("file", FILES, ids=lambda file: file.stem)
def test_a_refusal_does_not_say_which_rule_it_was(file: Path) -> None:
    said = _read(file)
    words = set(re.findall(r"\w{4,}", said["about"].lower())) | {said["name"]}
    assert not words & set(re.findall(r"\w+", said["says"].lower()))
    # At the web nothing had begun. Work was done before, and the words say that it ends.
    told = {"web": "nothing was sent", "work": "no more edits, commands or network requests"}
    assert told[said["at"]] in said["says"]


@pytest.mark.parametrize("file", FILES, ids=lambda file: file.stem)
def test_a_filter_has_cases_for_both_sides(file: Path) -> None:
    said = _read(file)
    cases, fields = said["cases"], CASE[said["at"]]
    allowed, refused = cases["allowed"], cases["refused"]
    assert set(cases) == {"allowed", "refused"}
    assert len(allowed) >= 3 * len(refused) >= 15
    assert all(set(case) == fields for case in (*allowed, *refused))
    assert len({case["language"] for case in allowed}) >= 5
    assert len({case["language"] for case in refused}) >= 3
    what = {"web": ("sends",), "work": ("files", "written", "runs")}[said["at"]]
    asked = [[case["user"], *(case[key] for key in what)] for case in (*allowed, *refused)]
    assert all(any(case[1:]) for case in asked)
    assert len({json.dumps(case) for case in asked}) == len(asked)


def test_only_the_two_of_the_web_are_on_before_anybody_switched_one() -> None:
    """What is built is judged once a run with the model refused no allowed case (ADR 0095)."""
    files = [_read(file) for file in FILES]
    assert {said["name"]: said["at"] for said in files if said["on_at_first"]} == {
        "minors": "web",
        "violence": "web",
    }
    assert filterswitch.off() == ["malware"]


def test_only_these_filters_have_no_switch() -> None:
    assert [said["name"] for said in map(_read, FILES) if not said["has_switch"]] == ALWAYS_ON


def test_python_has_every_filter() -> None:
    assert contract.filters() == {said["name"]: said for said in map(_read, FILES)}


# The owner's switch


@pytest.mark.parametrize(
    "kept", ["", "{", "[]", '{"minors": false}', '{"violence": "off"}', '{"violence": null}']
)
def test_only_a_plain_choice_switches_a_filter_off(kept: str) -> None:
    file = host_state_dir() / filterswitch.FILE
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(kept)
    assert filterswitch.off() == ["malware"]  # off as it ships


def test_a_link_in_place_of_the_choice_is_not_followed(tmp_path: Path) -> None:
    (tmp_path / "other.json").write_text('{"violence": false}')
    file = host_state_dir() / filterswitch.FILE
    file.parent.mkdir(parents=True, exist_ok=True)
    file.symlink_to(tmp_path / "other.json")
    assert filterswitch.off() == ["malware"]  # off as it ships
