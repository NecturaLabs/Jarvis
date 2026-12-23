# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""What the memory tools do when the Rust program gives no answer, or a late one."""

import contextlib
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, Any, cast

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import contract, logfiles, paths
from jarvis.longterm.store import MemoryStore, StoreError
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    request_scope,
)
from jarvis_host import rustmemory
from jarvis_host.memoryprogram import RECALL_S, answer_by
from jarvis_host.rustmemory import MemoryOps

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from pathlib import Path

    from jarvis.operations import Result
    from jarvis_host.toolprogram import ToolProgram

BIKE = "The bike of Ann is red."
ASKED = "What colour is the bike of Ann?"
LIMIT = 0.25  # how long a request waits for its memories
real = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")


@pytest.fixture(name="program")
def _program(tmp_path: Path) -> Iterator[ToolProgram]:
    relay = Relay(Nowhere(), tmp_path)
    assert relay.program.call("memory_recall", {}, session="memory", within=5) is None  # started
    yield relay.program
    relay.close()


@pytest.fixture
def path(tmp_path: Path) -> Path:
    kept = tmp_path / "state" / "memory.sqlite"
    MemoryStore(kept).save(BIKE)
    return kept


@contextlib.contextmanager
def _busy(path: Path) -> Generator[None]:
    """Hold the file, as another program that changes it does."""
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("BEGIN EXCLUSIVE")
        try:
            yield
        finally:
            db.execute("ROLLBACK")


class Stub:
    """A program that has a call for `takes` seconds and then answers as the test says."""

    def __init__(self, answer: dict[str, Any] | type[Exception] | None, takes: float = 0) -> None:
        self._answer, self._takes = answer, takes
        self.only_reads: dict[str, bool] = {}
        self.stopped: Callable[[], bool] | None = None

    def call(
        self,
        name: str,
        *_args: object,
        only_reads: bool = False,
        stopped: Callable[[], bool] | None = None,
        **_more: object,
    ) -> dict[str, Any] | None:
        self.only_reads[name], self.stopped = only_reads, stopped
        time.sleep(self._takes)
        if isinstance(self._answer, type):
            raise self._answer
        return self._answer


def _ops(path: Path, program: object, *, web: bool = False, person: str = "") -> MemoryOps:
    return MemoryOps(cast("ToolProgram", program), path, web=web, person=person)


def _run(ops: MemoryOps, name: str, args: dict[str, Any]) -> Result:
    (op,) = (op for op in ops.operations() if op.name == name)
    with request_scope(foreign=False):
        return op.run(args)


def _recalled(path: Path) -> object:
    memory = MemoryStore(path).get(1)
    assert memory is not None
    return memory.recalled


# --- a change is never made twice -------------------------------------------------------------


@pytest.mark.parametrize("answer", [{}, TimeoutError], ids=["ended", "hung"])
def test_a_change_that_got_no_answer_is_not_made_again(
    path: Path, answer: dict[str, Any] | type[Exception]
) -> None:
    """The program may have made it. Here it did not, so any change is one of Python's."""
    ops = _ops(path, Stub(answer))
    before = path.read_bytes()

    saved = _run(ops, "memory_save", {"text": "The canoe is green."})
    corrected = _run(ops, "memory_save", {"text": "The bike of Ann is blue.", "replaces": 1})
    forgotten = _run(ops, "memory_forget", {"id": 1})

    assert "may or may not have been kept" in saved.text
    assert "may or may not have been kept" in corrected.text
    assert "may or may not be forgotten" in forgotten.text
    assert path.read_bytes() == before


def test_nothing_is_done_when_the_program_does_not_take_a_call(path: Path) -> None:
    ops = _ops(path, Stub(None))
    before = path.read_bytes()

    for name, args in (
        ("memory_save", {"text": "The canoe is green."}),
        ("memory_forget", {"id": 1}),
        ("memory_search", {"query": "bike"}),
    ):
        with pytest.raises(OperationError, match="long-term memory could not be"):
            _run(ops, name, args)

    assert not ops.recall(ASKED).text  # a request goes on without its memories
    assert path.read_bytes() == before


