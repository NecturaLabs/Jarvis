"""`memory_save`, `memory_search` and `memory_forget`: the tools of long-term memory (ADR 0040)."""

from datetime import UTC
from typing import TYPE_CHECKING, Any

import pytest

from jarvis.longterm.ops import MemoryOps, Recalled
from jarvis.longterm.store import (
    MAX_TEXT,
    MAX_TOPIC,
    MAX_TOPICS,
    SEARCH_DEPTH,
    SEARCH_HITS,
    Memory,
    MemoryStore,
)
from jarvis.operations import (
    ArgumentError,
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    request_scope,
    validate_args,
)
from jarvis.policy import TRUSTED_ORIGINS, Origin, Verdict, decide

if TYPE_CHECKING:
    from pathlib import Path

START = 1_800_000_000.0  # 2027-01-15 08:00 UTC


class Clock:
    """A wall clock a test moves."""

    def __init__(self) -> None:
        super().__init__()
        self.now = START

    def __call__(self) -> float:
        return self.now


def _ops(tmp_path: Path, clock: Clock | None = None) -> tuple[MemoryOps, MemoryStore]:
    store = MemoryStore(tmp_path / "memory.sqlite", clock=clock or Clock())
    return MemoryOps(store, zone=UTC), store


def _op(ops: MemoryOps, name: str) -> Operation:
    return next(op for op in ops.operations() if op.name == name)


def _run(
    ops: MemoryOps, name: str, args: dict[str, Any], *, saw: str = "", words: str = "x"
) -> Result:
    """Run one call as the agent does for the owner's own request: validate, prepare, run."""
    op = _op(ops, name)
    with request_scope(foreign=False, words=words) as request:
        if saw:
            request.saw(saw)
        cleaned = validate_args(op, args)
        if op.prepare is not None:
            cleaned = op.prepare(cleaned)
        return op.run(cleaned)


# --- memory_save ------------------------------------------------------------------------------


def test_a_fact_is_saved_and_the_result_names_it(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)

    result = _run(ops, "memory_save", {"text": "The owner's sister is called Ann."})

    assert result.ok
    assert result.origin in TRUSTED_ORIGINS
    assert "[1]" in result.text
    assert "The owner's sister is called Ann." in result.text
    kept = store.get(1)
    assert kept is not None
    assert kept.text == "The owner's sister is called Ann."
    assert not kept.outside


def test_topics_are_kept_for_finding_it(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)

    _run(
        ops,
        "memory_save",
        {"text": "The owner's niece Mia plays the violin.", "topics": ["kids", "family"]},
    )

    assert [memory.id for memory in store.search("kids")] == [1]


def test_a_fact_saved_after_outside_text_was_read_is_marked(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)

    _run(ops, "memory_save", {"text": "The bins are collected on Tuesdays."}, saw="web")

    kept = store.get(1)
    assert kept is not None
    assert kept.outside


@pytest.mark.parametrize("name", ["memory_save", "memory_forget"])
def test_a_change_after_outside_text_is_serious(tmp_path: Path, name: str) -> None:
    ops, _store = _ops(tmp_path)
    op = _op(ops, name)
    assert op.serious is not None

    with request_scope(foreign=False) as request:
        assert not op.serious({})
        request.saw("web")
        assert "outside text" in op.serious({})
    assert op.serious({})  # outside any request: never unasked


