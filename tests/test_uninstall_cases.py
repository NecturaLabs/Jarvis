"""`jarvisctl uninstall` does what `contracts/cases/uninstall.json` recorded."""

import json
from pathlib import Path
from typing import Any

import pytest
import uninstall_cases

ROOT = Path(__file__).resolve().parent.parent
CASES: dict[str, Any] = json.loads(
    (ROOT / "contracts" / "cases" / "uninstall.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("at", range(len(CASES["cases"])))
def test_an_uninstall_does_as_recorded(
    at: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    case = CASES["cases"][at]

    does = uninstall_cases.answer(tmp_path, monkeypatch, capsys, case, CASES["runs"])

    assert does == case["does"]
