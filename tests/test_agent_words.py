"""The sentences `tools/agent_words.py` spells out are the ones Rust says.

A check that something is not said passes for ever once nobody says the sentence.
"""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORDS = ROOT / "tools" / "agent_words.py"
SOURCES = ("cli-rs/engine/src", "host-rs/agent/src")


def _spelled_out() -> dict[str, str]:
    """Return the words the module holds itself, by name; the others it reads from a contract."""
    return {
        node.targets[0].id: node.value.value
        for node in ast.parse(WORDS.read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }


@pytest.mark.parametrize(("name", "words"), _spelled_out().items(), ids=_spelled_out())
def test_words_spelled_out_for_the_tests_stand_in_rust(name: str, words: str) -> None:
    said = [
        path
        for source in SOURCES
        for path in sorted((ROOT / source).rglob("*.rs"))
        if not path.stem.endswith("tests") and words in path.read_text(encoding="utf-8")
    ]
    assert said, f"no Rust source says {name}"
