"""Long-term memory with the Rust program at work: what Python makes of each of its answers.

A stand-in takes the program's place here. `tests/test_memory_program.py` asks the real one, where
it is built.
"""

import contextlib
import json
import logging
import sqlite3
from typing import TYPE_CHECKING, Any, cast, override

import pytest

from jarvis import contract, logfiles
from jarvis.config import ToolsConfig
from jarvis.longterm.store import (
    ChangedError,
    FullError,
    Memory,
    MemoryStore,
    SecretError,
    StoreError,
    UnknownError,
)
from jarvis_host import memoryprogram, toolprogram
from jarvis_host.memoryprogram import ProgramStore
from jarvis_host.webchat import memories
from jarvis_host.webchat.profilefiles import LinkError
from jarvis_host.webchat.runs import state_folder

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.toolprogram import ToolProgram

ROW = [7, "The bike is red.", ["cycling"], 5.0, 6.0, False, ["2026-01-02"], 2]


class Program:
    """Answers each call as a test says, and keeps what it was asked."""

    def __init__(self, answer: Callable[[], dict[str, Any] | None]) -> None:
        super().__init__()
        self.answer = answer
        self.asked: list[dict[str, Any]] = []
        self.requests: list[object] = []

    def call(
        self,
        name: str,
        args: dict[str, Any],
        *,
        session: str,
        within: float,
    ) -> dict[str, Any] | None:
        assert name == session == "memory"
        assert within > 1  # one that hangs is ended, and with it every download it has
        self.asked.append(args)
        self.requests.append(logfiles.current().get("request"))
        return self.answer()


def _store(path: Path, answer: Callable[[], dict[str, Any] | None]) -> tuple[ProgramStore, Program]:
    program = Program(answer)
    store = ProgramStore(path / "state" / "memory.sqlite", cast("ToolProgram", program))
    return store, program


def _hangs() -> dict[str, Any] | None:
    raise TimeoutError


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("secret", SecretError),
        ("text", ValueError),
        ("full", FullError),
        ("missing", LookupError),
        ("changed", ChangedError),
        ("file", StoreError),
    ],
)
def test_what_cannot_be_done_is_told_as_the_store_tells_it(
    tmp_path: Path, kind: str, error: type[Exception]
) -> None:
    store, _program = _store(tmp_path, lambda: {"error": kind, "says": "because"})
    with pytest.raises(error) as caught:
        store.forget(1)
    assert type(caught.value) is error


def test_what_the_page_asks_is_answered(tmp_path: Path) -> None:
    store, program = _store(tmp_path, lambda: {"memories": [ROW, ROW], "count": 3})
    path = {"path": str(tmp_path / "state" / "memory.sqlite"), "language": ""}

    assert [memory.id for memory in store.search("bike", 5, 10)] == [7, 7]
    assert [memory.topics for memory in store.newest()] == [("cycling",)] * 2
    assert store.count() == 3
    program.answer = lambda: {"memory": ROW}
    assert store.forget(7, stamp="s").text == "The bike is red."
    assert program.asked == [
        {"do": "search", "words": "bike", "limit": 5, "offset": 10, **path},
        {"do": "newest", "limit": 8, "offset": 0, **path},
        {"do": "count", **path},
        {"do": "forget", "id": 7, "revision": None, "stamp": "s", **path},
    ]


def test_nothing_is_done_when_the_program_does_not_take_a_call(tmp_path: Path) -> None:
    store, _program = _store(tmp_path, lambda: None)
    for do in (store.count, store.newest, lambda: store.forget(1)):
        with pytest.raises(StoreError) as caught:
            do()
        assert type(caught.value) is StoreError  # it is known that nothing was changed


@pytest.mark.parametrize("answer", [dict, _hangs, lambda: {"count": "x"}], ids=str)
def test_what_became_of_a_change_without_an_answer_is_not_known(
    tmp_path: Path, answer: Callable[[], dict[str, Any]]
) -> None:
    store, program = _store(tmp_path, answer)
    with pytest.raises(UnknownError):
        store.forget(1)
    assert len(program.asked) == 1  # it is not sent again
    with pytest.raises(StoreError) as caught:
        store.count()
    assert not isinstance(caught.value, UnknownError)  # nothing was to be changed


def test_an_answer_that_cannot_be_read_says_no_word_of_a_memory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store, _program = _store(tmp_path, lambda: {"memories": [["The bike is red."]]})
    with caplog.at_level(logging.DEBUG), pytest.raises(StoreError) as caught:
        store.newest()
    assert "cannot be read" in caplog.text
    assert "bike" not in caplog.text + str(caught.value)


def test_a_recall_is_given_at_most_a_quarter_of_a_second() -> None:
    assert pytest.approx(250) == memoryprogram.RECALL_S * 1000
    assert contract.MEMORY_TOOLS["recall_s"] == memoryprogram.RECALL_S  # the program's own limit


def _copy_beside(path: Path, *, marked: bool = True) -> Path:
    """Copy the memory file as the program does before its first change, or as a person would."""
    copy = path.with_name("memory.sqlite.jarvis-before-first-change")
    copy.write_bytes(path.read_bytes())
    if marked:
        with contextlib.closing(sqlite3.connect(copy)) as db:
            db.execute(f"PRAGMA application_id = {contract.MEMORY['backup_mark']}")
    return copy


