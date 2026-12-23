"""The cases both languages read `contracts/operations/` by, against Python."""

import json
from pathlib import Path
from typing import Any

import pytest

from jarvis import offers, operationdata
from jarvis.operations import ArgumentError, Operation, Result, validate_args

CASES: dict[str, Any] = json.loads(
    (Path(__file__).resolve().parent.parent / "contracts/cases/operations.json").read_text("utf-8")
)


@pytest.mark.parametrize("case", CASES["filled"])
def test_a_definition_is_filled_in_as_the_cases_say(case: dict[str, Any]) -> None:
    given = case["given"]
    read = operationdata.parts_of(case["raw"])
    made = read.fill(given) if isinstance(read, operationdata.Open) else read
    assert json.dumps(made) == json.dumps(case["is"])


def test_a_call_is_checked_as_the_cases_say(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(operationdata.DEFINED, "a_test", CASES["tool"])
    monkeypatch.setattr(operationdata, "definition", operationdata.definition.__wrapped__)
    op = Operation.of("a_test", lambda _args: Result(""))
    for call in CASES["checked"]:
        said: dict[str, Any]
        try:
            clean = validate_args(op, call["args"])
        except ArgumentError as exc:
            said = {"refused": str(exc)}
        else:
            said = {"is": clean, "summary": op.spoken_summary(clean)}
        assert json.dumps({"args": call["args"], **said}) == json.dumps(call)


@pytest.mark.parametrize("case", CASES["offered"])
def test_a_front_is_offered_what_the_cases_say(case: dict[str, Any]) -> None:
    offer = offers.offer(case["front"], case["channel"], frozenset(case["off"]))
    asked = [*case["lacks"], *reversed(case["has"])]
    assert offer.kept((name, name) for name in asked) == case["has"]
