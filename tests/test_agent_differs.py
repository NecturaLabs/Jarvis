"""The lists of tests that Rust's agent is known to fail, each with why (`tests/conftest.py`)."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GROUPS = [
    group
    for file in ("on_engine_differs.json", "on_rust_differs.json")
    for group in json.loads((ROOT / "tests" / file).read_text(encoding="utf-8"))
]


def _has(place: str, name: str) -> bool:
    text = (ROOT / place).read_text(encoding="utf-8")
    return not name or re.search(rf"\b(?:fn|def) {re.escape(name)}\(", text) is not None


@pytest.mark.parametrize("group", GROUPS, ids=lambda group: group["why"][:40])
def test_a_difference_has_a_reason_and_a_test_of_what_rust_does(
    group: dict[str, list[str]],
) -> None:
    assert group["why"]
    assert group["covered_by"]
    for covers in group["covered_by"]:
        assert _has(*covers.partition("::")[::2]), covers
    for test in group["tests"]:
        place, _, name = test.partition("::")
        assert _has(f"tests/{place}", name.partition("[")[0]), test
        assert "rust_agent" in (ROOT / "tests" / place).read_text(encoding="utf-8"), test


def test_a_test_is_named_once() -> None:
    named = [test for group in GROUPS for test in group["tests"]]

    assert len(named) == len(set(named))