def _file(folder: Path) -> Path:
    return folder / "state" / "memory.sqlite"


def _two_bikes(folder: Path) -> MemoryStore:
    store = MemoryStore(_file(folder))
    for number in (1, 2):
        store.save(f"The bike number {number} is red.", separate=True)
    return store


def _forget(store: MemoryStore, root: Path, items: list[memories.Held]) -> dict[str, object]:
    """Forget them as the page does, with the store in Python in the program's place."""
    return memories.forget(cast("ProgramStore", store), root, items)


class Ends(MemoryStore):
    """The program ends after a change is there for good and before the copy is gone."""

    @override
    def forget(
        self, number: int, *, revision: int | None = None, stamp: str | None = None
    ) -> Memory:
        kept = self._path.with_name("memory.sqlite.jarvis-before-first-change")
        before = kept.read_bytes()
        super().forget(number, revision=revision, stamp=stamp)
        kept.write_bytes(before)
        raise UnknownError


@pytest.mark.parametrize("kind", ["ours", "foreign"])
def test_the_page_is_told_when_a_forget_without_an_answer_left_a_copy(
    tmp_path: Path, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    kept = _two_bikes(tmp_path).get(1)
    assert kept is not None
    items = [memories.Held(kept.id, kept.stamp)]
    root = tmp_path / "root"
    copy = _copy_beside(_file(tmp_path), marked=kind == "ours")
    with pytest.raises(UnknownError):
        _forget(Ends(_file(tmp_path)), root, items)
    assert copy.exists() == (kind == "foreign")
    assert ("is not a copy that Jarvis made" in caplog.text) == (kind == "foreign")

    _copy_beside(_file(tmp_path), marked=kind == "ours")
    store = MemoryStore(_file(tmp_path))
    if kind == "foreign":
        with pytest.raises(StoreError, match="is not a copy that Jarvis made"):
            _forget(store, root, items)
    else:
        assert _forget(store, root, items)["forgotten"] == []
        assert not copy.exists()


@pytest.mark.parametrize("linked", ["state", "state/jarvis"])
def test_no_link_in_a_web_profile_leads_to_the_memories_of_another(
    tmp_path: Path, linked: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's own folders may be reached by a link; those of an account may not (ADR 0084)."""
    mine, other = tmp_path / "mine", tmp_path / "other"
    theirs = MemoryStore(state_folder(other) / "memory.sqlite")
    theirs.save("The bike of Ann is red.")
    link = mine / linked
    link.parent.mkdir(parents=True)
    link.symlink_to(other / linked)
    program = Program(lambda: {"memories": [ROW]})
    monkeypatch.setattr("jarvis_host.toolprogram.shared", lambda _chosen: program)
    with pytest.raises(LinkError):
        memories.memory_store(mine, ToolsConfig())
    with pytest.raises(LinkError):
        memories.recalled(mine, "What colour is the bike of Ann?", ToolsConfig())
    assert not program.asked
    assert theirs.count() == 1


def test_the_memories_page_asks_the_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = MemoryStore(state_folder(tmp_path) / "memory.sqlite")
    memory = kept.save("The bike is red.").memory
    assert memory is not None
    program = Program(lambda: {"memories": [ROW], "count": 1})
    monkeypatch.setattr(toolprogram, "shared", lambda _path: program)
    tools = ToolsConfig()

    assert memories.list_reply(tmp_path, "", tools).data["count"] == 1
    assert [asked["do"] for asked in program.asked] == ["newest", "count"]
    assert program.asked[0]["path"] == str(state_folder(tmp_path) / "memory.sqlite")

    program.answer = _hangs
    item = {"id": memory.id, "stamp": memory.stamp}
    said = memories.forget_reply(tmp_path, {"memories": [item]}, tools)
    assert (said.status, said.error) == (
        500,
        "Jarvis doesn't know if those memories are forgotten. Open the list again.",
    )
    assert kept.count() == 1


@pytest.mark.parametrize(
    ("fault", "unknown"), [(StoreError, []), (UnknownError, [("memory_forget_unknown", [2])])]
)
def test_what_is_forgotten_before_one_fails_is_in_the_audit_log(
    tmp_path: Path, fault: type[StoreError], unknown: list[tuple[str, list[int]]]
) -> None:
    class Fails(MemoryStore):
        @override
        def forget(
            self, number: int, *, revision: int | None = None, stamp: str | None = None
        ) -> Memory:
            if number == 2:
                raise fault
            return super().forget(number, revision=revision, stamp=stamp)

    log = state_folder(tmp_path) / "audit.jsonl"
    store = Fails(log.with_name("memory.sqlite"))
    kept = [store.save(f"The bike number {n} is red.", separate=True).memory for n in (1, 2)]
    items = [memories.Held(memory.id, memory.stamp) for memory in kept if memory is not None]
    with pytest.raises(StoreError):
        _forget(store, tmp_path, items)
    said = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    events = [(event["event"], event["ids"]) for event in said]
    assert events == [*unknown, ("memory_forgotten", [1])]
