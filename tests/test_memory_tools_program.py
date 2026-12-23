"""The memory tools in Python and in the Rust program: one answer for every kind of request.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. See ADR 0084.
"""

import contextlib
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import contract, paths
from jarvis.longterm.ops import EMPTY
from jarvis.longterm.store import MemoryStore
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    handling,
    request_scope,
    validate_args,
)
from jarvis_host import memoryprogram, rustmemory
from jarvis_host.rustmemory import MemoryOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis.operations import Operation, Request
    from jarvis_host.toolprogram import ToolProgram

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")

MINE = ("The bike of Ann is red.", "Ben is allergic to peanuts.")

CALLS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("memory_save", {"text": "The canoe is green.", "topics": ["boats"]}),
    ("memory_save", {"text": "The bike of Ann is dark red."}),
    ("memory_save", {"text": "the bike of ann is RED"}),
    ("memory_save", {"text": "The bins of Ann are collected on Wednesdays."}),
    ("memory_save", {"text": "The bike of Ann is blue.", "replaces": 1}),
    ("memory_save", {"text": "The bike of Ann is blue.", "replaces": 99}),
    ("memory_save", {"text": "It opens with ghp_abcdefghijklmnopqrstuvwxyz0123."}),
    ("memory_save", {"text": "?!"}),
    ("memory_search", {"query": "bike  of\tAnn"}),
    ("memory_search", {"query": "bins"}),
    ("memory_search", {"query": "it's a zebra"}),
    ("memory_search", {}),
    ("memory_search", {"page": 2}),
    ("memory_search", {"page": 9}),
    ("memory_forget", {"id": 2}),
    ("memory_forget", {"id": 99}),
)


@pytest.fixture(name="program")
def _program(tmp_path: Path) -> Iterator[ToolProgram]:
    relay = Relay(Nowhere(), tmp_path)
    yield relay.program
    relay.close()


@dataclass
class Known:
    """What an operation asks of a request, each fact as a test says."""

    owner_asked: bool
    foreign: bool
    scheduled: bool
    outside: set[str]
    told: set[str]
    pc_overlap: bool
    cancelled: Callable[[], bool] = field(default=lambda: False)


def _known(facts: tuple[bool, ...]) -> Known:
    owner_asked, foreign, scheduled, outside, told = facts
    return Known(
        owner_asked,
        foreign,
        scheduled,
        outside={"web"} if outside else set(),
        told={EMPTY} if told else set(),
        pc_overlap=outside,  # both of its values come up, and it is no reason to refuse a memory
    )


def _op(ops: MemoryOps, name: str) -> Operation:
    return next(op for op in ops.operations() if op.name == name)


def _said(ops: MemoryOps, name: str, args: dict[str, Any], facts: tuple[bool, ...]) -> object:
    """Return a call's answer or refusal, and what the request then knows."""
    known = _known(facts)
    op = _op(ops, name)
    with handling(cast("Request", known)):
        try:
            cleaned = validate_args(op, args)
            if op.prepare is not None:
                cleaned = op.prepare(cleaned)
            said: object = op.run(cleaned)
        except OperationError as exc:
            said = type(exc), str(exc)
    return said, known.told


def _own(path: Path, program: ToolProgram, *, account: bool = False) -> MemoryOps:
    person = "user" if account else ""
    return MemoryOps(program, path, web=account, person=person)


