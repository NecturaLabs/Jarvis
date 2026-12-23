"""`calculate` through the Rust program: when Python works a sum out itself, and what is told on.

The tests at the end need the program's test build: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/
examples/relayed`. The calculator's own tests run with the program through `rust_calc_plugin`.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import calc
from jarvis.config import FormatConfig, ToolsConfig
from jarvis_host import rustcalc, toolprogram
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


def test_python_works_sums_out_when_the_setting_says_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(_path: Path) -> None:
        pytest.fail("no program is asked")

    monkeypatch.setattr(toolprogram, "shared", never)
    (op,) = calculator(ToolsConfig(calculate="python"))

    assert op.run({"expression": "1200 + 34"}).text == "1200 + 34 = 1,234"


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
def test_without_an_answer_python_works_the_sum_out(
    monkeypatch: pytest.MonkeyPatch, said: dict[str, Any] | TimeoutError | None
) -> None:
    result = _run(Said(said), monkeypatch)

    assert result.ok
    assert result.text == "2 + 2 = 4"


@pytest.fixture(name="program")
def _program(tmp_path: Path) -> Iterator[ToolProgram]:
    relay = Relay(Nowhere(), tmp_path)
    yield relay.program
    relay.close()


@pytest.mark.skipif(not RELAYED, reason="needs the program's test build")
def test_every_shared_sum_has_its_answer_from_the_program(program: ToolProgram) -> None:
    def answer(expression: str) -> str | None:
        said = program.call("calculate", {"expression": expression}, session="", within=10)
        return cast("dict[str, Any]", said).get("answer")

    assert [case for case in SUMS if answer(case["expression"]) != case["answer"]] == []


@pytest.mark.skipif(not RELAYED, reason="needs the program's test build")
def test_a_refusal_has_the_same_words_and_the_same_next_step(program: ToolProgram) -> None:
    def refused(expression: str) -> tuple[type, str]:
        with pytest.raises(calc.CalcError) as caught:
            work_out(expression)
        return type(caught.value), str(caught.value)

    sums = [
        "", "1 / 0", "5 mod 0", "sqrt(-1)", "log(0)", "log(5, 1)", "log(5, 1 + 1/10**400)",
        "pi / 1e-400", "(-8) ** 0.5", "0 ** -0.5", "0 ** -1", "9 ** 9 ** 9", "exp(1000)", "1e400",
        "1e99999", "2.5!", "(-1)!", "1001!", "!3", "5!!", "round(1, 11)", "round(1, 0.5)", "min()",
        "sqrt(1, 2)", "foo(1)", "x + 1", "tan(pi / 2)", "7%-3", "000 + 1", "max(1,000.5)",
        "(" * 31 + "1" + ")" * 31, "1 + " * 70 + "1", "1" * 301, "1 000 * 2", "1,234 * 2", "05",
        "(1,234 + 1) * 2", "5(3)", "1 < 2", "5j", "'5'", "~5", "5 // // 2", "pi!", "5! !", "mod 3",
        "3 mod", "cos365%", "True", "()", "$5 + 1", "5 km", "round(2, places=1)",
    ]  # fmt: skip
    python = {}
    work_out = calc.evaluate
    for expression in sums:
        python[expression] = refused(expression)
    work_out = rustcalc.worked_out(program)
    assert {expression: refused(expression) for expression in sums} == python


@pytest.mark.skipif(not RELAYED, reason="needs the program's test build")
def test_a_call_without_a_sum_is_not_taken(program: ToolProgram) -> None:
    for args in ({}, {"expression": 2}):
        assert program.call("calculate", args, session="", within=10) is None
