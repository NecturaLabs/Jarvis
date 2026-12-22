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


@pytest.mark.parametrize("at", range(len(CASES["cases"])))
def test_a_command_does_as_recorded(
    at: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    case = CASES["cases"][at]

    does = lifecycle_cases.answer(tmp_path, monkeypatch, capsys, case, CASES["runs"])

    assert does == case["does"]
