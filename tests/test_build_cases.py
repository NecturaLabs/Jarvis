"""The builds of the Rust programs are had and used as `contracts/cases/builds.json` recorded."""

import json
from pathlib import Path
from typing import Any

import build_cases
import pytest

ROOT = Path(__file__).resolve().parent.parent
CASES: list[dict[str, Any]] = json.loads(
    (ROOT / "contracts" / "cases" / "builds.json").read_text(encoding="utf-8")
)["cases"]


@pytest.mark.usefixtures("git")
@pytest.mark.parametrize("at", range(len(CASES)))
def test_builds_are_had_as_recorded(
    at: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = CASES[at]
    assert build_cases.answer(tmp_path, monkeypatch, case) == case["gives"]
