"""What long-term memory gives back with a request, measured on an invented set (ADR 0040).

`tests/fixtures/longterm/recall.json` holds fifty memories and the requests of an ordinary day:
ones that name what a memory is about, ones that say it another way, and ones about something
else. The floors below are what `MemoryStore.recall` reached when its constants were chosen
(2026-12-02); a change that drops under one made recall worse.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from jarvis.longterm.store import RECALL_ITEMS, MemoryStore

FIXTURE = Path(__file__).parent / "fixtures" / "longterm" / "recall.json"
# The share of each kind of request answered rightly, at least: a wanted memory among those
# given back, or nothing given back for a request about something else.
FLOORS = {"worded": 0.95, "reworded": 0.75, "other": 0.85}
MOST_LINES = 1.4  # memories given back for a request, on average


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    store = MemoryStore(tmp_path_factory.mktemp("memory") / "memory.sqlite")
    for memory in data["memories"]:
        saved = store.save(memory["text"], topics=memory["topics"], separate=True)
        assert saved.status == "saved", memory["text"]
    right: dict[str, list[bool]] = {kind: [] for kind in FLOORS}
    given = 0
    for request in data["requests"]:
        found = [memory.id for memory in store.recall(request["ask"])]
        given += len(found)
        wanted = request["want"]
        right[request["kind"]].append(any(n in wanted for n in found) if wanted else not found)
    return {"right": right, "lines": given / len(data["requests"])}


@pytest.mark.parametrize("kind", sorted(FLOORS))
def test_recall_keeps_to_its_measured_share_of_each_kind(
    measured: dict[str, Any], kind: str
) -> None:
    results = measured["right"][kind]

    assert len(results) >= 12
    assert sum(results) / len(results) >= FLOORS[kind], f"{sum(results)} of {len(results)}"


def test_recall_gives_back_few_lines(measured: dict[str, Any]) -> None:
    assert measured["lines"] <= MOST_LINES
    assert measured["lines"] <= RECALL_ITEMS


def test_the_set_is_invented_and_whole() -> None:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))

    assert len(data["memories"]) == 50
    for request in data["requests"]:
        assert request["kind"] in FLOORS
        assert (request["kind"] == "other") == (not request["want"])
        assert all(1 <= n <= len(data["memories"]) for n in request["want"])
