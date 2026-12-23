"""Strata is kept current as `contracts/cases/strata-updates.json` recorded."""

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import strata_update_cases

if TYPE_CHECKING:
    from services_cases import Case

ROOT = Path(__file__).resolve().parent.parent
CASES: list[Case] = json.loads(
    (ROOT / "contracts" / "cases" / "strata-updates.json").read_text(encoding="utf-8")
)["cases"]


@pytest.mark.parametrize("at", range(len(CASES)))
def test_strata_is_kept_current_as_recorded(
    at: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    case = CASES[at]
    found = strata_update_cases.answer(tmp_path, monkeypatch, capsys, case)
    assert found == case["gives"], case["about"]
