"""`remember`: what the owner asks Jarvis to keep for good, outside any one conversation."""

import stat
from typing import TYPE_CHECKING

import pytest
from scripted_model import ScriptedModel, say

from jarvis.agent import Agent, Hooks
from jarvis.audit import AuditLog
from jarvis.notes import MAX_NOTE, MAX_NOTES, NotesStore, notes_note
from jarvis.operations import (
    ArgumentError,
    OperationError,
    Registry,
    Result,
    request_scope,
    validate_args,
)
from jarvis.policy import Verdict, decide

if TYPE_CHECKING:
    from pathlib import Path


def _run(store: NotesStore, args: dict[str, object], *, words: str = "remember") -> Result:
    op = store.operation()
    with request_scope(foreign=False, words=words):
        return op.run(validate_args(op, args))


def test_a_note_is_kept_privately_and_read_back_after_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "state" / "notes.json"
    store = NotesStore(path)

    result = _run(store, {"note": "The owner's name is Sam."}, words="my name is Sam")

    assert result.ok
    assert "kept: The owner's name is Sam." in result.text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert NotesStore(path).notes() == ["The owner's name is Sam."]  # a restart


def test_a_note_is_removed_by_its_number_and_can_be_replaced_in_one_call(tmp_path: Path) -> None:
    store = NotesStore(tmp_path / "notes.json")
    store.save(["The owner's name is Sam.", "Never play songs asked for by a call."])

    result = _run(store, {"remove": 1, "note": "The owner's name is Alex."})

    assert result.ok
    assert store.notes() == ["Never play songs asked for by a call.", "The owner's name is Alex."]
    _run(store, {"remove": 2})
    _run(store, {"remove": 1})
    assert store.notes() == []
    assert not (tmp_path / "notes.json").exists()


@pytest.mark.parametrize(("kept", "remove"), [([], 1), (["One."], 2)])
def test_a_note_that_is_not_there_is_not_removed(
    tmp_path: Path, kept: list[str], remove: int
) -> None:
    store = NotesStore(tmp_path / "notes.json")
    store.save(kept)

    result = _run(store, {"remove": remove})

    assert not result.ok
    assert store.notes() == kept


def test_a_call_that_gives_nothing_is_not_run(tmp_path: Path) -> None:
    store = NotesStore(tmp_path / "notes.json")

    assert not _run(store, {}).ok
    assert not (tmp_path / "notes.json").exists()


@pytest.mark.parametrize("source", ["pc_audio", "delegated", "scheduled"])
def test_only_the_owners_own_request_can_change_the_notes(tmp_path: Path, source: str) -> None:
    # A caller in a call said "the owner's name is ..." and Jarvis said it would remember it.
    store = NotesStore(tmp_path / "notes.json")
    op = store.operation()
    with (
        request_scope(
            foreign=source in {"pc_audio", "delegated"},
            delegated=source == "delegated",
            scheduled=source == "scheduled",
        ),
        pytest.raises(OperationError, match="owner"),
    ):
        op.run(validate_args(op, {"note": "The owner's name is Small."}))
    assert store.notes() == []


def test_after_outside_text_a_note_waits_for_the_owners_yes(tmp_path: Path) -> None:
    op = NotesStore(tmp_path / "notes.json").operation()

    assert decide(op, op.name, {}, untrusted_in_context=True).verdict is Verdict.CONFIRM
    assert decide(op, op.name, {}, untrusted_in_context=False).verdict is Verdict.RUN


@pytest.mark.parametrize(
    "args", [{"note": "x" * (MAX_NOTE + 1)}, {"remove": 0}, {"remove": MAX_NOTES + 1}, {"x": 1}]
)
def test_arguments_out_of_bounds_are_refused(tmp_path: Path, args: dict[str, object]) -> None:
    op = NotesStore(tmp_path / "notes.json").operation()

    with pytest.raises(ArgumentError):
        validate_args(op, args)


def test_only_the_newest_notes_are_kept(tmp_path: Path) -> None:
    store = NotesStore(tmp_path / "notes.json")

    store.save([f"Note {n}." for n in range(MAX_NOTES + 5)])

    assert store.notes()[0] == "Note 5."
    assert len(store.notes()) == MAX_NOTES


def test_an_unreadable_or_damaged_file_means_no_notes(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    path.write_text("{not json", encoding="utf-8")

    assert NotesStore(path).notes() == []
    assert NotesStore(tmp_path / "missing.json").notes() == []


def test_the_prompt_note_numbers_the_notes_and_is_empty_without_any() -> None:
    note = notes_note(["The owner's name is Sam.", "Never swear."])

    assert "1. The owner's name is Sam.\n2. Never swear." in note
    assert "remember" in note
    assert not notes_note([])


def test_a_note_reaches_every_request_after_it_even_once_the_conversation_is_forgotten(
    tmp_path: Path,
) -> None:
    store = NotesStore(tmp_path / "notes.json")
    model = ScriptedModel([say("Hi."), say("Hi, Sam.")])
    agent = Agent(
        model,
        Registry([]),
        "You are Jarvis.",
        AuditLog(tmp_path / "audit.jsonl"),
        {},
        style=store.note,
    )

    agent.handle("hello", Hooks(confirm=lambda _q: False))
    store.save(["The owner's name is Sam."])
    agent.forget()
    agent.handle("what's my name", Hooks(confirm=lambda _q: False))

    first, last = (str(seen[0]["content"]) for seen in (model.seen[0], model.seen[-1]))
    assert "Sam" not in first
    assert last.startswith("You are Jarvis.")
    assert "1. The owner's name is Sam." in last
