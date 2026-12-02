"""`memory_save`, `memory_search` and `memory_forget`: the tools of long-term memory (ADR 0040)."""

from datetime import UTC
from typing import TYPE_CHECKING, Any

import pytest

from jarvis.longterm.ops import MemoryOps, Recalled
from jarvis.longterm.store import MAX_TEXT, MAX_TOPIC, MAX_TOPICS, MemoryStore
from jarvis.operations import (
    UNASKED_ARG,
    ArgumentError,
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    request_scope,
    validate_args,
)
from jarvis.policy import TRUSTED_ORIGINS, OpClass, Origin, Verdict, decide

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
        if op.unasked is not None and (why := op.unasked(cleaned)):
            cleaned = {**cleaned, UNASKED_ARG: why}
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


def test_a_new_fact_needs_no_question_but_a_correction_does(tmp_path: Path) -> None:
    ops, _store = _ops(tmp_path)
    op = _op(ops, "memory_save")
    assert op.default_class is OpClass.CONFIRM
    assert op.unasked is not None
    new = op.unasked({"text": "The owner's bike is red."})
    correction = op.unasked({"text": "The owner's bike is green.", "replaces": 1})

    assert new
    assert not correction
    assert decide(op, op.name, {}, untrusted_in_context=False, unasked=new).verdict is Verdict.RUN
    assert decide(op, op.name, {}, untrusted_in_context=False).verdict is Verdict.CONFIRM
    # Outside text in the conversation puts even a new fact behind a yes.
    assert (
        decide(op, op.name, {}, untrusted_in_context=True, unasked=new).verdict is Verdict.CONFIRM
    )


def test_a_call_let_through_as_new_cannot_replace(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's bike is red.")
    op = _op(ops, "memory_save")

    with request_scope(foreign=False), pytest.raises(OperationRefusedError):
        op.run({"text": "The owner's bike is green.", "replaces": 1, UNASKED_ARG: "a new fact"})

    kept = store.get(1)
    assert kept is not None
    assert kept.text == "The owner's bike is red."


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


def test_correcting_a_memory_that_is_not_there_fails_before_any_question(tmp_path: Path) -> None:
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
    assert decide(op, op.name, {}, untrusted_in_context=True).verdict is Verdict.RUN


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
    assert op.default_class is OpClass.CONFIRM

    with request_scope(foreign=False):
        bound = op.prepare(validate_args(op, {"id": 1}))
        question = op.spoken_summary(bound)
        result = op.run(bound)

    assert question == 'forget the memory "The owner\'s bike is red."'
    assert result.ok
    assert "[1]" in result.text
    assert store.get(1) is None
    assert store.count() == 1


def test_forgetting_a_memory_changed_since_the_question_changes_nothing(tmp_path: Path) -> None:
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


def test_forgetting_what_is_not_there_fails_before_any_question(tmp_path: Path) -> None:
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


def test_a_store_that_cannot_be_read_never_fails_a_request(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    store.save("The owner's mother's birthday is 9 August.")
    (tmp_path / "memory.sqlite").chmod(0o644)

    assert ops.recall("when is my mother's birthday") == Recalled()
    with pytest.raises(OperationError, match="memory"):
        _run(ops, "memory_search", {"query": "birthday"})
