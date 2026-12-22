"""Where an answer is cut for speech, in the cases the Rust engine passes as well."""

import json
from pathlib import Path
from typing import Any

from jarvis.sentences import first_clause_end, looped_at, sentence_end

CASES: dict[str, list[dict[str, Any]]] = json.loads(
    Path("contracts/cases/sentences.json").read_text(encoding="utf-8")
)


def _whole(text: str) -> list[str]:
    pieces: list[str] = []
    start = 0
    while (end := sentence_end(text, start)) is not None:
        pieces.append(text[start:end].strip())
        start = end
    return pieces


def test_an_answer_is_cut_where_the_shared_cases_say() -> None:
    for case in CASES["sentences"]:
        assert _whole(case["text"]) == case["whole"], case["text"]
    for case in CASES["clauses"]:
        end = first_clause_end(case["text"])
        assert (None if end is None else case["text"][:end]) == case["first"], case["text"]
    for case in CASES["loops"]:
        at = looped_at(case["text"])
        assert (None if at is None else case["text"][:at]) == case["kept"], case["text"]
