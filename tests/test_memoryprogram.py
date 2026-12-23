"""Long-term memory with the Rust program at work: what Python makes of each of its answers.

A stand-in takes the program's place here. `tests/test_memory_program.py` asks the real one, where
it is built.
"""

import json
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, cast, override

import pytest

from jarvis import logfiles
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
from jarvis.operations import request_scope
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
        self, name: str, args: dict[str, Any], *, session: str, within: float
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
    later.set()
    assert ended.wait(5)
    assert len(program.asked) == 1  # and Python did not look for itself


def test_a_recall_is_given_at_most_a_quarter_of_a_second() -> None:
    assert pytest.approx(250) == memoryprogram.RECALL_S * 1000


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
    assert type(memoryprogram.store(path, ToolsConfig())) is MemoryStore
    assert type(memoryprogram.store(path, ToolsConfig(memory="rust"))) is ProgramStore
    assert type(memoryprogram.store(path, ToolsConfig.without_program())) is MemoryStore


def test_the_copy_goes_before_a_memory_is_said_to_be_gone(tmp_path: Path) -> None:
    path = tmp_path / "state" / "memory.sqlite"
    store = MemoryStore(path)
    ops = {op.name: op for op in MemoryOps(store).operations()}
    copy = path.with_name("memory.sqlite.backup")

    def forget(number: int) -> str:
        with request_scope(foreign=False, words="Forget the bike."):
            return ops["memory_forget"].run({"id": number}).text

    for number in (1, 2):
        store.save(f"The bike number {number} is red.", separate=True)
    copy.write_bytes(b"The bike is red.")
    assert forget(1).startswith("Memory [1] is forgotten. ")
    assert not copy.exists()

    copy.mkdir()  # what cannot be deleted
    said = forget(2)
    assert said == (
        "Memory [2] is forgotten. But a copy from before is still in memory.sqlite.backup, which "
        "could not be deleted. Tell the owner in a few words."
    )


@pytest.mark.parametrize("linked", ["state", "state/jarvis"])
def test_no_link_in_a_web_profile_leads_to_the_memories_of_another(
    tmp_path: Path, linked: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's own folders may be reached by a link; those of an account may not (ADR 0084)."""
    mine, other = tmp_path / "mine", tmp_path / "other"
    memories.memory_store(other, ToolsConfig()).save("The bike of Ann is red.")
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
    assert memories.memory_store(other, ToolsConfig()).count() == 1


def test_the_memories_page_asks_the_store_the_setting_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = memories.memory_store(tmp_path, ToolsConfig()).save("The bike is red.").memory
    assert memory is not None
    program = Program(lambda: {"memories": [ROW], "count": 1})
    monkeypatch.setattr(toolprogram, "shared", lambda _path: program)
    rust = ToolsConfig(memory="rust")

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
    assert memories.memory_store(tmp_path, ToolsConfig()).count() == 1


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
