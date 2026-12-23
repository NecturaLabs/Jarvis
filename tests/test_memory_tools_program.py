"""The memory tools in Python and in the Rust program: one answer for every kind of request.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. The tools' own tests run with the program through `rust_memory_plugin`. See ADR 0084.
"""

import contextlib
import itertools
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import contract, paths
from jarvis.config import ToolsConfig
from jarvis.longterm.ops import EMPTY, MemoryOps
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
from jarvis_host.rustmemory import RustMemoryOps, memory_ops

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis.operations import Operation, Request
    from jarvis_host.toolprogram import ToolProgram

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")

FACTS = ("owner_asked", "foreign", "scheduled", "outside", "told_empty")
OUTSIDE = "The bins of <b>Ann</b> are collected on Tuesdays."
MINE = ("The bike of Ann is red.", "Ben is allergic to peanuts.", *(f"Box {n}." for n in range(9)))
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


class Counted(RustMemoryOps):
    """The program's operations, with how many calls it answered itself."""

    answered = 0

    @override
    def _call(
        self,
        name: str,
        args: dict[str, Any],
        *,
        stopped: Callable[[], bool] | None = None,
        only_reads: bool = False,
    ) -> dict[str, Any] | None:
        said = super()._call(name, args, stopped=stopped, only_reads=only_reads)
        self.answered += bool(said)
        return said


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


def _rows(path: Path) -> list[tuple[object, ...]]:
    if not path.exists():
        return []
    with contextlib.closing(sqlite3.connect(path)) as db:
        return db.execute(
            "SELECT id, text, topics, same, outside, recalled, revision FROM memories ORDER BY id"
        ).fetchall()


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


def _bases(folder: Path) -> list[Path]:
    """Return the files a call may find: none, the user's own words, and outside ones among them."""
    bases = [folder / name / "memory.sqlite" for name in ("none", "mine", "both")]
    for base, facts in ((bases[1], MINE), (bases[2], (*MINE, OUTSIDE))):
        store = MemoryStore(base, clock=lambda: 1_800_000_000.0)
        for fact in facts:
            store.save(fact, separate=True, outside=fact is OUTSIDE, topics=["words"])
    return bases


def _differ(
    folder: Path, program: ToolProgram, mixes: list[tuple[bool, ...]], kind: type[Counted] = Counted
) -> tuple[list[str], int, int]:
    """Return where the two differ, how many calls were made and how many Rust answered."""
    differ: list[str] = []
    made = answered = 0
    here, there = (folder / side / "memory.sqlite" for side in ("python", "rust"))
    for base, web in itertools.product(_bases(folder), (False, True)):
        person = "user" if web else ""
        python = MemoryOps(MemoryStore(here), web=web, person=person)
        rust = kind(MemoryStore(there), program, there, web=web, person=person)
        before: object = None
        for facts, (name, args) in itertools.product(mixes, CALLS):
            if before != _rows(there) or not made:
                for path in (here, there):
                    shutil.rmtree(path.parent, ignore_errors=True)
                    path.parent.mkdir(mode=0o700)
                    if base.exists():
                        shutil.copy2(base, path)
                before = _rows(there)
            made += 1
            one, other = (_said(ops, name, dict(args), facts) for ops in (python, rust))
            if one != other or _rows(here) != _rows(there):
                differ.append(f"{base.parent.name} {web} {facts} {name} {args}: {one} | {other}")
            before = before if _rows(here) == before == _rows(there) else None
        for words, outside in itertools.product(
            ("What colour is the bike of Ann?", "When are the bins of Ann collected?", "zebra"),
            (False, True),
        ):
            made += 1
            one, other = (ops.recall(words, include_outside=outside) for ops in (python, rust))
            if one != other:
                differ.append(f"{base.parent.name} {web} {words} {outside}: {one} | {other}")
        answered += rust.answered
    return differ, made, answered


def test_both_answer_every_kind_of_request_alike(
    tmp_path: Path, program: ToolProgram, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rustmemory, "RECALL_S", 5.0)  # a busy computer is no difference
    mixes = list(itertools.product((False, True), repeat=len(FACTS)))
    differ, made, answered = _differ(tmp_path, program, mixes)
    assert not differ, f"{len(differ)} of {made}: {differ[:3]}"
    assert made == (len(mixes) * len(CALLS) + 6) * 3 * 2
    # Rust answered each of them, a change in two steps, and Python did none of its work.
    assert answered >= made


@pytest.mark.parametrize("fact", FACTS)
def test_one_wrong_fact_is_seen(
    tmp_path: Path, program: ToolProgram, fact: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comparison above notices each fact the program gets wrong."""
    monkeypatch.setattr(rustmemory, "RECALL_S", 5.0)
    said = {"foreign": "heard"}.get(fact, fact)

    class Wrong(Counted):
        @override
        def _call(
            self,
            name: str,
            args: dict[str, Any],
            *,
            stopped: Callable[[], bool] | None = None,
            only_reads: bool = False,
        ) -> dict[str, Any] | None:
            if request := args.get("request"):
                args = {**args, "request": {**request, said: not request[said]}}
            return super()._call(name, args, stopped=stopped, only_reads=only_reads)

    # The user's own request, and for what is heard one that is refused with that reason.
    mixes: list[tuple[bool, ...]] = [(fact != "foreign", False, False, False, False)]
    differ, _made, _answered = _differ(tmp_path, program, mixes, Wrong)
    assert differ


def _own(path: Path, program: ToolProgram, *, account: bool = False) -> RustMemoryOps:
    person = "user" if account else ""
    return RustMemoryOps(MemoryStore(path), program, path, web=account, person=person)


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


def test_the_setting_chooses_who_does_it(tmp_path: Path) -> None:
    path = tmp_path / "memory.sqlite"
    assert type(memory_ops(path, ToolsConfig(memory="python"))) is MemoryOps
    assert type(memory_ops(path, ToolsConfig())) is RustMemoryOps