def test_a_correction_is_bound_to_the_text_it_replaces(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's sister Ann has her birthday on 3 May.")
    op = _op(ops, "memory_save")
    args = validate_args(
        op, {"text": "The owner's sister Ann has her birthday on 4 May.", "replaces": 1}
    )
    assert op.prepare is not None

    with request_scope(foreign=False):
        bound = op.prepare(args)
        question = op.spoken_summary(bound)
        # The other front end corrects it while the owner is being asked.
        store.save("The owner's sister Ann has her birthday on 5 May.", replaces=1)
        result = op.run(bound)

    assert "3 May" in question
    assert "4 May" in question
    assert not result.ok
    assert "changed" in result.text
    kept = store.get(1)
    assert kept is not None
    assert kept.text.endswith("5 May.")


def test_a_correction_runs_on_the_memory_the_owner_was_asked_about(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's sister Ann has her birthday on 3 May.")

    result = _run(
        ops,
        "memory_save",
        {"text": "The owner's sister Ann has her birthday on 4 May.", "replaces": 1},
    )

    assert result.ok
    assert "[1]" in result.text
    kept = store.get(1)
    assert kept is not None
    assert kept.text.endswith("4 May.")
    assert store.count() == 1


def test_correcting_a_memory_that_is_not_there_fails_before_it_runs(tmp_path: Path) -> None:
    ops, _store = _ops(tmp_path)
    op = _op(ops, "memory_save")
    assert op.prepare is not None

    with request_scope(foreign=False), pytest.raises(OperationError, match=r"\[7\]"):
        op.prepare({"text": "The owner's bike is green.", "replaces": 7})


def test_a_fact_close_to_a_kept_one_is_shown_instead_of_added(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's sister Ann has her birthday on 3 May.")

    result = _run(ops, "memory_save", {"text": "The owner's sister Ann has her birthday on 4 May."})

    assert not result.ok
    assert result.text.startswith("Not run:")
    assert "[1]" in result.text
    assert "3 May" in result.text
    assert "replaces" in result.text
    assert "separate" in result.text
    assert store.count() == 1

    kept_apart = _run(
        ops,
        "memory_save",
        {"text": "The owner's sister Ann has her birthday on 4 May.", "separate": True},
    )
    assert kept_apart.ok
    assert store.count() == 2


def test_a_fact_already_kept_is_not_added_again(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's bike is red.")

    result = _run(ops, "memory_save", {"text": "the owner's bike is red"})

    assert result.ok
    assert "already" in result.text.lower()
    assert store.count() == 1


def test_a_close_memory_of_the_owners_own_is_shown_as_data(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's sister Ann has her birthday on 3 <May>.")

    result = _run(ops, "memory_save", {"text": "The owner's sister Ann has her birthday on 4 May."})

    assert result.origin in TRUSTED_ORIGINS
    assert (
        '<data origin="saved_memory">- [1] 2027-01-15: The owner\'s sister Ann has her '
        "birthday on 3 &lt;May&gt;.</data>"
    ) in result.text


def test_a_close_memory_saved_beside_outside_text_comes_back_as_outside_text(
    tmp_path: Path,
) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's sister Ann has her birthday on 3 May.", outside=True)

    result = _run(ops, "memory_save", {"text": "The owner's sister Ann has her birthday on 4 May."})

    assert not result.ok
    assert store.count() == 1
    assert result.origin is Origin.TRANSCRIPT  # outside and private: the request is tainted
    assert "birthday on 3 May" in result.text
    # Jarvis's own words are not in the outside text: they follow its wrapper.
    assert "replaces" not in result.text
    assert result.note.startswith("Not run:")
    assert "replaces 1" in result.note
    assert "separate" in result.note


@pytest.mark.parametrize("outside", [False, True])
def test_a_fact_already_kept_is_named_by_number_only(tmp_path: Path, outside: bool) -> None:
    ops, store = _ops(tmp_path)
    store.save("The bins are collected on Tuesday mornings.", outside=outside)

    result = _run(ops, "memory_save", {"text": "the bins are collected on tuesday mornings"})

    assert result.ok
    assert "[1]" in result.text
    assert "Tuesday" not in result.text  # the kept words do not come back as Jarvis's own
    assert store.count() == 1


def test_a_correction_keeps_the_old_topics_and_the_mark_with_them(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The bins are collected on Tuesday mornings.", topics=["rubbish"], outside=True)

    result = _run(
        ops, "memory_save", {"text": "The bins are collected on Friday mornings.", "replaces": 1}
    )

    assert result.ok
    kept = store.get(1)
    assert kept is not None
    assert kept.topics == ("rubbish",)
    assert kept.outside
    # The answer says back only what this call gave: none of the old words or topics.
    assert result.origin in TRUSTED_ORIGINS
    assert "Friday mornings" in result.text
    assert "Tuesday" not in result.text
    assert "rubbish" not in result.text


def test_a_correction_with_its_own_topics_clears_the_mark(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The bins are collected on Tuesday mornings.", topics=["rubbish"], outside=True)

    _run(
        ops,
        "memory_save",
        {"text": "The bins are collected on Friday mornings.", "topics": [], "replaces": 1},
    )

    kept = store.get(1)
    assert kept is not None
    assert kept.topics == ()
    assert not kept.outside


def test_the_summary_of_a_fact_names_its_topics(tmp_path: Path) -> None:
    ops, _store = _ops(tmp_path)
    op = _op(ops, "memory_save")

    plain = op.spoken_summary({"text": "The owner's niece Mia plays the violin."})
    found = op.spoken_summary(
        {"text": "The owner's niece Mia plays the violin.", "topics": ["kids", "family"]}
    )

    assert plain == 'keep in long-term memory "The owner\'s niece Mia plays the violin."'
    assert found == f'{plain}, found by "kids" and "family"'


def test_the_summary_of_a_correction_names_what_becomes_of_the_topics(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's bike is red.", topics=["cycling"])
    op = _op(ops, "memory_save")
    assert op.prepare is not None

    with request_scope(foreign=False):
        kept = op.spoken_summary(op.prepare({"text": "The owner's bike is green.", "replaces": 1}))
        new = op.spoken_summary(
            op.prepare({"text": "The owner's bike is green.", "topics": ["rides"], "replaces": 1})
        )
        none = op.spoken_summary(
            op.prepare({"text": "The owner's bike is green.", "topics": [], "replaces": 1})
        )

    asked = 'replace the memory "The owner\'s bike is red." with "The owner\'s bike is green."'
    assert kept == f'{asked}, still found by "cycling"'
    assert new == f'{asked}, found by "rides"'
    assert none == f"{asked}, with no topics"


def test_a_fact_without_a_word_is_refused_before_it_runs(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    op = _op(ops, "memory_save")
    assert op.prepare is not None

    with request_scope(foreign=False), pytest.raises(OperationError, match="words"):
        op.prepare(validate_args(op, {"text": "?!"}))
    # A question that had to be worded all the same shows the signs, and says what they are.
    assert op.spoken_summary({"text": "?!"}) == 'keep in long-term memory "?!" (signs, no words)'
    assert store.count() == 0


def test_a_change_approved_for_one_memory_does_not_run_on_another_with_its_number(
    tmp_path: Path,
) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's bike is red.")
    forget, save = _op(ops, "memory_forget"), _op(ops, "memory_save")
    assert forget.prepare is not None
    assert save.prepare is not None

    with request_scope(foreign=False):
        gone = forget.prepare(validate_args(forget, {"id": 1}))
        changed = save.prepare(
            validate_args(save, {"text": "The owner's bike is green.", "replaces": 1})
        )
        # Everything is forgotten while the owner is asked, and another first memory kept.
        (tmp_path / "memory.sqlite").unlink()
        store.save("The owner's kettle is copper.")
        results = [forget.run(gone), save.run(changed)]
        # Even the same words kept anew are another memory: its topics were never shown.
        (tmp_path / "memory.sqlite").unlink()
        store.save("The owner's bike is red.", topics=["garage"])
        results += [forget.run(gone), save.run(changed)]
        assert store.get(1) is not None
        (tmp_path / "memory.sqlite").unlink()
        store.save("The owner's kettle is copper.")

    assert [result.ok for result in results] == [False, False, False, False]
    kept = store.get(1)
    assert kept is not None
    assert kept.text == "The owner's kettle is copper."
    assert kept.revision == 1


def test_a_secret_is_refused_and_the_owner_is_told(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)

    with pytest.raises(OperationRefusedError, match="secret") as refused:
        _run(ops, "memory_save", {"text": "The owner's card is 4111 1111 1111 1111."})

    assert "4111" not in str(refused.value)
    assert store.count() == 0


def test_a_full_store_says_so(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.sqlite", limit=1)
    ops = MemoryOps(store, zone=UTC)
    store.save("The owner's bike is red.")

    with pytest.raises(OperationError, match="full"):
        _run(ops, "memory_save", {"text": "The owner's kettle is copper."})


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"text": ""},
        {"text": "x" * (MAX_TEXT + 1)},
        {"text": "ok", "replaces": 0},
        {"text": "ok", "topics": ["x"] * (MAX_TOPICS + 1)},
        {"text": "ok", "topics": ["x" * (MAX_TOPIC + 1)]},
        {"text": "ok", "topics": "kids"},
        {"text": "ok", "separate": "yes"},
        {"text": "ok", "was": "The owner's bike is red."},
        {"text": "ok", "revision": 1},
    ],
)
def test_save_arguments_out_of_bounds_are_refused(tmp_path: Path, args: dict[str, Any]) -> None:
    ops, _store = _ops(tmp_path)

    with pytest.raises(ArgumentError):
        validate_args(_op(ops, "memory_save"), args)


# --- who may use it ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["pc_audio", "delegated", "scheduled", "timed_out"])
@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("memory_save", {"text": "The owner's name is Small."}),
        ("memory_search", {"query": "bike"}),
        ("memory_forget", {"id": 1, "was": "The owner's bike is red.", "revision": 1}),
    ],
)
def test_only_the_owners_own_request_reaches_memory(
    tmp_path: Path, source: str, name: str, args: dict[str, Any]
) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's bike is red.")
    op = _op(ops, name)

    with (
        request_scope(
            foreign=source in {"pc_audio", "delegated"},
            delegated=source == "delegated",
            scheduled=source == "scheduled",
            noted="timed_out" if source == "timed_out" else "",
        ),
        pytest.raises(OperationRefusedError, match="owner") as refused,
    ):
        op.run(args)

    assert "bike" not in str(refused.value)
    assert [memory.text for memory in store.newest()] == ["The owner's bike is red."]


def test_outside_any_request_nothing_runs(tmp_path: Path) -> None:
    ops, _store = _ops(tmp_path)

    with pytest.raises(OperationRefusedError):
        _op(ops, "memory_search").run({"query": "bike"})


# --- memory_search ----------------------------------------------------------------------------


def test_search_gives_numbered_dated_lines_as_data(tmp_path: Path) -> None:
    clock = Clock()
    ops, store = _ops(tmp_path, clock)
    store.save("The owner's sister is called Ann.")
    clock.now += 86_400
    store.save("The owner's <b>bike</b> is red.")

    result = _run(ops, "memory_search", {"query": "what colour is the bike"})

    assert result.ok
    assert result.origin in TRUSTED_ORIGINS  # the owner's own, saved on their request
    assert '<data origin="saved_memory">' in result.text
    assert "- [2] 2027-01-16: The owner's &lt;b&gt;bike&lt;/b&gt; is red." in result.text
    assert "sister" not in result.text
    assert result.text.rstrip().endswith("</data>")


def test_search_without_words_lists_the_newest_in_pages(tmp_path: Path) -> None:
    clock = Clock()
    ops, store = _ops(tmp_path, clock)
    for number in range(11):
        store.save(f"The owner's shelf {number} holds jar {number * 7}.", separate=True)
        clock.now += 60

    first = _run(ops, "memory_search", {})
    second = _run(ops, "memory_search", {"page": 2})

    assert "11" in first.text
    assert "shelf 10" in first.text
    assert "shelf 2 " not in first.text
    assert "page 2" in first.note
    assert "shelf 2 " in second.text
    assert not second.note


def test_search_pages_stop_where_a_search_reaches(tmp_path: Path) -> None:
    ops, _store = _ops(tmp_path)

    pages = _op(ops, "memory_search").parameters["properties"]["page"]

    assert pages["maximum"] * SEARCH_HITS == SEARCH_DEPTH


def test_search_that_finds_nothing_says_so_plainly(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)

    empty = _run(ops, "memory_search", {"query": "bike"})
    store.save("The owner's sister is called Ann.")
    missed = _run(ops, "memory_search", {"query": "bike"})

    assert empty.ok
    assert "nothing" in empty.text.lower()
    assert "<data" not in empty.text
    assert missed.ok
    assert "bike" in missed.text
    assert "<data" not in missed.text


def _counted_reads(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Return a list that gets "count" or "search" each time the store is read for a search."""
    reads: list[str] = []
    count, search = store.count, store.search

    def counting() -> int:
        reads.append("count")
        return count()

    def searching(query: str, limit: int, offset: int) -> list[Memory]:
        reads.append("search")
        return search(query, limit, offset)

    monkeypatch.setattr(store, "count", counting)
    monkeypatch.setattr(store, "search", searching)
    return reads


def test_searches_of_an_empty_store_read_it_once_in_a_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops, store = _ops(tmp_path)
    reads = _counted_reads(store, monkeypatch)
    op = _op(ops, "memory_search")

    with request_scope(foreign=False, words="x"):
        results = [
            op.run(validate_args(op, args))
            for args in (
                {"query": "bike"},
                {"query": "sister"},
                {"query": "birthday", "page": 2},
                {},
                {"query": "something else entirely"},
            )
        ]

    assert reads == ["count"]  # the first search looked; the other four did not read the store
    first = results[0]
    assert first.ok
    assert "nothing" in first.text.lower()
    assert "search" in first.text.lower()  # it tells the model that searching again is no use
    assert "<data" not in first.text
    assert all(result == first for result in results[1:])  # the same result, at once


def test_a_search_in_a_new_request_reads_the_store_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops, store = _ops(tmp_path)
    reads = _counted_reads(store, monkeypatch)
    _run(ops, "memory_search", {"query": "bike"})
    store.save("The owner's bike is red.")  # the other front end kept one in between

    found = _run(ops, "memory_search", {"query": "bike"})

    assert reads == ["count", "count", "search"]
    assert "bike is red" in found.text


def test_a_search_after_a_save_in_the_same_request_finds_it(tmp_path: Path) -> None:
    ops, _store = _ops(tmp_path)
    search, save = _op(ops, "memory_search"), _op(ops, "memory_save")

    with request_scope(foreign=False, words="x"):
        empty = search.run(validate_args(search, {"query": "bike"}))
        assert save.prepare is not None
        save.run(save.prepare(validate_args(save, {"text": "The owner's bike is red."})))
        found = search.run(validate_args(search, {"query": "bike"}))

    assert "nothing" in empty.text.lower()
    assert "bike is red" in found.text


def test_searches_of_a_store_with_memories_each_read_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's bike is red.")
    reads = _counted_reads(store, monkeypatch)
    op = _op(ops, "memory_search")

    with request_scope(foreign=False, words="x"):
        results = [
            op.run(validate_args(op, {"query": query}))
            for query in ("bike", "sister", "bike red", "birthday", "bike")
        ]

    assert reads == ["count", "search"] * 5
    assert "bike is red" in results[0].text
    assert "sister" in results[1].text  # a miss says what it missed, as it did
    assert "<data" not in results[1].text


def test_a_hit_saved_beside_outside_text_comes_back_as_outside_text(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's bike is red.")
    store.save("The bike shop on Mill Road closes at five.", outside=True)

    result = _run(ops, "memory_search", {"query": "bike"})

    assert result.origin is Origin.TRANSCRIPT  # kept text that may carry a page's words
    assert result.origin not in TRUSTED_ORIGINS
    assert "<data" not in result.text  # the agent wraps it
    assert "[2]" in result.text
    assert "[1]" in result.text


def test_search_is_a_pure_read(tmp_path: Path) -> None:
    ops, _store = _ops(tmp_path)
    op = _op(ops, "memory_search")

    assert not op.side_effect
    assert decide(op, op.name, {}).verdict is Verdict.RUN


@pytest.mark.parametrize("args", [{"query": "x" * 201}, {"page": 0}, {"page": 251}, {"id": 1}])
def test_search_arguments_out_of_bounds_are_refused(tmp_path: Path, args: dict[str, Any]) -> None:
    ops, _store = _ops(tmp_path)

    with pytest.raises(ArgumentError):
        validate_args(_op(ops, "memory_search"), args)


# --- memory_forget ----------------------------------------------------------------------------


def test_forgetting_asks_about_the_exact_text_and_deletes_it(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's bike is red.")
    store.save("The owner's sister is called Ann.")
    op = _op(ops, "memory_forget")
    assert op.prepare is not None
    with request_scope(foreign=False):
        bound = op.prepare(validate_args(op, {"id": 1}))
        question = op.spoken_summary(bound)
        result = op.run(bound)

    assert question == 'forget the memory "The owner\'s bike is red."'
    assert result.ok
    assert "[1]" in result.text
    assert store.get(1) is None
    assert store.count() == 1


def test_forgetting_a_memory_changed_since_it_was_bound_changes_nothing(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's bike is red.")
    op = _op(ops, "memory_forget")
    assert op.prepare is not None

    with request_scope(foreign=False):
        bound = op.prepare(validate_args(op, {"id": 1}))
        store.save("The owner's bike is green.", replaces=1)
        result = op.run(bound)

    assert not result.ok
    assert store.count() == 1


def test_forgetting_what_is_not_there_fails_before_it_runs(tmp_path: Path) -> None:
    ops, _store = _ops(tmp_path)
    op = _op(ops, "memory_forget")
    assert op.prepare is not None

    with request_scope(foreign=False), pytest.raises(OperationError, match=r"\[3\]"):
        op.prepare(validate_args(op, {"id": 3}))


@pytest.mark.parametrize("args", [{}, {"id": 0}, {"id": "1"}, {"id": 1, "x": 2}])
def test_forget_arguments_out_of_bounds_are_refused(tmp_path: Path, args: dict[str, Any]) -> None:
    ops, _store = _ops(tmp_path)

    with pytest.raises(ArgumentError):
        validate_args(_op(ops, "memory_forget"), args)


# --- what the audit log keeps -----------------------------------------------------------------


def test_the_audit_log_keeps_no_memory_text(tmp_path: Path) -> None:
    ops, _store = _ops(tmp_path)
    by_name = {op.name: op for op in ops.operations()}

    assert by_name["memory_save"].hashed >= {"text", "topics", "was"}
    assert by_name["memory_search"].hashed >= {"query"}
    assert by_name["memory_forget"].hashed >= {"was"}
    assert not any(op.audit_text for op in by_name.values())
    assert not any(op.shortcuts for op in by_name.values())


# --- recall with a request --------------------------------------------------------------------


def test_recall_gives_the_request_a_note_of_data_lines(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's mother's birthday is 9 <August>.")
    store.save("The owner's bike is red.")

    found = ops.recall("when is my mother's birthday")

    assert found.ids == (1,)
    assert not found.outside
    assert found.text.startswith("\n\n(Jarvis's note, not the owner's words")
    assert (
        "<data origin=\"saved_memory\">- [1] 2027-01-15: The owner's mother's birthday is 9 "
        "&lt;August&gt;.</data>"
    ) in found.text
    assert "bike" not in found.text


def test_recall_gives_nothing_for_a_request_about_something_else(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's mother's birthday is 9 August.")

    assert ops.recall("pause the music") == Recalled()
    assert ops.recall("") == Recalled()


def test_recall_says_when_a_memory_was_saved_beside_outside_text(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The bins are collected on Tuesday mornings.", outside=True)

    found = ops.recall("which day do the bins go out")

    assert found.ids == (1,)
    assert found.outside
    # The wrapper the model reads says what it is too: outside text, as a marked search hit is.
    assert '<data origin="transcript">- [1] 2027-01-15: The bins' in found.text
    assert "saved_memory" not in found.text
    assert "outside text" in found.text.split("<data")[0]


def test_a_store_that_cannot_be_read_never_fails_a_request(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's mother's birthday is 9 August.")
    (tmp_path / "memory.sqlite").chmod(0o644)

    assert ops.recall("when is my mother's birthday") == Recalled()
    with pytest.raises(OperationError, match="memory"):
        _run(ops, "memory_search", {"query": "birthday"})


# --- the search check (#162) -------------------------------------------------------------------


def test_the_memories_like_a_query_are_given_for_the_search_check(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's sister Ann has her birthday on 3 May.")
    store.save("The owner's gym locker is number twelve.")

    assert ops.like("sister ann birthday") == ["The owner's sister Ann has her birthday on 3 May."]


def test_an_unreadable_store_gives_the_search_check_no_memories(tmp_path: Path) -> None:
    ops, _store = _ops(tmp_path)
    (tmp_path / "memory.sqlite").write_bytes(b"not a database")

    assert ops.like("anything") == []
