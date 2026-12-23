"""The notes, which the Rust program changes and Python lists: at once and after one another.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. See ADR 0084.
"""

import collections
import fcntl
import itertools
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import contract, paths
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    request_scope,
)
from jarvis.wording import owner_only
from jarvis_host.notes import LOCK_WAIT_S, NAME, NotesStore
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jarvis.operations import Result

SECONDS: Final = float(os.environ.get("JARVIS_CROWD_S", "4"))
STORIES: Final = int(os.environ.get("JARVIS_STORIES", "60"))
CROWD: Final = Path(__file__).parent / "notes_crowd.py"
OWN: Final = {"owner_asked": True, "heard": False, "scheduled": False}
needs_program = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")


@pytest.fixture(name="program")
def _program(tmp_path: Path) -> Iterator[ToolProgram]:
    relay = Relay(Nowhere(), tmp_path)
    yield relay.program
    relay.close()


class Counted(NotesStore):
    """The notes of the program, with how many calls it answered itself."""

    answered = 0

    @override
    def _ask(self, step: str, args: dict[str, Any]) -> dict[str, Any] | None:
        done = super()._ask(step, args)
        self.answered += bool(done)
        return done


class Scripted(ToolProgram):
    """A program that says what a test wants it to."""

    def __init__(self, *said: dict[str, Any] | Exception | None) -> None:
        super().__init__(Path("/nonexistent"))
        self._said = list(said)
        self.asked: list[dict[str, Any]] = []

    @override
    def call(self, name: str, args: dict[str, Any], **_more: Any) -> dict[str, Any] | None:
        assert name == NAME
        self.asked.append(args)
        said = self._said.pop(0)
        if isinstance(said, Exception):
            raise said
        return said


def _run(store: NotesStore, args: dict[str, Any]) -> Result:
    op = store.operation()
    assert op.prepare is not None
    with request_scope(foreign=False):
        return op.run(op.prepare(args))


# What Python makes of the program's answers.


@pytest.mark.parametrize("has_one", [True, False])
def test_nothing_is_changed_when_the_program_does_not_take_a_call(
    tmp_path: Path, *, has_one: bool
) -> None:
    store = NotesStore(tmp_path / "notes.json", Scripted(None, None) if has_one else None)
    op = store.operation()
    assert op.prepare is not None
    with request_scope(foreign=False):
        for do in (op.prepare, op.run):
            with pytest.raises(OperationError, match="the notes could not be saved"):
                do({"note": "Never sing."})
    assert not store.notes()


@pytest.mark.parametrize("lost", [{}, TimeoutError()])
def test_a_change_without_an_answer_is_not_made_again(
    tmp_path: Path, lost: dict[str, Any] | Exception
) -> None:
    program = Scripted({"done": {"note": "Never sing.", "drops": []}}, lost)
    store = NotesStore(tmp_path / "notes.json", program)
    said = _run(store, {"note": "Never sing."})
    assert said.uncertain
    assert not said.ok
    assert "may or may not have been changed" in said.text
    assert [asked["step"] for asked in program.asked] == ["prepare", "run"]
    assert not store.notes()


@pytest.mark.parametrize(("person", "whose"), [("owner", "owner"), ("user", "account")])
def test_the_program_is_told_whose_notes_they_are(tmp_path: Path, person: str, whose: str) -> None:
    done = {"done": {"text": "Kept.", "ok": True}}
    program = Scripted(done, done)
    _run(NotesStore(tmp_path / "notes.json", program, person=person), {"note": "Hum."})
    assert [asked["whose"] for asked in program.asked] == [whose, whose]


# The program at work.


@needs_program
def test_the_program_refuses_for_itself(tmp_path: Path, program: ToolProgram) -> None:
    """Python looks first. A fault there leaves the program's own look."""
    path = tmp_path / "state" / "notes.json"
    store = NotesStore(path)
    store.save(["Never sing."])
    before = path.read_bytes()
    facts = {**OWN, "outside": False, "overlap": False, "told_empty": False}
    wrong: list[Any] = [None, {}, OWN, {**facts, "owner_asked": False}]
    wrong += [{**facts, "scheduled": True}, {**facts, "scheduled": "no"}]
    for request, args in itertools.product(wrong, ({"remove": 1}, {"note": "Hum."}, {})):
        asked = {"args": args, "request": request, "whose": "owner"}
        setting = {"file": str(path)}
        said = program.call(NAME, asked, session="notes", within=5, setting=setting)
        assert said == {
            "failed": {"kind": "refused", "text": owner_only("change what you remember")}
        }
    assert path.read_bytes() == before


