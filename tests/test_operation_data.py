"""What each operation is, as `contracts/operations/` holds it and `Operation.of` builds it."""

import json
import math
import re
from pathlib import Path
from typing import Any

import pytest
from test_product_rules import scan_operation_names

from jarvis import contract, operationdata, toolgroups
from jarvis.operations import Operation, Result, validate_args

FOLDER = Path(__file__).resolve().parent.parent / "contracts" / "operations"
CODE = Path(__file__).resolve().parent.parent / "packages"
RUST = CODE.parent / "host-rs"
SHAPES = {"object", "string", "integer", "number", "boolean", "array"}


def _run(_args: dict[str, Any]) -> Result:
    return Result("done")


def _schemas(value: object) -> list[dict[str, Any]]:
    """Return every schema in one, itself first."""
    if isinstance(value, list):
        return [found for item in value for found in _schemas(item)]
    if not isinstance(value, dict):
        return []
    inner = [value] if isinstance(value.get("type"), str) else []
    return inner + [found for part in value.values() for found in _schemas(part)]


def _define(monkeypatch: pytest.MonkeyPatch, **said: object) -> None:
    """Add `a_test` to the contract, for one test."""
    raw = {"parameters": {"type": "object", "properties": {}}, "description": "d", **said}
    monkeypatch.setitem(operationdata.DEFINED, "a_test", raw)
    fresh = operationdata.definition.__wrapped__  # the one that remembers would keep it
    monkeypatch.setattr(operationdata, "definition", fresh)


def test_every_file_is_read_and_defines_an_operation_once() -> None:
    files = {file.stem for file in FOLDER.iterdir()} - {"index"}
    assert set(operationdata.INDEX["groups"]) == files
    assert len(operationdata.INDEX["groups"]) == len(files)
    names = [
        name
        for file in files
        for name in json.loads((FOLDER / f"{file}.json").read_text(encoding="utf-8"))["operations"]
    ]
    assert sorted(names) == sorted(set(names)) == sorted(operationdata.DEFINED)
    assert len(names) >= 90


def test_no_operation_of_the_contract_suggests_a_second_agent() -> None:
    """The scan of `test_product_rules.py` reads the code; these names are in the contract."""
    for name in operationdata.DEFINED:
        tool = name.partition("@")[0]
        assert re.fullmatch(r"[a-z]+(?:_[a-z]+)*", tool)
        assert scan_operation_names("jarvis/x.py", f"Operation({tool!r}, 'd', {{}}, run)") == []


def test_every_operation_is_built_from_the_contract_and_none_is_left_over() -> None:
    code = "\n".join(file.read_text(encoding="utf-8") for file in CODE.glob("*/src/**/*.py"))
    assert not re.search(r"(?<![\w.])Operation\((?!\))", code.replace("class Operation", ""))
    # Jarvis Web's server does some in Rust alone.
    rust = [file.read_text(encoding="utf-8") for file in RUST.glob("*/src/**/*.rs")]
    code = "\n".join([code, *rust])
    quoted = {name for name in operationdata.DEFINED if f'"{name}"' in code}
    assert set(operationdata.DEFINED) == quoted


@pytest.mark.parametrize("name", operationdata.DEFINED)
def test_a_definition_says_what_the_model_and_the_checks_need(name: str) -> None:
    said = operationdata.definition(name)
    fields = set(Operation.__dataclass_fields__) - {"name", "run"}
    assert set(said.fields) <= fields
    assert said.fields["description"]
    assert said.fields["parameters"]["type"] == "object"
    props = said.fields["parameters"]["properties"]
    assert {spec["type"] for spec in _schemas(said.fields["parameters"])} <= SHAPES
    for rule in ("clamped", "hashed", "verbatim", "targets"):
        # The bindings of memory and notes are hashed too, which are no arguments of the model.
        bound = {"was", "had", "drops", "window_identity"}
        assert set(said.fields.get(rule, ())) - bound <= set(props)
    assert set(said.web.get("arguments", {})) <= set(props)
    pattern = said.raw.get("summary", "")
    assert set(re.findall(r"\{([a-z_]+)", pattern)) <= set(props)


