"""The style and the user's details, which the Rust program changes and Python reads.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. See ADR 0084.
"""

import fcntl
import itertools
import json
import logging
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
    handling,
    request_scope,
)
from jarvis_host import persona
from jarvis_host.owner import OwnerDetails
from jarvis_host.persona import PersonaStore
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis.operations import Operation, Result

SECONDS: Final = float(os.environ.get("JARVIS_CROWD_S", "4"))
STORIES: Final = int(os.environ.get("JARVIS_STORIES", "60"))
CROWD: Final = Path(__file__).parent / "persona_crowd.py"
FACTS: Final = ("owner_asked", "heard", "scheduled", "outside", "overlap", "told_empty")
OWN: Final = dict.fromkeys(FACTS, False) | {"owner_asked": True}
STYLE: Final = {"style": "a pirate"}
NAMED: Final = {"name": "Alex"}
needs_program = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")


@pytest.fixture(name="program")
def _program(tmp_path: Path) -> Iterator[ToolProgram]:
    relay = Relay(Nowhere(), tmp_path)
    yield relay.program
    relay.close()


class Scripted(ToolProgram):
    """A program that says what a test wants it to."""

    def __init__(self, *said: dict[str, Any] | Exception | None) -> None:
        super().__init__(Path("/nonexistent"))
        self._said = list(said)
        self.asked: list[dict[str, Any]] = []

    @override
    def call(self, name: str, args: dict[str, Any], **more: Any) -> dict[str, Any] | None:
        self.asked.append({"name": name, **args, "setting": more["setting"]})
        said = self._said.pop(0)
        if isinstance(said, Exception):
            raise said
        return said


def _tools(
    folder: Path, program: ToolProgram, *, person: str = "owner"
) -> list[tuple[Operation, dict[str, str], Path]]:
    """Return both operations with a change for each and its file."""
    style, settings = folder / "state/persona.json", folder / "config/config.toml"
    store = PersonaStore(style, program, person=person)
    details = OwnerDetails(settings, program=program, person=person, web=person == "user")
    return [(store.operation(), STYLE, style), (details.operation(), NAMED, settings)]


def _filled(folder: Path) -> None:
    style = {"version": 1, "style": "Short and dry.", "language": "fr"}
    settings = '[owner]\nname = "Sam"\nabout = "Works nights."\n'
    for file, text in (("state/persona.json", json.dumps(style)), ("config/config.toml", settings)):
        path = folder / file
        path.parent.mkdir(mode=0o700)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)


def _run(op: Operation, args: dict[str, str]) -> Result:
    with request_scope(foreign=False):
        return op.run(args)


# What Python makes of the program's answers.


def test_nothing_is_changed_when_the_program_does_not_take_a_call(tmp_path: Path) -> None:
    for op, args, file in _tools(tmp_path, Scripted(None, None)):
        with pytest.raises(OperationError, match="could not be saved"):
            _run(op, args)
        assert not file.exists()


@pytest.mark.parametrize("lost", [{}, TimeoutError()])
def test_a_change_without_an_answer_is_not_made_again(
    tmp_path: Path, lost: dict[str, Any] | Exception
) -> None:
    program = Scripted(lost, lost)
    for op, args, file in _tools(tmp_path, program):
        said = _run(op, args)
        assert said.uncertain
        assert not said.ok
        assert "may or may not have been" in said.text
        assert not file.exists()
    assert len(program.asked) == 2


@pytest.mark.parametrize(("person", "whose"), [("owner", "owner"), ("user", "account")])
def test_the_program_is_told_whose_they_are(tmp_path: Path, person: str, whose: str) -> None:
    program = Scripted(*[{"done": {"text": "Done.", "ok": True}}] * 2)
    files = []
    for op, args, file in _tools(tmp_path, program, person=person):
        _run(op, args)
        files.append({"file": str(file)})
    assert [asked["whose"] for asked in program.asked] == [whose, whose]
    assert [asked["setting"] for asked in program.asked] == files


def test_the_program_is_told_what_is_known_of_the_request(tmp_path: Path) -> None:
    program = Scripted(*[{"done": {"text": "Done.", "ok": True}}] * 2)
    op = OwnerDetails(tmp_path / "config.toml", program=program).operation()
    scopes = (
        (request_scope(foreign=False, pc_overlap=True), {"overlap": True}),
        (request_scope(foreign=True, said="x"), {"heard": True}),  # in the sandbox
    )
    for scope, known in scopes:
        with scope as request, handling(request.as_contained()):
            op.run(NAMED)
        assert program.asked[-1]["request"] == OWN | known