def test_the_web_never_gets_the_owners_memories(
    program: ToolProgram, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also when a fault in Python names the owner's file for an account."""
    monkeypatch.setattr(rustmemory, "RECALL_S", 5.0)
    path = paths.xdg_state_home() / paths.HOST_APP / "memory.sqlite"
    MemoryStore(path).save(MINE[0])
    before = path.read_bytes()
    ops = _own(path, program, account=True)
    asked = "What colour is the bike of Ann?"
    for name, args in CALLS:
        said, _told = cast("tuple[Any, object]", _said(ops, name, args, (True, *[False] * 4)))
        assert said == (OperationRefusedError, contract.MEMORY_TOOLS["refused"]["not_theirs"])
    assert not ops.recall(asked).text
    assert path.read_bytes() == before
    assert MINE[0] in _own(path, program).recall(asked).text


def test_a_recall_given_up_ends_and_notes_no_use(
    tmp_path: Path, program: ToolProgram, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "state" / "memory.sqlite"
    store = MemoryStore(path)
    store.save(MINE[0])
    ops = _own(path, program)
    asked = "What colour is the bike of Ann?"
    assert program.call("memory_recall", {}, session="memory", within=5) is None  # it is started
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as busy:
        busy.execute("BEGIN EXCLUSIVE")  # the program waits for this
        start = time.monotonic()
        assert not ops.recall(asked).text
        assert time.monotonic() - start < 1
        assert "goes on without it" in caplog.text
        time.sleep(0.5)  # longer than the program ever waits for a recall
        busy.execute("ROLLBACK")
    # What the program still did would be there after its answer to a later call.
    assert store.count() == 1
    assert _op(ops, "memory_search")
    with request_scope(foreign=False):
        assert "bike" in _op(ops, "memory_search").run({"query": "bike"}).text
    kept = store.get(1)
    assert kept is not None
    assert not kept.recalled
    assert MINE[0] in ops.recall(asked).text
    kept = store.get(1)
    assert kept is not None
    assert len(kept.recalled) == 1


def test_a_recall_given_up_ends_no_other_call(tmp_path: Path, program: ToolProgram) -> None:
    """The program goes on with what else it was asked, in the same process."""
    path = tmp_path / "state" / "memory.sqlite"
    MemoryStore(path).save(MINE[0])
    ops = _own(path, program)
    assert program.call("memory_recall", {}, session="memory", within=5) is None  # it is started
    before = program.pid
    said: list[object] = []

    def save() -> None:
        said.append(
            _said(ops, "memory_save", {"text": "The canoe is green."}, (True, *[False] * 4))
        )

    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as busy:
        busy.execute("BEGIN EXCLUSIVE")  # both calls wait for this
        other = threading.Thread(target=save)
        other.start()
        assert not ops.recall("What colour is the bike of Ann?").text
        time.sleep(0.2)
        assert other.is_alive()
        busy.execute("ROLLBACK")
        other.join(10)
    assert "Memory [2] kept" in str(said)
    assert before == program.pid != 0


@pytest.mark.parametrize("named", ["other/state", "/nowhere/../state", ""])
def test_a_state_folder_that_is_not_absolute_is_the_usual_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """Python and the program name the same folder, whatever the variable says."""
    monkeypatch.setenv("XDG_STATE_HOME", named)
    folder = paths.xdg_state_home()
    assert folder.is_absolute()
    path = folder / paths.HOST_APP / "memory.sqlite"
    relay = Relay(Nowhere(), tmp_path)
    try:
        ops = _own(path, relay.program, account=True)
        said = _said(ops, "memory_search", {"query": "bike"}, (True, *[False] * 4))
    finally:
        relay.close()
    assert contract.MEMORY_TOOLS["refused"]["not_theirs"] in str(said)


def test_a_change_whose_request_ended_is_not_made(tmp_path: Path, program: ToolProgram) -> None:
    path = tmp_path / "state" / "memory.sqlite"
    store = MemoryStore(path)
    store.save(MINE[0])
    ops = _own(path, program)
    ended = False
    with (
        contextlib.closing(sqlite3.connect(path, isolation_level=None)) as busy,
        request_scope(foreign=False, cancelled=lambda: ended),
    ):
        forget = _op(ops, "memory_forget")
        assert forget.prepare is not None
        args = forget.prepare({"id": 1})
        busy.execute("BEGIN IMMEDIATE")
        ended = True
        start = time.monotonic()
        said: object = None
        try:
            said = forget.run(args)
        except OperationStoppedError as exc:
            said = exc
        waited = time.monotonic() - start
        busy.execute("ROLLBACK")
    assert isinstance(said, OperationStoppedError) or "may or may not" in str(said)
    assert waited < memoryprogram.WITHIN_S
    time.sleep(0.3)
    assert store.count() == 1
