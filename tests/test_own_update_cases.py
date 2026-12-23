"""`jarvisctl update` does with the checkout what `contracts/cases/own-updates.json` recorded."""

import json
from pathlib import Path
from typing import Any

import own_update_cases
import pytest

ROOT = Path(__file__).resolve().parent.parent
CASES: dict[str, Any] = json.loads(
    (ROOT / "contracts" / "cases" / "own-updates.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("at", range(len(CASES["cases"])))
def test_an_update_does_as_recorded(
    at: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    case = CASES["cases"][at]

    does = own_update_cases.answer(tmp_path, monkeypatch, capsys, case, CASES["runs"])

    # What settings are refused for is not recorded: each language has a library's words there.
    assert {name: does[name] for name in case["does"]} == case["does"]
