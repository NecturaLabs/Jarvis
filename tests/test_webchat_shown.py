"""What a page is shown of a kept reply: the same from Python as from the Rust web server.

`contracts/cases/shown.json` holds what is kept and what is shown of it. The Rust test of the same
file is in `host-rs/web/src/shown.rs`.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis_host.webchat import steps, verification, wire

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest

CASES = json.loads(
    (Path(__file__).parents[1] / "contracts/cases/shown.json").read_text(encoding="utf-8")
)
SHOWN: dict[str, Callable[[str], object]] = {
    "steps": steps.read_trace,
    "todos": wire.read_todos,
    "reply": lambda kept: verification.without_echoes(kept, keep_first=True),
    "cut": lambda kept: steps.shown(kept, 60),
}


def test_what_is_kept_is_shown_as_the_shared_cases_say(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(steps, "private_values", lambda: tuple(CASES["told"]["private"]))
    wrong = [case for case in CASES["cases"] if SHOWN[case["as"]](case["kept"]) != case["shown"]]
    assert not wrong
    assert {case["as"] for case in CASES["cases"]} == SHOWN.keys()


def test_the_cases_tell_rust_the_receipts_python_adds() -> None:
    told = CASES["told"]
    receipt = verification.RECEIPT_SENTENCE.pattern
    assert (told["receipt_label"], told["receipt"]) == (verification.LABEL, receipt)
