"""What both sides of an engine share: here, which of its decisions the audit log keeps."""

import re
from pathlib import Path

import pytest

from jarvis.failures import MAX_AUDIT_TEXT
from jarvis_host.enginelink import DECISIONS, decision

ENGINE = Path(__file__).parents[1] / "cli-rs"


def test_the_decisions_are_those_the_engine_writes() -> None:
    sources = [*ENGINE.glob("engine/src/**/*.rs"), *ENGINE.glob("process/src/**/*.rs")]
    told = {
        name
        for source in sources
        if "test" not in source.name
        for name in re.findall(r'json!\(\{\s*"event":"(\w+)"', source.read_text(encoding="utf-8"))
    }

    assert told == set(DECISIONS)


@pytest.mark.parametrize("name", ["tool_call", "tool_result", "request", "", None, 4])
def test_an_event_about_what_another_did_is_no_decision(name: object) -> None:
    assert decision({"event": name, "op": "send", "verdict": "run"}) is None


def test_a_decision_keeps_its_own_fields_only() -> None:
    long = "x" * (MAX_AUDIT_TEXT + 1)
    event = {"event": "narration_dropped", "op": long, "reason": ["a"], "self": 1, "ts": "now"}

    assert decision(event) == ("narration_dropped", {"op": long[:-1]})
