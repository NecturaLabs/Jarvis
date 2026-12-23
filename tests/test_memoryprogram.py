"""Long-term memory with the Rust program at work: what Python makes of each of its answers.

A stand-in takes the program's place here. `tests/test_memory_program.py` asks the real one, where
it is built.
"""

import contextlib
import json
import logging
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, Any, cast, override

import pytest

from jarvis import contract, logfiles
from jarvis.config import ToolsConfig
from jarvis.longterm.ops import MemoryOps
from jarvis.longterm.store import (
    ChangedError,
    FullError,
    Memory,
    MemoryStore,
    SecretError,
    StoreError,
    UnknownError,
)
from jarvis.operations import Result, request_scope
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
        self.stopped: Callable[[], bool] | None = None

    def call(
        self,
        name: str,
        args: dict[str, Any],
        *,
        session: str,
        within: float,
        stopped: Callable[[], bool] | None = None,
        only_reads: bool = False,
    ) -> dict[str, Any] | None:
        assert only_reads == (args["do"] == "recall") == (stopped is not None)
        self.stopped = stopped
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


def test_the_answers_of_the_program_are_those_of_the_store(tmp_path: Path) -> None:
    store, program = _store(tmp_path, lambda: {"status": "saved", "memory": ROW})
    saved = store.save("The bike is red.", topics=("cycling",), outside=True)
    assert (saved.status, saved.memory and saved.memory.topics) == ("saved", ("cycling",))
    assert program.asked == [
        {
            "do": "save",
            "path": str(tmp_path / "state" / "memory.sqlite"),
            "language": "",
            "text": "The bike is red.",
            "topics": ["cycling"],
            "outside": True,
            "separate": False,
            "replaces": None,
            "revision": None,
            "stamp": None,
        }
    ]
    program.answer = lambda: {"memories": [ROW, ROW]}
    assert [memory.id for memory in store.search("bike")] == [7, 7]
    program.answer = lambda: {"memory": None}
    assert store.get(9) is None
    program.answer = lambda: {"count": 3}
    assert store.count() == 3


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
        store.save("The bike is red.")
    assert type(caught.value) is error


def test_python_does_what_the_program_does_not_take(tmp_path: Path) -> None:
    store, program = _store(tmp_path, lambda: None)
    assert store.save("The bike of Ann is red.").status == "saved"
    assert [memory.text for memory in store.recall("the red bike of Ann")] == [
        "The bike of Ann is red."
    ]
    assert store.count() == 1
    assert store.forget(1).id == 1
    assert store.clear() == 0
    assert [asked["do"] for asked in program.asked] == [
        "save",
        "recall",
        "count",
        "forget",
        "clear",
    ]


