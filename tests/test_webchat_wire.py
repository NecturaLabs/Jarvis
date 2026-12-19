"""What a worker may report of a long run, checked on the server's side."""

import json

import pytest

from jarvis_host.webchat.sandbox import clean_stats
from jarvis_host.webchat.wire import (
    MAX_TODOS,
    clean_checkpoint,
    clean_compacted,
    clean_context,
    clean_todos,
    read_todos,
)


def _checkpoint(**changes: object) -> dict[str, object]:
    base: dict[str, object] = {
        "version": 1,
        "words": "Build it.",
        "steers": ["Keep it short."],
        "summary": "Done so far: the plan.",
        "todos": [{"content": "Plan", "status": "completed"}],
        "mode": "coding",
        "provenance": {"outside": True, "origins": ["web"]},
        "elapsed_s": 3600,
    }
    return base | changes


def test_a_context_reading_keeps_only_whole_counts_and_a_flag() -> None:
    assert clean_context({"used": 10, "window": 100, "estimated": True}) == {
        "used": 10,
        "window": 100,
        "estimated": True,
    }
    assert clean_context({"used": 10, "window": 100, "extra": "x"}) == {
        "used": 10,
        "window": 100,
        "estimated": False,
    }
    for bad in (
        None,
        [],
        {"used": -1, "window": 100},
        {"used": 1.5, "window": 100},
        {"used": True, "window": 100},
        {"used": 1, "window": 0},
        {"used": 1, "window": 100, "estimated": "yes"},
        {"used": 10**12, "window": 100},
    ):
        assert clean_context(bad) is None


def test_a_compaction_keeps_before_and_after() -> None:
    assert clean_compacted({"before": 9000, "after": 2000, "x": 1}) == {
        "before": 9000,
        "after": 2000,
    }
    assert clean_compacted({"before": 9000}) is None
    assert clean_compacted({"before": "9", "after": 1}) is None


def test_a_todo_list_keeps_known_keys_and_trims_the_words() -> None:
    rows = clean_todos(
        [
            {"content": " Plan ", "status": "pending", "activeForm": "Planning", "x": 1},
            {"content": "Run it", "status": "in_progress"},
        ]
    )
    assert rows == [
        {"content": "Plan", "status": "pending", "activeForm": "Planning"},
        {"content": "Run it", "status": "in_progress"},
    ]


@pytest.mark.parametrize(
    "bad",
    [
        "x",
        {"content": "a", "status": "pending"},
        [{"content": "", "status": "pending"}],
        [{"content": "a", "status": "unknown"}],
        [{"content": 1, "status": "pending"}],
        ["not a row"],
        [{"content": "a", "status": "pending"}] * (MAX_TODOS + 1),
    ],
)
def test_a_todo_list_that_is_not_well_formed_is_dropped(bad: object) -> None:
    assert clean_todos(bad) is None


def test_a_long_todo_is_cut() -> None:
    rows = clean_todos([{"content": "x" * 5000, "status": "pending"}])
    assert rows is not None
    assert len(rows[0]["content"]) < 1000


def test_a_checkpoint_keeps_the_agents_keys_only() -> None:
    raw = _checkpoint(extra="dropped", ledger=["read_file a.py"], thorough=True)
    clean = clean_checkpoint(raw)
    assert clean is not None
    assert "extra" not in clean
    assert clean["words"] == "Build it."
    assert clean["mode"] == "coding"
    assert clean["ledger"] == ["read_file a.py"]
    assert clean["thorough"] is True
    assert clean["elapsed_s"] == pytest.approx(3600.0)
    assert clean["provenance"] == {"outside": True, "origins": ["web"]}


@pytest.mark.parametrize(
    "changes",
    [
        {"version": 2},
        {"words": 5},
        {"words": "x" * 40_001},
        {"summary": "x" * 400_001},
        {"mode": "root"},
        {"steers": "a"},
        {"steers": [1]},
        {"steers": ["a"] * 17},
        {"todos": "x"},
        {"todos": [{"content": "a", "status": "nope"}]},
        {"provenance": []},
        {"provenance": {"a": object()}},
        {"provenance": {"a": float("inf")}},
        {"elapsed_s": -1},
        {"elapsed_s": True},
        {"elapsed_s": "10"},
        {"ledger": "not a list"},
        {"ledger": [1]},
        {"ledger": ["x"] * 121},
        {"ledger": ["x" * 241]},
        {"thorough": "yes"},
    ],
)
def test_a_checkpoint_that_is_not_well_formed_is_dropped(changes: dict[str, object]) -> None:
    assert clean_checkpoint(_checkpoint(**changes)) is None


def test_a_checkpoint_with_deep_provenance_is_dropped() -> None:
    deep: object = "x"
    for _ in range(40):
        deep = {"a": deep}
    assert clean_checkpoint(_checkpoint(provenance={"deep": deep})) is None


def test_a_checkpoint_over_its_size_is_dropped() -> None:
    big = {f"k{n}": "x" * 1000 for n in range(1200)}
    assert clean_checkpoint(_checkpoint(provenance=big)) is None


def test_a_saved_todo_list_that_is_damaged_reads_as_none() -> None:
    assert read_todos("not json") == []
    assert read_todos("{}") == []
    assert read_todos("[" * 100_000) == []
    saved = json.dumps([{"content": "Plan", "status": "completed"}])
    assert read_todos(saved) == [{"content": "Plan", "status": "completed"}]


def test_receipt_checkpoint_requires_a_complete_binding() -> None:
    proof = {"run": "a" * 32, "digest": "b" * 64, "step": 23, "effects": 2}
    quota = {"calls": 3, "model_calls": 7, "lookups": 1, "steps": 4}
    snapshot = _checkpoint(version=2, proof=proof, budget=quota)
    clean = clean_checkpoint(snapshot)
    assert clean is not None
    assert clean["proof"] == proof
    assert clean["budget"] == quota
    for bad in (
        {"run": "../mine"},
        {"digest": ""},
        {"effects": -1},
        {"step": True},
        {"page": "localhost"},
    ):
        assert clean_checkpoint({**snapshot, "proof": {**proof, **bad}}) is None


def test_intent_and_terminal_stats_only_carry_bounded_labels_and_counts() -> None:
    intent = {
        "status": "cutoff",
        "finish": "length",
        "calls": 1,
        "elapsed_ms": 20,
        "completion_tokens": 12,
    }
    stats = clean_stats(
        {"intent": {**intent, "words": "private"}, "outcomes": {"stale": 1, "ok": True, "raw": 7}}
    )
    assert stats == {"intent": intent, "outcomes": {"stale": 1}}
    assert (
        clean_stats({"intent": {"status": "private", "calls": -1}, "outcomes": {"ok": 10**40}})
        == {}
    )
