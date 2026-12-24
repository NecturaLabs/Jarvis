"""`calculate` through the Rust program: what is told on, and what comes of no answer.

The tests at the end need the program's test build: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/
examples/relayed`.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis.config import FormatConfig, ToolsConfig
from jarvis.operations import OperationError
from jarvis_host import toolprogram
from jarvis_host.rustcalc import calculator

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jarvis.operations import Result
    from jarvis_host.toolprogram import ToolProgram

SUMS = json.loads(Path("contracts/cases/sums.json").read_text(encoding="utf-8"))


class Said:
    """A program that answers each call with `said`, or hangs when that is an error."""

    def __init__(self, said: dict[str, Any] | TimeoutError | None) -> None:
        super().__init__()
        self.said = said
        self.asked: list[tuple[str, dict[str, Any]]] = []

    def call(self, name: str, args: dict[str, Any], **_how: object) -> dict[str, Any] | None:
        """Note the call and answer it, or hang."""
        self.asked.append((name, args))
        if isinstance(self.said, TimeoutError):
            raise self.said
        return self.said


def _run(program: Said, monkeypatch: pytest.MonkeyPatch, expression: str = "2 + 2") -> Result:
    monkeypatch.setattr(toolprogram, "shared", lambda _path: program)
    (op,) = calculator(ToolsConfig(), FormatConfig(thousands_separator=" "))
    return op.run({"expression": expression})


def test_the_programs_answer_is_given_in_the_configured_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    program = Said({"answer": "1234567.5"})  # no sum of Python's

    assert _run(program, monkeypatch).text == "2 + 2 = 1 234 567.5"
    assert program.asked == [("calculate", {"expression": "2 + 2"})]


@pytest.mark.parametrize(
    ("unreadable", "ends"),
    [
        (True, "Write it again correctly and call it again."),
        (False, "Tell the owner in a few words."),
    ],
)
def test_a_sum_the_program_refuses_is_not_worked_out_here(
    monkeypatch: pytest.MonkeyPatch, *, unreadable: bool, ends: str
) -> None:
    result = _run(Said({"why": "it is odd", "unreadable": unreadable}), monkeypatch)

    assert not result.ok
    assert result.text == f'Failed: "2 + 2" could not be worked out: it is odd. {ends}'


@pytest.mark.parametrize(
    "said",
    [None, {}, TimeoutError(), {"answer": 4.5}, {"why": "no"}, {"why": 1, "unreadable": True}],
)
def test_without_an_answer_the_sum_fails(
    monkeypatch: pytest.MonkeyPatch, said: dict[str, Any] | TimeoutError | None
) -> None:
    with pytest.raises(OperationError, match="did not answer"):  # nothing is wrong with the sum
        _run(Said(said), monkeypatch)


@pytest.fixture(name="program")
def _program(tmp_path: Path) -> Iterator[ToolProgram]:
    relay = Relay(Nowhere(), tmp_path)
    yield relay.program
    relay.close()


@pytest.mark.skipif(not RELAYED, reason="needs the program's test build")
def test_every_shared_sum_has_its_answer_or_its_reason_from_the_program(
    program: ToolProgram,
) -> None:
    def said(expression: str) -> dict[str, Any] | None:
        return program.call("calculate", {"expression": expression.strip()}, session="", within=10)

    def expected(case: dict[str, Any]) -> dict[str, Any]:
        if case["answer"] is not None:
            return {"answer": case["answer"]}
        return {"why": case["why"], "unreadable": case["unreadable"]}

    assert [case for case in SUMS if said(case["expression"]) != expected(case)] == []


@pytest.mark.skipif(not RELAYED, reason="needs the program's test build")
def test_a_call_without_a_sum_is_not_taken(program: ToolProgram) -> None:
    for args in ({}, {"expression": 2}):
        assert program.call("calculate", args, session="", within=10) is None