@pytest.mark.parametrize("kind", ["ours", "foreign"])
def test_a_change_without_an_answer_leaves_no_copy_or_names_it(path: Path, kind: str) -> None:
    """Words that may be gone from the file must not stay in the copy (ADR 0084)."""
    copy = path.with_name("memory.sqlite.jarvis-before-first-change")
    ops = _ops(path, Stub({}))
    foreign = f"{copy.name} is not a copy that Jarvis made, so it was left alone and may still"
    left = "" if kind == "ours" else f", and {foreign} hold this"
    mark = contract.MEMORY["backup_mark"] if kind == "ours" else 0
    corrects = {"text": "The bike of Ann is blue.", "replaces": 1}

    for name, args, said, takes_away in (
        ("memory_save", {"text": "Ann is seven."}, "it may or may not have been kept.", False),
        ("memory_save", corrects, f"it may or may not have been kept{left}.", True),
        ("memory_forget", {"id": 1}, f"memory [1] may or may not be forgotten{left}.", True),
    ):
        copy.write_bytes(path.read_bytes())
        with contextlib.closing(sqlite3.connect(copy)) as db:
            db.execute(f"PRAGMA application_id = {mark}")
        assert said in _run(ops, name, args).text
        assert copy.exists() == (kind == "foreign" or not takes_away)


