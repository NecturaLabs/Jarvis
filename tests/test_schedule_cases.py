"""What the voice says of a reminder that is due, for the cases that the Rust crate has as well
(`contracts/cases/schedule.json`, `host-rs/schedule/tests/cases.rs`)."""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import pytest

from jarvis_host.schedule import (
    Due,
    Job,
    missed_words,
    reminder_words,
    scheduled_request,
    unsure_words,
)

CASES: Final[dict[str, Any]] = json.loads(
    (Path(__file__).parents[1] / "contracts/cases/schedule.json").read_text()
)
TEA: Final = Job(7, "remind", "tea", "none", "", (), 0, 0.0)


@pytest.mark.parametrize("case", CASES["late"], ids=json.dumps)
def test_a_job_that_came_late(case: dict[str, Any]) -> None:
    due = Due(replace(TEA, action=case["action"], repeat=case["repeat"]), case["late_s"])
    assert due.missed is case["missed"]
    assert reminder_words(due) == case["reminder"]


def test_the_words_around_a_request() -> None:
    words = CASES["words"]
    job = replace(TEA, action="do", text=words["text"])
    assert missed_words(job) == words["missed"]
    assert unsure_words(job) == words["unsure"]
    assert unsure_words(replace(job, action="remind")) == words["unsure_reminder"]
    assert scheduled_request(job) == words["request"]
