"""The notes kept by Python and by the Rust program, in one file: at once and after one another.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. The tool's own tests run with the program through `rust_notes_plugin`. See ADR 0084.
"""

import collections
import fcntl
import itertools
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final, override

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import contract, paths
from jarvis.config import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    handling,
    request_scope,
)
from jarvis.wording import owner_only
from jarvis_host.notes import LOCK_WAIT_S, NAME, NotesStore
from jarvis_host.rustnotes import RustNotesStore, notes_store
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jarvis.operations import Request, Result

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


class Counted(RustNotesStore):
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


def test_the_setting_chooses_who_does_it(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    assert type(notes_store(ToolsConfig(memory="python"), path)) is NotesStore
    assert type(notes_store(ToolsConfig(), path)) is RustNotesStore


def test_a_refusal_has_the_words_of_every_other_one() -> None:
    assert contract.MEMORY_TOOLS["notes"]["refused"] == owner_only("change what you remember")


def test_python_does_what_the_program_does_not_take(tmp_path: Path) -> None:
    store = RustNotesStore(tmp_path / "notes.json", Scripted(None, None))
    assert _run(store, {"note": "Never sing."}).ok
    assert store.notes() == ["Never sing."]


def test_without_a_program_python_does_it(tmp_path: Path) -> None:
    store = RustNotesStore(tmp_path / "notes.json", ToolProgram(tmp_path / "missing"))
    assert _run(store, {"note": "Never sing."}).ok
    assert store.notes() == ["Never sing."]


@pytest.mark.parametrize("lost", [{}, TimeoutError()])
def test_a_change_without_an_answer_is_not_made_again(
    tmp_path: Path, lost: dict[str, Any] | Exception
) -> None:
    program = Scripted(None, lost)
    store = RustNotesStore(tmp_path / "notes.json", program)
    said = _run(store, {"note": "Never sing."})
    assert said.uncertain
    assert not said.ok
    assert "may or may not have been changed" in said.text
    assert [asked["step"] for asked in program.asked] == ["prepare", "run"]
    assert not store.notes()


def test_a_request_that_is_not_the_users_never_reaches_the_program(tmp_path: Path) -> None:
    program = Scripted()
    run = RustNotesStore(tmp_path / "notes.json", program).operation().run
    with pytest.raises(OperationRefusedError):
        run({"note": "Never sing."})  # no request at all
    with request_scope(foreign=False, scheduled=True), pytest.raises(OperationRefusedError):
        run({"note": "Never sing."})
    assert not program.asked


@pytest.mark.parametrize(("person", "whose"), [("owner", "owner"), ("user", "account")])
def test_the_program_is_told_whose_notes_they_are(tmp_path: Path, person: str, whose: str) -> None:
    program = Scripted(None, None)
    _run(RustNotesStore(tmp_path / "notes.json", program, person=person), {"note": "Hum."})
    assert [asked["whose"] for asked in program.asked] == [whose, whose]


# The program at work.


def _told(store: NotesStore, args: dict[str, Any], request: Request) -> tuple[object, ...]:
    op = store.operation()
    assert op.prepare is not None
    with handling(request):
        held = op.prepare(args)
        try:
            done = op.run(held)
        except OperationError as exc:
            return held, type(exc), str(exc)
    return held, done


def _files(folder: Path) -> dict[str, str]:
    """Return what a folder holds, without the times in it."""
    found: dict[str, str] = {}
    for path in sorted(folder.iterdir()):
        name = re.sub(r"\.bad-.*", ".bad", path.name)
        text = path.read_bytes().decode("utf-8", "backslashreplace")
        found[f"{name} {path.stat().st_mode:o}"] = re.sub(r'"at": \d{10}\b', '"at": 0', text)
    return found


LETTERS: Final = (*"ab. \"'\\{}\t\n\r\0\x7f\u00a0\u00ad\u200b\u200d\u2028\u202e", "é", "ß", "日")
MORE_LETTERS: Final = ("e\u0301", "שלום", "\U0001f600", "\U000e0001", "\ue000", "\uffff", "\x1c")


def _text(chance: random.Random) -> str:
    if chance.random() < 0.4:
        return f"Rule {chance.randint(1, 45)}."
    size = chance.choice((0, 1, 3, 12, 199, 200))
    return "".join(chance.choice(LETTERS + MORE_LETTERS) for _ in range(size))


def _start(chance: random.Random) -> bytes | None:
    """Return a file to begin with: mostly one Jarvis wrote, or one that somebody edited."""
    odd: tuple[Any, ...] = (None, 5, "x", [], {}, {"text": 5}, {"at": 1}, {"text": None})
    rows: list[Any] = [
        {"text": _text(chance), "at": 1_700_000_000}
        | ({"heard": chance.choice((True, True, False, 1, "yes", None))} if n % 3 else {})
        for n in range(chance.choice((0, 1, 3, 38, 39, 40, 41, 60)))
    ]
    if chance.random() < 0.3:
        rows.insert(chance.randint(0, len(rows)), chance.choice(odd))
    state: Any = {"notes": rows, "version": 1}
    match chance.randint(0, 15):
        case 0:
            return None
        case 1:
            state = chance.choice((*odd, {"notes": {"text": "x"}, "version": 1}, {"version": 1}))
        case 2:
            state["version"] = chance.choice((0, 2, -1, 1.0, "1", True, None, 10**30))
        case 3:
            del state["version"]
        case 4:
            return chance.choice((b"", b"{", b"\xff{}", b"\xef\xbb\xbf{}", b'{"notes": []} x'))
        case _:
            pass
    return json.dumps(state, ensure_ascii=chance.random() < 0.5).encode()


@needs_program
def test_both_do_the_same_whatever_comes(tmp_path: Path, program: ToolProgram) -> None:
    """Python and the program each go through the same random stories, on a file of its own."""
    answered = calls = 0
    for seed in range(STORIES):
        chance = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - so that it can be repeated
        start = _start(chance)
        folders = [tmp_path / f"{side}-{seed}" for side in ("python", "rust")]
        for folder in folders:
            folder.mkdir(mode=0o700)
            if start is not None:
                (folder / "notes.json").write_bytes(start)
                (folder / "notes.json").chmod(0o600)
        python = NotesStore(folders[0] / "notes.json")
        rust = Counted(folders[1] / "notes.json", program)
        for step in range(12):
            args: dict[str, Any] = {}
            if chance.random() < 0.7:
                args["note"] = _text(chance)
            if chance.random() < 0.4:
                args["remove"] = chance.randint(1, 41)
            asked: Any = SimpleNamespace(
                owner_asked=chance.random() < 0.95,
                foreign=chance.random() < 0.3,
                scheduled=chance.random() < 0.05,
                pc_overlap=chance.random() < 0.3,  # no reason to refuse a note
                outside=set(),
                told=set(),
                cancelled=lambda: False,
            )
            one, other = (_told(store, dict(args), asked) for store in (python, rust))
            about = f"story {seed}, step {step}: {args}"
            assert one == other, about
            assert _files(folders[0]) == _files(folders[1]), about
            calls += 1 + (asked.owner_asked and not asked.scheduled)
        answered += rust.answered
    assert answered == calls  # Python did none of the program's work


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
    op = RustNotesStore(path, program, person="user").operation()
    assert op.prepare is not None
    refused = contract.MEMORY_TOOLS["refused"]["not_theirs"]
    with request_scope(foreign=False):
        with pytest.raises(OperationRefusedError, match=re.escape(refused)):
            op.prepare({"remove": 1})
        with pytest.raises(OperationRefusedError, match=re.escape(refused)):
            op.run({"note": "Hum."})
    assert path.read_bytes() == before
    assert _run(RustNotesStore(path, program), {"note": "Hum."}).ok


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
    store = RustNotesStore(path, program)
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
    """Three of each side change one file. Each note in it was kept once, and none is missing."""
    sides = [(side, number) for number, side in enumerate(["python", "rust"] * 3)]
    crowd = [
        subprocess.Popen([sys.executable, CROWD, side, tmp_path, str(n), str(SECONDS), *more])
        for side, n in sides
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
    for side, number in sides:
        lines = (tmp_path / f"did-{number}").read_text(encoding="utf-8").splitlines()
        did = [json.loads(line) for line in lines]
        assert sum("gone" in one for one in did) >= 5, f"{side} {number} had no turn"
        assert side == "python" or did.pop()["answered"] >= 5, f"{number} went on in Python"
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
