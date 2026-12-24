"""`services.py` says of a model what `contracts/cases/services.json` has, as `host-rs/services`."""

import json
from pathlib import Path
from typing import Any

import pytest
import services_cases

from jarvis import contract
from jarvis_host import ramguard

ROOT = Path(__file__).resolve().parent.parent
CASES: dict[str, Any] = json.loads(
    (ROOT / "contracts" / "cases" / "services.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", [case for case in CASES["cases"] if case["ask"] == "model"])
def test_a_case_is_answered_as_recorded(
    case: services_cases.Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = {key: value for key, value in case["gives"].items() if key != "name"}  # Rust's alone
    assert services_cases.answer(tmp_path, monkeypatch, case, CASES["runs"]) == said


def test_every_unit_and_question_has_a_case() -> None:
    asked = {case["ask"] for case in CASES["cases"] if "gives" in case}
    assert asked >= {"strata_unit", "jarvis_unit", "speech_unit", "strata_profile", "model"}
    refused = " ".join(case.get("refused", "") for case in CASES["cases"])
    assert "is not a Strata run config" in refused
    assert "names its model by a relative path" in refused


def test_the_shell_lets_through_the_exit_the_memory_check_uses() -> None:
    check = contract.SERVICES["memory_check"]
    assert check["exit"] == ramguard.EXIT_SHORT
    assert check["only_if_short"].count(str(check["exit"])) == 2
