"""What an answer is checked for, in the cases the Rust engine passes as well."""

import json
from pathlib import Path
from typing import Any

from jarvis import replyguard
from jarvis.agent.claims import asks_what_was_meant, tells_program_state

CASES: list[dict[str, Any]] = json.loads(
    Path("contracts/cases/replies.json").read_text(encoding="utf-8")
)


def test_an_answer_is_checked_as_the_shared_cases_say() -> None:
    for case in CASES:
        text = case["text"]
        assert {
            "text": text,
            "trimmed": replyguard.trimmed(text).reply,
            "without_lead": replyguard.lead_trimmed(text),
            "may_lead": replyguard.may_lead(text),
            "offer": replyguard.is_offer(text),
            "program_state": tells_program_state(text),
            "asked_meant": asks_what_was_meant(text),
        } == case
