"""`jarvisctl setup` does what `contracts/cases/setup.json` recorded."""

import json
from pathlib import Path
from typing import Any

import pytest
import setup_cases

ROOT = Path(__file__).resolve().parent.parent
CASES: dict[str, Any] = json.loads(
    (ROOT / "contracts" / "cases" / "setup.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("at", range(len(CASES["cases"])))
def test_a_setup_does_as_recorded(
    at: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    case = CASES["cases"][at]

    does = setup_cases.answer(tmp_path, monkeypatch, capsys, case, CASES)

    assert does == case["does"]
