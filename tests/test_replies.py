"""What an answer is checked for, in the cases the Rust engine passes as well."""

import json
from pathlib import Path
from typing import Any

from jarvis import replyguard

CASES: list[dict[str, Any]] = json.loads(
    Path("contracts/cases/replies.json").read_text(encoding="utf-8")
)

# What the engine alone looks for.
ENGINE = {"program_state", "asked_meant"}


def test_an_answer_is_checked_as_the_shared_cases_say() -> None:
    for case in CASES:
        text = case["text"]
        assert {
            "text": text,
            "trimmed": replyguard.trimmed(text).reply,
            "without_lead": replyguard.lead_trimmed(text),
            "may_lead": replyguard.may_lead(text),
            "offer": replyguard.is_offer(text),
        } == {name: value for name, value in case.items() if name not in ENGINE}