def test_what_the_program_changed_is_read_at_the_next_request(tmp_path: Path) -> None:
    """Also when the file is as long as before, and of the same moment."""
    path = tmp_path / "config.toml"
    path.write_text('[owner]\nname = "Ann"\n', encoding="utf-8")
    before = path.stat()

    class Writes(ToolProgram):
        @override
        def call(self, name: str, args: dict[str, Any], **_more: Any) -> dict[str, Any]:
            path.write_text('[owner]\nname = "Bob"\n', encoding="utf-8")
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            return {"done": {"text": "Saved.", "ok": True}}

    details = OwnerDetails(path, program=Writes(tmp_path / "missing"))
    assert details.details().name == "Ann"
    _run(details.operation(), {"name": "Bob"})
    assert details.details().name == "Bob"


def test_the_program_gets_the_words_of_a_request_only_for_a_language(tmp_path: Path) -> None:
    program = Scripted(*[{"done": {"text": "Done.", "ok": True}}] * 3)
    op = PersonaStore(tmp_path / "persona.json", program).operation()
    for args in ({"language": "fr"}, {"style": "x"}, {"style": "x", "language": ""}):
        with request_scope(foreign=False, words="private, and in French"):
            op.run(args)
    assert [asked["words"] for asked in program.asked] == ["private, and in French", "", ""]


# The program at work.


def _told(op: Operation, args: dict[str, Any], words: str) -> tuple[object, ...]:
    with request_scope(foreign=False, words=words):
        try:
            return (op.run(args),)
        except OperationError as exc:
            return type(exc), str(exc)


@needs_program
def test_the_program_refuses_for_itself(tmp_path: Path, program: ToolProgram) -> None:
    """Whatever Python says of the request."""
    _filled(tmp_path)
    before = {file: file.read_bytes() for _op, _args, file in _tools(tmp_path, program)}
    wrong: list[Any] = [None, {}, OWN | {"owner_asked": False}, OWN | {"scheduled": True}]
    wrong += [{name: OWN[name] for name in FACTS if name != left} for left in FACTS]
    wrong += [OWN | {name: value} for name in FACTS for value in (None, "no", 0)]
    for (op, change, file), request in itertools.product(_tools(tmp_path, program), wrong):
        for args in (change, dict.fromkeys(change, ""), {}):
            asked = {"args": args, "request": request, "whose": "owner"}
            said = program.call(op.name, asked, session="x", within=5, setting={"file": str(file)})
            assert said is not None
            assert said["failed"]["kind"] == "refused", (op.name, request)
            assert "only the owner's own request can change" in said["failed"]["text"]
    asked = {"args": STYLE, "request": OWN | {"overlap": True}, "whose": "owner"}
    setting = {"file": str(tmp_path / "state/persona.json")}
    said = program.call(persona.NAME, asked, session="x", within=5, setting=setting)
    assert said == {
        "failed": {
            "kind": "refused",
            "text": contract.MEMORY_TOOLS["persona"]["refused"]["overlap"],
        }
    }
    asked = {"args": {"language": "ja"}, "request": OWN, "whose": "owner"}  # without any words
    said = program.call(persona.NAME, asked, session="x", within=5, setting=setting)
    assert said is not None
    assert "do not name Japanese" in said["failed"]["text"]
    assert {file: file.read_bytes() for file in before} == before


@needs_program
def test_an_account_never_gets_the_owners_files(program: ToolProgram) -> None:
    """Also when a fault in Python names the owner's file for an account."""
    refused = contract.MEMORY_TOOLS["refused"]["not_theirs"]
    for state, settings in (
        (paths.xdg_state_home() / paths.HOST_APP, paths.xdg_config_home() / paths.HOST_APP),
        (
            paths.xdg_state_home() / paths.HOST_APP / "sandbox",
            paths.xdg_config_home() / paths.HOST_APP / "sandbox",
        ),
    ):
        ops = [
            PersonaStore(state / "persona.json", program, person="user").operation(),
            OwnerDetails(settings / "config.toml", program=program, person="user").operation(),
            OwnerDetails(settings / "config.toml", program=program, web=True).operation(),
        ]
        for op in ops:
            with pytest.raises(OperationRefusedError, match=re.escape(refused)):
                _run(op, STYLE if op.name == persona.NAME else NAMED)
        assert not (state / "persona.json").exists()
        assert not (settings / "config.toml").exists()
        assert _run(PersonaStore(state / "persona.json", program).operation(), STYLE).ok
        assert _run(OwnerDetails(settings / "config.toml", program=program).operation(), NAMED).ok


