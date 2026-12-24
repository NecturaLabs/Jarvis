"""The lists of tests where Rust is meant to do something else than the Python agent."""

import json
import re
from pathlib import Path

import engine_tests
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


def test_every_file_that_makes_an_agent_runs_on_the_engine() -> None:
    chosen = engine_tests.files()

    assert {"tests/test_agent.py", "tests/test_agent_long_runs.py", "tests/test_app.py"} <= {
        *chosen
    }
    assert not [name for name in chosen if "webchat" in name or "engineagent" in name]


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
        assert f"tests/{place}" in engine_tests.files(), test


def test_a_test_is_named_once() -> None:
    named = [test for group in GROUPS for test in group["tests"]]

    assert len(named) == len(set(named))
