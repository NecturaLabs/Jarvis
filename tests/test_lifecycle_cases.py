"""`jarvisctl start`, `stop` and `restart` do what `contracts/cases/lifecycle.json` recorded."""

import json
from pathlib import Path
from typing import Any

import lifecycle_cases
import pytest

ROOT = Path(__file__).resolve().parent.parent
CASES: dict[str, Any] = json.loads(
    (ROOT / "contracts" / "cases" / "lifecycle.json").read_text(encoding="utf-8")
)
# With settings that are refused only the Rust program stops Jarvis, and refuses a restart. Python's
# commands go next, so they stay as they were.
SAME = [
    at
    for at, case in enumerate(CASES["cases"])
    if case["command"] == "start" or not case["about"].startswith("the settings are broken")
]


@pytest.mark.parametrize("at", SAME)
def test_a_command_does_as_recorded(
    at: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    case = CASES["cases"][at]

    does = lifecycle_cases.answer(tmp_path, monkeypatch, capsys, case, CASES["runs"])

    assert does == case["does"]
