"""What long-term memory keeps, refuses, finds and gives: the same from Python as from Rust.

`contracts/cases/memory.json` holds the cases. The Rust test of the same file is in
`cli-rs/memory/src/tests.rs`.
"""

import contextlib
import json
import operator
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from jarvis.longterm.store import MemoryStore, looks_secret

CASES = json.loads(Path("contracts/cases/memory.json").read_text(encoding="utf-8"))
COLUMNS = ("id", "text", "topics", "saved", "changed", "outside", "recalled", "revision")


def _store(folder: Path) -> MemoryStore:
    return MemoryStore(folder / "state" / "memory.sqlite", clock=lambda: 1_800_000_000.0)


@pytest.mark.parametrize("case", CASES["lines"], ids=lambda case: ascii(case["text"]))
def test_a_memory_is_one_line_as_the_shared_cases_say(tmp_path: Path, case: dict[str, Any]) -> None:
    store = _store(tmp_path)
    if "refused" in case:
        with pytest.raises(ValueError, match=case["refused"]):
            store.save(case["text"])
        return
    saved = store.save(case["text"]).memory
    assert saved is not None
    assert saved.text == case["kept"]


@pytest.mark.parametrize("case", CASES["long_lines"], ids=operator.itemgetter("count"))
def test_a_memory_is_as_long_as_the_shared_cases_say(tmp_path: Path, case: dict[str, Any]) -> None:
    store, text = _store(tmp_path), case["character"] * case["count"]
    if case["kept"]:
        assert store.save(text).status == "saved"
    else:
        with pytest.raises(ValueError, match="at most 300 characters"):
            store.save(text)


@pytest.mark.parametrize("case", CASES["topics"], ids=lambda case: ascii(case["given"][0]))
def test_topics_are_kept_as_the_shared_cases_say(tmp_path: Path, case: dict[str, Any]) -> None:
    store = _store(tmp_path)
    if "refused" in case:
        with pytest.raises(ValueError, match=case["refused"]):
            store.save("The bike.", topics=case["given"])
        return
    saved = store.save("The bike.", topics=case["given"]).memory
    assert saved is not None
    assert list(saved.topics) == case["kept"]


@pytest.mark.parametrize("case", CASES["same"], ids=lambda case: ascii(case["text"]))
def test_the_form_two_equal_memories_share_is_the_shared_one(
    tmp_path: Path, case: dict[str, Any]
) -> None:
    _store(tmp_path).save(case["text"])

    with contextlib.closing(sqlite3.connect(tmp_path / "state" / "memory.sqlite")) as db:
        assert db.execute("SELECT same FROM memories").fetchall() == [(case["form"],)]


@pytest.mark.parametrize("case", CASES["secrets"], ids=lambda case: ascii(case["text"]))
def test_a_secret_is_refused_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    assert looks_secret(case["text"]) == case["why"]


@pytest.fixture(scope="module")
def searched(tmp_path_factory: pytest.TempPathFactory) -> MemoryStore:
    store = _store(tmp_path_factory.mktemp("memory"))
    for memory in CASES["store"]:
        store.save(memory["text"], topics=memory.get("topics"), separate=True)
    return store


@pytest.mark.parametrize("case", CASES["searches"], ids=operator.itemgetter("query"))
def test_a_search_finds_what_the_shared_cases_say(
    searched: MemoryStore, case: dict[str, Any]
) -> None:
    assert [memory.id for memory in searched.search(case["query"])] == case["found"]


@pytest.mark.parametrize("case", CASES["entries"], ids=lambda case: case["row"]["id"])
def test_programs_read_a_memory_as_the_shared_cases_say(
    tmp_path: Path, case: dict[str, Any]
) -> None:
    store = _store(tmp_path)
    store.save("Any words.")
    with contextlib.closing(sqlite3.connect(tmp_path / "state" / "memory.sqlite")) as db, db:
        db.execute(
            f"UPDATE memories SET {', '.join(f'{name} = :{name}' for name in COLUMNS)}",  # ruff: ignore[suspicious-sql-string-construction] - fixed names
            case["row"],
        )
    found = store.get(case["row"]["id"])
    assert found is not None
    assert found.entry() == case["entry"]
    assert found.stamp == case["stamp"]