def test_places_are_filled_in_and_a_place_alone_keeps_its_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = {
        "type": "object",
        "properties": {
            "n": {"type": "integer", "minimum": 1, "maximum": "{most}"},
            "to": {"type": "string", "enum": ["here", "{*places}"], "description": "Up to {most}"},
            "x": {"type": "string", "pattern": "a{1,3}{$}?"},
        },
    }
    _define(monkeypatch, description="At {name}'s.", parameters=schema)

    op = Operation.of("a_test", _run, {"name": "Ada {most}", "most": 7, "places": ["a", "b"]})

    assert op.description == "At Ada {most}'s."  # what is filled in is not read again
    props = op.parameters["properties"]
    assert props["n"] == {"type": "integer", "minimum": 1, "maximum": 7}
    assert props["to"] == {"type": "string", "enum": ["here", "a", "b"], "description": "Up to 7"}
    assert props["x"]["pattern"] == "a{1,3}{$}?"


def test_a_part_is_said_only_when_its_condition_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    schema = {
        "type": "object",
        "properties": {
            "a": {"$when": "wide", "type": "string"},
            "b": {"type": "string", "enum": ["x", {"$when": "!wide", "$say": "y"}]},
        },
        "required": [{"$when": ["wide", "open"], "$say": "a"}],
    }
    pieces = ["Do it", {"$when": "wide", "$say": " widely ({how})"}, "."]
    _define(monkeypatch, description=pieces, parameters=schema)

    wide = Operation.of("a_test", _run, {"wide": True, "open": True, "how": "so"})
    narrow = Operation.of("a_test", _run, {"wide": False, "open": True, "how": ""})

    assert (wide.description, narrow.description) == ("Do it widely (so).", "Do it.")
    assert wide.parameters["required"] == ["a"]
    assert wide.parameters["properties"]["a"] == {"type": "string"}
    assert wide.parameters["properties"]["b"]["enum"] == ["x"]
    assert narrow.parameters == {
        "type": "object",
        "properties": {"b": {"type": "string", "enum": ["x", "y"]}},
        "required": [],
    }


@pytest.mark.parametrize("given", [None, {}, {"most": 1, "more": 2}, {"more": 1}])
def test_a_place_that_is_missing_or_unknown_is_an_error(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, Any] | None
) -> None:
    _define(monkeypatch, description="{most}")
    with pytest.raises(ValueError, match="it needs"):
        Operation.of("a_test", _run, given)


def test_an_operation_the_contract_lacks_or_a_field_it_holds_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="defines no operation"):
        Operation.of("brew_coffee", _run)
    _define(monkeypatch, side_effect=False)
    with pytest.raises(TypeError):
        Operation.of("a_test", _run, side_effect=True)


def test_a_summary_names_the_arguments_or_what_stands_for_one_not_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _define(monkeypatch, summary="move {what|that} to {place}")
    op = Operation.of("a_test", _run)
    assert op.spoken_summary({"what": "{place}", "place": 3}) == "move {place} to 3"
    assert op.spoken_summary({}) == "move that to "


def test_values_of_other_contracts_are_taken_from_there() -> None:
    schedule = operationdata.definition("schedule_add").fields["parameters"]["properties"]
    assert schedule["repeat"]["enum"] == contract.SCHEDULE["repeats"]
    assert schedule["in_minutes"]["maximum"] == contract.SCHEDULE["limits"]["in_minutes"]
    languages = operationdata.limit("set_persona", "language", "enum")
    assert languages == ["", *contract.LANGUAGES["spoken"]]
    assert "at most 30 seconds" in operationdata.definition("sing").fields["description"]


def test_what_is_said_of_a_number_is_that_number() -> None:
    delay = contract.DESKTOP["power"]["delay_s"]
    assert math.isclose(delay, 10)
    assert "ten seconds later" in operationdata.definition("pc_power").fields["description"]
    most = operationdata.limit("sing", "notes", "maxItems")
    assert f"and {most} notes each" in operationdata.definition("sing").fields["description"]


def test_the_same_name_for_the_web_is_the_same_tool() -> None:
    op = Operation.of("run_command@web", _run, {"seconds": 90})
    assert op.name == "run_command"
    assert "90 seconds" in op.description
    assert validate_args(op, {"command": "ls"}) == {"command": "ls"}


def test_the_groups_are_those_of_the_files() -> None:
    assert toolgroups.CORE.name == "core"
    assert "documents" not in {group.name for group in toolgroups.GROUPS}
    for group in (toolgroups.CORE, *toolgroups.GROUPS):
        assert len(set(group.tools)) == len(group.tools)
        assert {tool for _, needs in group.parts for tool in needs} <= set(group.tools)
    assert toolgroups.group_name("run_command") == "system"