@pytest.mark.parametrize("answer", [dict, _hangs, lambda: {"status": 5}], ids=str)
def test_a_change_without_an_answer_is_not_made_again(
    tmp_path: Path, answer: Callable[[], dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    store, program = _store(tmp_path, answer)
    ops = {op.name: op for op in MemoryOps(store).operations()}
    with request_scope(foreign=False, words="Keep that the bike is red."):
        kept = ops["memory_save"].run({"text": "The bike is red."})
        gone = ops["memory_forget"].run({"id": 7})

    assert (kept.ok, kept.uncertain, gone.ok, gone.uncertain) == (False, True, False, True)
    assert kept.text == (
        "Uncertain: it may or may not have been kept. Don't try it again in this request. Tell the "
        "owner you don't know."
    )
    assert "memory [7] may or may not be forgotten" in gone.text
    assert [asked["do"] for asked in program.asked] == ["save", "forget"]
    assert not MemoryStore(tmp_path / "state" / "memory.sqlite").count()
    assert "bike" not in caplog.text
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


def test_a_request_goes_on_without_memories_that_take_too_long(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    later, ended = threading.Event(), threading.Event()

    def slow() -> dict[str, Any]:
        later.wait(10)
        ended.set()
        return {"memories": [ROW]}

    store, program = _store(tmp_path, slow)
    monkeypatch.setattr(memoryprogram, "RECALL_S", 0.05)
    before = time.monotonic()
    assert not MemoryOps(store).recall("the red bike of Ann").text
    assert time.monotonic() - before < 5
    assert "goes on without it" in caplog.text
    assert "bike" not in caplog.text
    assert program.stopped is not None
    assert program.stopped()  # so the program is told
    later.set()
    assert ended.wait(5)
    assert len(program.asked) == 1  # and Python did not look for itself


def test_a_recall_is_given_at_most_a_quarter_of_a_second() -> None:
    assert pytest.approx(250) == memoryprogram.RECALL_S * 1000
    assert contract.MEMORY_TOOLS["recall_s"] == memoryprogram.RECALL_S  # the program's own limit


def test_a_recall_is_logged_under_its_request(tmp_path: Path) -> None:
    store, program = _store(tmp_path, lambda: {"memories": [ROW]})
    with logfiles.request_labels(channel="chat", source="typed", request="0123456789abcdef"):
        assert [memory.id for memory in store.recall("the red bike")] == [7]
    assert program.requests == ["0123456789abcdef"]
    assert not store.recall("  ")
    assert len(program.asked) == 1


def test_a_recall_that_fails_gives_nothing(tmp_path: Path) -> None:
    store, program = _store(tmp_path, dict)
    assert not MemoryOps(store).recall("the red bike").text
    assert len(program.asked) == 1


def test_the_setting_chooses_the_store(tmp_path: Path) -> None:
    path = tmp_path / "memory.sqlite"
    assert type(memoryprogram.store(path, ToolsConfig(memory="python"))) is MemoryStore
    assert type(memoryprogram.store(path, ToolsConfig())) is ProgramStore
    assert type(memoryprogram.store(path, ToolsConfig.without_program())) is MemoryStore


def _copy_beside(path: Path, *, marked: bool = True) -> Path:
    """Copy the memory file as the program does before its first change, or as a person would."""
    copy = path.with_name("memory.sqlite.jarvis-before-first-change")
    copy.write_bytes(path.read_bytes())
    if marked:
        with contextlib.closing(sqlite3.connect(copy)) as db:
            db.execute(f"PRAGMA application_id = {contract.MEMORY['backup_mark']}")
    return copy


def _run(store: MemoryStore, name: str, args: dict[str, Any]) -> Result:
    op = next(op for op in MemoryOps(store).operations() if op.name == name)
    with request_scope(foreign=False, words="Forget the bike."):
        return op.run(args)


PYTHON = ToolsConfig(memory="python")  # the program is the default
UNREADABLE = "a copy from before is still in {name}, which could not be deleted"
FOREIGN = "{name} is not a copy that Jarvis made, so it was left alone and may still hold this"


@pytest.mark.parametrize("kind", ["ours", "unreadable", "foreign"])
def test_the_copy_goes_before_a_memory_is_said_to_be_gone(tmp_path: Path, kind: str) -> None:
    store = _two_bikes(tmp_path)
    copy = _copy_beside(_file(tmp_path), marked=kind != "foreign")
    if kind == "unreadable":
        copy.chmod(0)
    said = _run(store, "memory_forget", {"id": 1}).text
    if kind == "ours":
        assert said.startswith("Memory [1] is forgotten. Say so")
        assert not copy.exists()
        return
    left = (UNREADABLE if kind == "unreadable" else FOREIGN).format(name=copy.name)
    assert said == f"Memory [1] is forgotten. But {left}. Tell the owner in a few words."
    assert copy.exists()


def _file(folder: Path) -> Path:
    return folder / "state" / "memory.sqlite"


def _two_bikes(folder: Path) -> MemoryStore:
    store = MemoryStore(_file(folder))
    for number in (1, 2):
        store.save(f"The bike number {number} is red.", separate=True)
    return store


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
def test_a_forget_without_an_answer_leaves_no_copy_or_names_it(tmp_path: Path, kind: str) -> None:
    _two_bikes(tmp_path)
    store = Ends(_file(tmp_path))
    copy = _copy_beside(_file(tmp_path), marked=kind == "ours")
    left = "" if kind == "ours" else f", and {FOREIGN.format(name=copy.name)}"

    unknown = _run(store, "memory_forget", {"id": 1})
    assert unknown.uncertain
    assert f"memory [1] may or may not be forgotten{left}." in unknown.text
    assert copy.exists() == bool(left)

    # The next attempt finds nothing to forget. What the first one left is looked for again.
    again = _copy_beside(_file(tmp_path), marked=kind == "ours")
    missing = _run(MemoryStore(_file(tmp_path)), "memory_forget", {"id": 1})
    assert not missing.ok
    assert f"there is no memory [1]{left}." in missing.text
    assert again.exists() == bool(left)


@pytest.mark.parametrize("kind", ["ours", "foreign"])
def test_a_correction_without_an_answer_leaves_no_copy_or_names_it(
    tmp_path: Path, kind: str
) -> None:
    path = _file(tmp_path)
    _two_bikes(tmp_path)
    store, program = _store(tmp_path, _hangs)
    copy = _copy_beside(path, marked=kind == "ours")
    left = "" if kind == "ours" else f", and {FOREIGN.format(name=copy.name)}"

    # Nothing is taken out by a new memory, so the copy stays.
    said = _run(store, "memory_save", {"text": "Ann is seven."}).text
    assert "it may or may not have been kept." in said
    assert copy.exists()
    args = {"text": "The bike is blue.", "replaces": 1}
    said = _run(store, "memory_save", args).text
    assert f"it may or may not have been kept{left}." in said
    assert copy.exists() == bool(left)

    _copy_beside(path, marked=kind == "ours")
    program.answer = lambda: {"error": "missing"}
    said = _run(store, "memory_save", args).text
    assert f"there is no memory [1]{left}." in said
    assert copy.exists() == bool(left)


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
        memories.forget(Ends(_file(tmp_path)), root, items)
    assert copy.exists() == (kind == "foreign")
    assert ("is not a copy that Jarvis made" in caplog.text) == (kind == "foreign")

    _copy_beside(_file(tmp_path), marked=kind == "ours")
    store = MemoryStore(_file(tmp_path))
    if kind == "foreign":
        with pytest.raises(StoreError, match="is not a copy that Jarvis made"):
            memories.forget(store, root, items)
    else:
        assert memories.forget(store, root, items)["forgotten"] == []
        assert not copy.exists()


@pytest.mark.parametrize("linked", ["state", "state/jarvis"])
def test_no_link_in_a_web_profile_leads_to_the_memories_of_another(
    tmp_path: Path, linked: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's own folders may be reached by a link; those of an account may not (ADR 0084)."""
    mine, other = tmp_path / "mine", tmp_path / "other"
    memories.memory_store(other, PYTHON).save("The bike of Ann is red.")
    link = mine / linked
    link.parent.mkdir(parents=True)
    link.symlink_to(other / linked)
    program = Program(lambda: {"memories": [ROW]})
    monkeypatch.setattr("jarvis_host.toolprogram.shared", lambda _chosen: program)
    for kind in ("python", "rust"):
        with pytest.raises(LinkError):
            memories.memory_store(mine, ToolsConfig(memory=kind))
        with pytest.raises(LinkError):
            memories.recalled(mine, "What colour is the bike of Ann?", ToolsConfig(memory=kind))
    assert not program.asked
    assert memories.memory_store(other, PYTHON).count() == 1


def test_the_memories_page_asks_the_store_the_setting_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = memories.memory_store(tmp_path, PYTHON).save("The bike is red.").memory
    assert memory is not None
    program = Program(lambda: {"memories": [ROW], "count": 1})
    monkeypatch.setattr(toolprogram, "shared", lambda _path: program)
    rust = ToolsConfig()

    assert memories.list_reply(tmp_path, "", rust).data["count"] == 1
    assert [asked["do"] for asked in program.asked] == ["newest", "count"]
    assert program.asked[0]["path"] == str(state_folder(tmp_path) / "memory.sqlite")

    program.answer = _hangs
    item = {"id": memory.id, "stamp": memory.stamp}
    said = memories.forget_reply(tmp_path, {"memories": [item]}, rust)
    assert (said.status, said.error) == (
        500,
        "Jarvis doesn't know if those memories are forgotten. Open the list again.",
    )
    assert memories.memory_store(tmp_path, PYTHON).count() == 1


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
        memories.forget(store, tmp_path, items)
    said = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    events = [(event["event"], event["ids"]) for event in said]
    assert events == [*unknown, ("memory_forgotten", [1])]