@needs_program
def test_an_account_never_gets_the_owners_notes(program: ToolProgram) -> None:
    """Also when a fault in Python names the owner's file for an account."""
    path = paths.xdg_state_home() / paths.HOST_APP / "notes.json"
    NotesStore(path).save(["Never sing."])
    before = path.read_bytes()
    op = NotesStore(path, program, person="user").operation()
    assert op.prepare is not None
    refused = contract.MEMORY_TOOLS["refused"]["not_theirs"]
    with request_scope(foreign=False):
        with pytest.raises(OperationRefusedError, match=re.escape(refused)):
            op.prepare({"remove": 1})
        with pytest.raises(OperationRefusedError, match=re.escape(refused)):
            op.run({"note": "Hum."})
    assert path.read_bytes() == before
    assert _run(NotesStore(path, program), {"note": "Hum."}).ok


@needs_program
def test_the_program_waits_for_another_and_gives_up_without_writing(
    tmp_path: Path, program: ToolProgram
) -> None:
    path = tmp_path / "state" / "notes.json"
    store = Counted(path, program)
    store.save(["Never sing."])
    before = path.read_bytes()
    with path.with_name("notes.json.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        start = time.monotonic()
        with pytest.raises(OperationError, match="could not be saved"):
            _run(store, {"note": "Hum."})
        assert LOCK_WAIT_S * 0.9 < time.monotonic() - start < LOCK_WAIT_S * 3
        assert path.read_bytes() == before
        threading.Timer(0.3, fcntl.flock, (held, fcntl.LOCK_UN)).start()
        assert _run(store, {"note": "Hum."}).ok
    assert store.notes() == ["Never sing.", "Hum."]
    assert store.answered == 3  # what the first and the second prepared, and the second


@needs_program
def test_a_change_whose_request_ended_is_not_made(tmp_path: Path, program: ToolProgram) -> None:
    path = tmp_path / "state" / "notes.json"
    store = NotesStore(path, program)
    store.save(["Never sing."])
    op = store.operation()
    ended = threading.Event()
    with (
        path.with_name("notes.json.lock").open("w") as held,
        request_scope(foreign=False, cancelled=ended.is_set),
    ):
        fcntl.flock(held, fcntl.LOCK_EX)
        threading.Timer(0.2, ended.set).start()
        threading.Timer(0.5, fcntl.flock, (held, fcntl.LOCK_UN)).start()
        with pytest.raises(OperationStoppedError, match="the notes were not changed"):
            op.run({"note": "Hum."})
    assert store.notes() == ["Never sing."]


@needs_program
@pytest.mark.parametrize("more", [(), ("kill",)])
def test_nothing_is_lost_when_many_change_them_at_once(
    tmp_path: Path, more: tuple[str, ...]
) -> None:
    """Six programs change one file. Each note in it was kept once, and none is missing."""
    crowd = [
        subprocess.Popen([sys.executable, CROWD, tmp_path, str(n), str(SECONDS), *more])
        for n in range(6)
    ]
    path = tmp_path / "state" / "notes.json"
    while any(one.poll() is None for one in crowd):
        if path.exists():  # whoever looks finds a whole file, or none after the last note
            try:
                text = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            assert json.loads(text)["version"] == 1
        time.sleep(0.005)
    assert [one.returncode for one in crowd] == [0] * len(crowd)
    kept: collections.Counter[str] = collections.Counter()
    gone: collections.Counter[str] = collections.Counter()
    perhaps: list[dict[str, Any]] = []
    for number in range(6):
        lines = (tmp_path / f"did-{number}").read_text(encoding="utf-8").splitlines()
        did = [json.loads(line) for line in lines]
        assert sum("gone" in one for one in did) >= 5, f"{number} had no turn"
        assert did.pop()["answered"] >= 5
        for one in did:
            if "perhaps" in one:
                perhaps.append(one["perhaps"])
            else:
                kept.update([one["kept"]] if one.get("kept") else [])
                gone.update(one.get("gone", []))
    assert bool(perhaps) <= bool(more)
    now = NotesStore(path).notes()
    assert len(now) == len(set(now))
    # What a lost answer leaves open is whether that one change was made, all of it or nothing. One
    # that kept a note was, if anyone saw the note. One that only took a note away was, if nobody
    # else did and it is not there.
    seen = {*now, *gone, *(text for one in perhaps for text in one["gone"])}
    for one in sorted(perhaps, key=lambda one: not one["kept"]):
        new, taken = one["kept"], one["gone"]
        if new in seen if new else not any(text in now or gone[text] for text in taken):
            kept.update([new] if new else [])
            gone.update(taken)
    assert max(gone.values()) == 1, "a note was taken away twice"
    assert set(now) == set(kept) - set(gone)