LOCKS: Final = [(0, "state/persona.json.lock", 2.0), (1, "config/.config.toml.lock", 5.0)]


@needs_program
@pytest.mark.parametrize(("which", "lock", "wait"), LOCKS)
def test_the_program_waits_for_another_and_gives_up_without_writing(
    tmp_path: Path, program: ToolProgram, which: int, lock: str, wait: float
) -> None:
    _filled(tmp_path)
    op, args, file = _tools(tmp_path, program)[which]
    before = file.read_bytes()
    with (tmp_path / lock).open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        start = time.monotonic()
        with pytest.raises(OperationError, match="could not be saved"):
            _run(op, args)
        assert wait * 0.9 < time.monotonic() - start < wait * 3
        assert file.read_bytes() == before
        threading.Timer(0.3, fcntl.flock, (held, fcntl.LOCK_UN)).start()
        assert _run(op, args).ok
    assert file.read_bytes() != before


@needs_program
@pytest.mark.parametrize(("which", "lock", "_wait"), LOCKS)
def test_a_change_whose_request_ended_is_not_made(
    tmp_path: Path, program: ToolProgram, which: int, lock: str, _wait: float
) -> None:
    _filled(tmp_path)
    op, args, file = _tools(tmp_path, program)[which]
    before = file.read_bytes()
    ended = threading.Event()
    with (
        (tmp_path / lock).open("w") as held,
        request_scope(foreign=False, cancelled=ended.is_set),
    ):
        fcntl.flock(held, fcntl.LOCK_EX)
        threading.Timer(0.2, ended.set).start()
        threading.Timer(0.5, fcntl.flock, (held, fcntl.LOCK_UN)).start()
        with pytest.raises(OperationStoppedError, match="not changed"):
            op.run(args)
    assert file.read_bytes() == before


@needs_program
def test_no_log_holds_a_word_of_them(
    tmp_path: Path, program: ToolProgram, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    word = "Quetzalcoatl"
    said: list[tuple[Callable[[], object], bytes | None]] = []
    (style, _args, style_file), (details, _named, settings) = _tools(tmp_path, program)
    for op, change, file, unusable in (
        (style, {"style": word}, style_file, f'{{"style": "{word}"'.encode()),
        (style, {"language": "ja"}, style_file, f'{{"style": "{word}", "version": 9}}'.encode()),
        (details, {"about": word}, settings, f'[owner]\nname = "{word}\\u0007"'.encode()),
        (details, {"name": f"{word}\a"}, settings, f"[owner]\nname = {word}".encode()),
    ):
        for text in (None, unusable):
            said.append((lambda op=op, change=change: _told(op, change, word), text))
            if text is not None:
                file.write_bytes(text)
                file.chmod(0o600)
            said[-1][0]()
    assert len(said) == 8
    assert caplog.records
    assert word not in caplog.text


CROWDS: Final = [("style", "language"), ("name", "pronouns", "birthday", "about", "unit")]


@needs_program
@pytest.mark.parametrize("more", [(), ("kill",)])
@pytest.mark.parametrize("crowd", CROWDS, ids=["style", "details"])
def test_nothing_is_lost_when_many_change_one_file_at_once(
    tmp_path: Path, crowd: tuple[str, ...], more: tuple[str, ...]
) -> None:
    """Each changes a part of its own and looks after every change that it is there."""
    settings = tmp_path / "config/config.toml"
    settings.parent.mkdir(mode=0o700)
    settings.write_text("# mine\n[format]\n# and this\n", encoding="utf-8")
    running = {
        field: subprocess.Popen([sys.executable, CROWD, tmp_path, field, str(SECONDS), *more])
        for field in crowd
    }
    for one in running.values():
        one.wait()
    assert [one.returncode for one in running.values()] == [0] * len(running)
    for field in crowd:
        did = json.loads((tmp_path / f"did-{field}").read_text(encoding="utf-8"))
        assert did["made"] >= 5, f"{field} had no turn"
        assert bool(did["unsure"]) <= bool(more)
    text = settings.read_text(encoding="utf-8")
    assert "# mine\n" in text
    assert "# and this\n" in text