def test_a_recall_is_given_at_most_a_quarter_of_a_second_and_is_logged_under_its_request(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[object] = []
    program = Stub({})
    call = program.call

    def labelled(*args: Any, **more: Any) -> object:  # ruff: ignore[any-type] - as `Stub.call`
        requests.append(logfiles.current().get("request"))
        return call(*args, **more)

    monkeypatch.setattr(program, "call", labelled)
    with logfiles.request_labels(channel="chat", source="typed", request="0123456789abcdef"):
        assert not _ops(path, program).recall(ASKED).text
        assert not _ops(path, program).recall("  ").text

    assert requests == ["0123456789abcdef"]
    assert contract.MEMORY_TOOLS["recall_s"] == RECALL_S == LIMIT  # the program's own limit


def test_only_a_recall_is_left_without_an_answer(path: Path) -> None:
    """One that waits for its answer ends the program, and what else it has, when none comes."""
    program = Stub({})
    ops = _ops(path, program)

    assert not ops.recall(ASKED).text
    _run(ops, "memory_save", {"text": "The canoe is green."})
    _run(ops, "memory_forget", {"id": 1})

    assert program.only_reads == {
        "memory_recall": True,
        "memory_save": False,
        "memory_forget": False,
    }


def test_the_program_is_told_that_a_recall_was_given_up(path: Path) -> None:
    program = Stub({}, takes=LIMIT * 2)

    assert not _ops(path, program).recall(ASKED).text

    assert program.stopped is not None
    assert program.stopped()


@real
def test_the_program_waits_for_a_busy_file_no_longer_than_the_request(
    path: Path, program: ToolProgram
) -> None:
    asked = {"words": ASKED, "outside": True, "until": answer_by(time.monotonic() + 0.1)}

    with _busy(path):
        start = time.monotonic()
        said = program.call(
            "memory_recall",
            {"args": asked, "whose": "owner"},
            session="memory",
            within=10,
            setting={"file": str(path), "language": ""},
        )
        took = time.monotonic() - start

    assert said
    assert "failed" in said
    assert took < 1


# --- how long a request is held, and what is noted --------------------------------------------


def test_the_store_notes_no_use_and_waits_for_nobody_when_it_is_late(path: Path) -> None:
    kept = MemoryStore(path)

    assert [memory.text for memory in kept.recall(ASKED, until=time.monotonic())] == [BIKE]
    assert not _recalled(path)
    with _busy(path):
        start = time.monotonic()
        with pytest.raises(StoreError):
            kept.recall(ASKED, until=start + 0.1)
        assert time.monotonic() - start < 1
    assert kept.recall(ASKED, until=time.monotonic() + 60)
    assert _recalled(path)


@real
def test_a_recall_that_reached_the_program_late_notes_no_use_once_it_was_given_up(
    path: Path, program: ToolProgram, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = cast("Callable[..., dict[str, Any] | None]", program.call)

    def late(*args: object, **more: object) -> dict[str, Any] | None:
        time.sleep(0.15)
        return call(*args, **more)

    monkeypatch.setattr(program, "call", late)
    ops = _ops(path, program)

    with _busy(path):
        assert not ops.recall(ASKED).text
        time.sleep(0.02)
    time.sleep(0.4)

    assert not _recalled(path)


@real
def test_a_recall_in_time_notes_the_use(
    path: Path, program: ToolProgram, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rustmemory, "RECALL_S", 5.0)

    assert BIKE in _ops(path, program).recall(ASKED).text
    assert _recalled(path)


# --- with every place in the program taken ----------------------------------------------------


@contextlib.contextmanager
def _full(path: Path, program: ToolProgram) -> Generator[None]:
    """Have as many calls wait for the busy file as the program works on at once."""
    setting = {"file": str(path), "language": ""}
    known = dict.fromkeys(("heard", "scheduled", "outside", "overlap", "told_empty"), False)
    asked = {
        "step": "run",
        "args": {},
        "request": {**known, "owner_asked": True},
        "whose": "owner",
    }
    said: list[object] = []

    def search() -> None:
        said.append(
            program.call("memory_search", asked, session="memory", within=20, setting=setting)
        )

    threads = [threading.Thread(target=search) for _ in range(32)]
    with _busy(path):
        for thread in threads:
            thread.start()
        time.sleep(0.3)
        yield
    for thread in threads:
        thread.join(20)
    assert len([one for one in said if one]) == len(threads)  # each got its own answer


@real
def test_a_recall_given_up_while_it_waits_for_a_place_ends_only_itself(
    path: Path, program: ToolProgram, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rustmemory, "WITHIN_S", 0.6)  # after which a program is taken to hang
    before = program.pid

    with _full(path, program):
        assert not _ops(path, program).recall(ASKED).text
        time.sleep(0.8)

    assert before == program.pid != 0


@real
def test_a_change_whose_request_ends_while_it_waits_for_a_place_is_not_made(
    path: Path, program: ToolProgram
) -> None:
    ops = _ops(path, program)
    (save,) = (op for op in ops.operations() if op.name == "memory_save")
    before = program.pid

    with _full(path, program):
        start = time.monotonic()
        ends = start + 0.1
        with (
            request_scope(foreign=False, cancelled=lambda: time.monotonic() > ends),
            pytest.raises(OperationStoppedError),
        ):
            save.run({"text": "The canoe is green."})
        took = time.monotonic() - start

    assert took < 1
    assert before == program.pid != 0
    assert MemoryStore(path).count() == 1


# --- whose, and what is said beside a memory --------------------------------------------------


@real
def test_whatever_the_web_asks_is_an_accounts(program: ToolProgram) -> None:
    """Also when a fault in Python calls the person the owner."""
    path = paths.xdg_state_home() / paths.HOST_APP / "memory.sqlite"
    MemoryStore(path).save(BIKE)

    with pytest.raises(OperationRefusedError, match=contract.MEMORY_TOOLS["refused"]["not_theirs"]):
        _run(_ops(path, program, web=True, person="owner"), "memory_search", {})


@real
def test_an_account_gets_no_file_when_the_program_cannot_tell_which_is_the_owners(
    path: Path, tmp_path: Path
) -> None:
    folder = tmp_path / "without"
    folder.mkdir()
    relay = Relay(Nowhere(), folder)
    ops = _ops(path, relay.program, web=True, person="user")
    try:
        assert BIKE in _run(ops, "memory_search", {}).text
        relay.program.close()
        start = folder / "jarvis-tools"  # it has no home folder from now on
        start.write_text(start.read_text().replace("\nexec ", "\nexport HOME=none\nexec "))
        with pytest.raises(OperationRefusedError):
            _run(ops, "memory_search", {})
    finally:
        relay.close()


@real
@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Etc/GMT+12"])
def test_the_day_beside_a_memory_is_the_users(
    path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zone: str
) -> None:
    """At any moment it is another day than in UTC in one of the two."""
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    folder = tmp_path / zone.replace("/", "-")
    folder.mkdir()
    relay = Relay(Nowhere(), folder)
    try:
        said = _run(_ops(path, relay.program), "memory_search", {}).text
        assert time.strftime("%Y-%m-%d") in said
    finally:
        relay.close()
        monkeypatch.delenv("TZ")
        time.tzset()


@real
@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("memory_forget", {"id": 99}),
        ("memory_forget", {"id": 1}),
        ("memory_save", {"text": "The bike of Ann is blue.", "replaces": 1}),
        ("memory_save", {"text": "The bike of Ann is blue.", "replaces": 99}),
    ],
)
def test_a_copy_that_stays_is_named(
    path: Path, program: ToolProgram, name: str, args: dict[str, Any]
) -> None:
    """A file of the user's at its name is not Jarvis's to delete, and may hold the words."""
    copy = path.with_name(path.name + contract.MEMORY["backup"])
    copy.write_bytes(b"mine")

    said = _run(_ops(path, program), name, args).text

    assert copy.read_bytes() == b"mine"
    assert f"{copy.name} is not a copy that Jarvis made" in said
