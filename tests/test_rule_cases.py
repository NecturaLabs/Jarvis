"""Rules on words and numbers that Python and Rust hold alike (`contracts/cases`)."""

import json
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

from jarvis import calc, grounding, numbersource

type Json = dict[str, Any]
CASES = Path("contracts/cases")


def _cases(name: str, group: str = "") -> list[Json]:
    held = json.loads((CASES / f"{name}.json").read_text(encoding="utf-8"))
    return held[group] if group else held


def _answer(expression: str) -> str | None:
    try:
        return calc.evaluate(expression)
    except calc.CalcError:
        return None


def test_a_sum_has_the_shared_answer() -> None:
    cases = _cases("sums")
    assert [case for case in cases if _answer(case["expression"]) != case["answer"]] == []


def test_a_text_gives_the_shared_numbers() -> None:
    def fits(case: Json) -> bool:
        found = set(numbersource.numbers_in(case["text"]))
        given, others = (
            {Fraction(Decimal(number)) for number in case[key]} for key in ("gives", "not")
        )
        return given <= found and not others & found

    assert [case for case in _cases("numbers") if not fits(case)] == []


def test_a_target_is_whose_the_shared_case_says() -> None:
    def taken(case: Json) -> bool:
        outside = [("web", text) for text in case["outside"]]
        return bool(grounding.taken_from(case["value"], case["words"], outside))

    assert [case for case in _cases("targets") if taken(case) is not case["taken"]] == []


def test_an_effect_is_whose_the_shared_case_says() -> None:
    def fits(case: Json) -> bool:
        args, words = case["args"], case["words"]
        return (
            grounding.owns_effect(args, words) is case["said"]
            and grounding.repeats(args, case["before"], words) is case["repeats"]
        )

    assert [case for case in _cases("effects", "calls") if not fits(case)] == []


def test_a_text_is_the_users_as_the_shared_case_says() -> None:
    def fits(case: Json) -> bool:
        text, words = case["text"], case["words"]
        return (
            grounding.owned(text, words) is case["half"]
            and grounding.owned(text, words, share=1.0) is case["all"]
        )

    assert [case for case in _cases("effects", "texts") if not fits(case)] == []
