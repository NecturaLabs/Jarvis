"""The style and the user's details, kept by Python and by the Rust program in the same files.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. The tools' own tests run with the program through `rust_persona_plugin`. See ADR 0084.
"""

import fcntl
import itertools
import json
import logging
import os
import random
import re
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final, override

import pytest
from persona_crowd import CountedDetails, CountedStore
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import config, contract, paths
from jarvis.config import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    handling,
    request_scope,
)
from jarvis.speechlang import LANGUAGES
from jarvis_host import owner, persona
from jarvis_host.owner import OwnerDetails
from jarvis_host.persona import PersonaStore
from jarvis_host.rustpersona import (
    RustOwnerDetails,
    RustPersonaStore,
    owner_details,
    persona_store,
)
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis.operations import Operation, Request, Result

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
    store = RustPersonaStore(style, program, person=person)
    details = RustOwnerDetails(program, settings, person=person, web=person == "user")
    return [(store.operation(), STYLE, style), (details.operation(), NAMED, settings)]


def _filled(folder: Path) -> None:
    PersonaStore(folder / "state/persona.json").save("Short and dry.", "fr")
    with request_scope(foreign=False):
        details = OwnerDetails(folder / "config/config.toml")
        assert details.operation().run({"name": "Sam", "about": "Works nights."}).ok


def _run(op: Operation, args: dict[str, str]) -> Result:
    with request_scope(foreign=False):
        return op.run(args)


# What Python makes of the program's answers.


def test_the_setting_chooses_who_does_it() -> None:
    python, chosen = ToolsConfig(memory="python"), ToolsConfig()
    assert type(persona_store(python)) is PersonaStore
    assert type(persona_store(chosen)) is RustPersonaStore
    assert type(owner_details(python)) is OwnerDetails
    assert type(owner_details(chosen)) is RustOwnerDetails


def test_python_does_what_the_program_does_not_take(tmp_path: Path) -> None:
    for program in (Scripted(None, None), ToolProgram(tmp_path / "missing")):
        for op, args, _file in _tools(tmp_path, program):
            assert _run(op, args).ok
    assert PersonaStore(tmp_path / "state/persona.json").style() == "a pirate"
    assert config.load(tmp_path / "config/config.toml").owner.name == "Alex"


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


def test_a_request_that_is_not_the_users_never_reaches_the_program(tmp_path: Path) -> None:
    program = Scripted()
    for op, args, _file in _tools(tmp_path, program):
        with pytest.raises(OperationRefusedError):
            op.run(args)  # no request at all
        for foreign in (True, False):  # heard in PC audio, or scheduled earlier
            scope = request_scope(foreign=foreign, scheduled=not foreign)
            with scope, pytest.raises(OperationRefusedError):
                op.run(args)
    assert not program.asked


@pytest.mark.parametrize(("person", "whose"), [("owner", "owner"), ("user", "account")])
def test_the_program_is_told_whose_they_are(tmp_path: Path, person: str, whose: str) -> None:
    program = Scripted(None, None)
    files = []
    for op, args, file in _tools(tmp_path, program, person=person):
        _run(op, args)
        files.append({"file": str(file)})
    assert [asked["whose"] for asked in program.asked] == [whose, whose]
    assert [asked["setting"] for asked in program.asked] == files


def test_the_program_is_told_what_is_known_of_the_request(tmp_path: Path) -> None:
    program = Scripted(None, None)
    op = RustOwnerDetails(program, tmp_path / "config.toml").operation()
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

    details = RustOwnerDetails(Writes(tmp_path / "missing"), path)
    assert details.details().name == "Ann"
    _run(details.operation(), {"name": "Bob"})
    assert details.details().name == "Bob"


def test_the_program_gets_the_words_of_a_request_only_for_a_language(tmp_path: Path) -> None:
    program = Scripted(None, None, None)
    op = RustPersonaStore(tmp_path / "persona.json", program).operation()
    for args in ({"language": "fr"}, {"style": "x"}, {"style": "x", "language": ""}):
        with request_scope(foreign=False, words="private, and in French"):
            op.run(args)
    assert [asked["words"] for asked in program.asked] == ["private, and in French", "", ""]


# The program at work.


def _told(op: Operation, args: dict[str, Any], request: Request) -> tuple[object, ...]:
    with handling(request):
        try:
            return (op.run(args),)
        except OperationError as exc:
            return type(exc), str(exc)


def _files(folder: Path) -> dict[str, object]:
    """Return what a folder holds, a settings file as what it says and its comments."""
    found: dict[str, object] = {}
    for path in sorted(folder.iterdir()):
        name = f"{re.sub(r'[.]bad-.*', '.bad', path.name)} {path.stat().st_mode:o}"
        # Python ends every line of a settings file it writes in one way. Rust keeps the user's.
        text = path.read_bytes().decode("utf-8", "backslashreplace").replace("\r\n", "\n")
        try:
            is_settings = path.name == "config.toml"
            found[name] = (
                (tomllib.loads(text), re.findall(r"(?m)^#.*|# \d$", text)) if is_settings else text
            )
        except tomllib.TOMLDecodeError:
            found[name] = text
    return found


LETTERS: Final = (*"ab. \"'\\{}\t\n\r\0\x7f\u00a0\u00ad\u200b\u2028\u202e_-9²", "é", "ß", "日", "#")
MORE_LETTERS: Final = ("e\u0301", "שלום", "\U0001f600", "\ue000", "\uffff", "\x1c", "\u3000", "'''")


def _text(chance: random.Random, longest: int) -> str:
    size = chance.choice((0, 1, 3, 12, longest - 1, longest))
    return "".join(chance.choice(LETTERS + MORE_LETTERS) for _ in range(size))[:longest]


def _words(chance: random.Random) -> str:
    """Return words that may name a language, whole or as part of a longer word."""
    names = [name for language in LANGUAGES.values() for name in language.called]
    names += [code.upper() for code in LANGUAGES] + [*LANGUAGES]
    said = [_text(chance, 4)]
    for _ in range(chance.randint(0, 3)):
        name = chance.choice(names)
        name = chance.choice((name, name.upper(), name.lower(), name[:-1]))
        said += [chance.choice(("", " ")), name, chance.choice(("", " ")), _text(chance, 4)]
    return "".join(said)


def _style_file(chance: random.Random) -> bytes | None:
    """Return a file to begin with: mostly one Jarvis wrote, or one that somebody edited."""
    odd: tuple[Any, ...] = (None, 5, "x", [], {}, True, "fr ", "EN", " \n", "y" * 310)
    state: Any = {
        "style": _text(chance, 300),
        "language": chance.choice([*LANGUAGES]),
        "version": 1,
    }
    if chance.random() < 0.5:
        state["heard"] = chance.choice((True, True, False, 1, "yes", None))
    match chance.randint(0, 12):
        case 0:
            return None
        case 1:
            state = chance.choice(odd)
        case 2:
            state["version"] = chance.choice((0, 2, -1, 1.0, "1", True, None, 10**30))
        case 3:
            del state["version"]
        case 4:
            return chance.choice((b"", b"{", b"\xff{}", b"\xef\xbb\xbf{}", b'{"style": "x"} x'))
        case 5 | 6:
            state[chance.choice(("style", "language"))] = chance.choice(odd)
        case _:
            pass
    return json.dumps(state, ensure_ascii=chance.random() < 0.5).encode()


def _settings_file(chance: random.Random) -> bytes | None:
    """Return a settings file to begin with, as somebody may have written it."""
    if chance.random() < 0.1:
        return chance.choice((None, b"", b"not = [valid", b"\xff", b"schema_version = 99\n"))
    lines = ["# mine 1"]
    if chance.random() < 0.8:
        lines.append(f"schema_version = {config.SCHEMA_VERSION} # 1")
    given = [
        f"{field} = {json.dumps(value)}{chance.choice(('', ' # 2'))}"
        for field, value in (
            ("name", "Sam"),
            ("about", "Works # nights."),
            ("pronouns", chance.choice(("she/her", "she/her", "x" * 31))),
        )
        if chance.random() < 0.5
    ]
    match chance.randint(0, 2):
        case 0:  # not as `owner.name = …`: of two such keys tomlkit cannot take out both at once
            lines.append(f"owner = {{{', '.join(one.removesuffix(' # 2') for one in given)}}} # 3")
        case 1:
            lines += ["", "[owner]", "# mine 2", *given]
        case _:
            pass
    more = ["", "[weather] # 4", "# mine 3", 'temperature_unit = "fahrenheit" # 5']
    more += ["", "[apps.programs.Mine]", "# mine 4", 'command = ["x"]'] * (chance.random() < 0.2)
    end = chance.choice(("\n", "\n", "\r\n"))
    return (end.join([*lines, *(more if chance.random() < 0.8 else [])]) + end).encode()


def _asked(chance: random.Random) -> Any:  # ruff: ignore[any-type] - what a request must have here
    return SimpleNamespace(
        owner_asked=chance.random() < 0.95,
        foreign=chance.random() < 0.3,
        scheduled=chance.random() < 0.05,
        pc_overlap=chance.random() < 0.05,
        asked_words=_words(chance),
        outside=set(),
        told=set(),
        cancelled=lambda: False,
    )


def _story(
    folders: list[Path],
    *,
    name: str,
    start: bytes | None,
    ops: list[Operation],
    steps: list[dict[str, str]],
    chance: random.Random,
) -> None:
    for folder in folders:
        folder.mkdir(mode=0o700)
        if start is not None:
            (folder / name).write_bytes(start)
            (folder / name).chmod(0o600)
    for step, args in enumerate(steps):
        request = _asked(chance)
        one, other = (_told(op, dict(args), request) for op in ops)
        about = f"{folders[0].name}, step {step}: {args} {request} {start!r}"
        assert one == other, about
        assert _files(folders[0]) == _files(folders[1]), about


@needs_program
def test_both_keep_the_same_style_whatever_comes(tmp_path: Path, program: ToolProgram) -> None:
    """Python and the program each go through the same random stories, on a file of its own."""
    answered = 0
    for seed in range(STORIES):
        chance = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - so that it can be repeated
        folders = [tmp_path / f"{side}-{seed}" for side in ("python", "rust")]
        rust = CountedStore(folders[1] / "persona.json", program)
        ops = [PersonaStore(folders[0] / "persona.json").operation(), rust.operation()]
        steps = []
        for _ in range(12):
            args = {"style": _text(chance, 300)} if chance.random() < 0.6 else {}
            if chance.random() < 0.6:
                args["language"] = chance.choice(("", *LANGUAGES))
            steps.append(args)
        start = _style_file(chance)
        _story(folders, name="persona.json", start=start, ops=ops, steps=steps, chance=chance)
        answered += rust.answered
    assert answered > STORIES * 5  # the rest was not the user's own request


@needs_program
def test_both_keep_the_same_details_whatever_comes(tmp_path: Path, program: ToolProgram) -> None:
    answered = 0
    for seed in range(STORIES):
        chance = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - so that it can be repeated
        folders = [tmp_path / f"{side}-{seed}" for side in ("python", "rust")]
        rust = CountedDetails(program, folders[1] / "config.toml")
        ops = [OwnerDetails(folders[0] / "config.toml").operation(), rust.operation()]
        steps = []
        for _ in range(6):
            args = {
                field: chance.choice(("", "Ann", "12 March", _text(chance, limit)))
                for field, limit in owner.FIELDS.items()
                if chance.random() < 0.4
            }
            steps.append(args)
        start = _settings_file(chance)
        _story(folders, name="config.toml", start=start, ops=ops, steps=steps, chance=chance)
        answered += rust.answered
    assert answered > STORIES * 3


@needs_program
def test_the_program_refuses_for_itself(tmp_path: Path, program: ToolProgram) -> None:
    """Python looks first. A fault there leaves the program's own look."""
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
            RustPersonaStore(state / "persona.json", program, person="user").operation(),
            RustOwnerDetails(program, settings / "config.toml", person="user").operation(),
            RustOwnerDetails(program, settings / "config.toml", web=True).operation(),
        ]
        for op in ops:
            with pytest.raises(OperationRefusedError, match=re.escape(refused)):
                _run(op, STYLE if op.name == persona.NAME else NAMED)
        assert not (state / "persona.json").exists()
        assert not (settings / "config.toml").exists()
        assert _run(RustPersonaStore(state / "persona.json", program).operation(), STYLE).ok
        assert _run(RustOwnerDetails(program, settings / "config.toml").operation(), NAMED).ok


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
            said.append((lambda op=op, change=change: _told(op, change, _own(word)), text))
            if text is not None:
                file.write_bytes(text)
                file.chmod(0o600)
            said[-1][0]()
    assert len(said) == 8
    assert caplog.records
    assert word not in caplog.text


def _own(words: str) -> Any:  # ruff: ignore[any-type] - what a request must have here
    asked = _asked(random.Random(0))  # ruff: ignore[suspicious-non-cryptographic-random-usage] - replaced below
    vars(asked).update(owner_asked=True, foreign=False, scheduled=False, pc_overlap=False)
    asked.asked_words = words
    return asked


CROWDS: Final = [
    {"style": "python", "language": "rust"},
    {"style": "rust", "language": "python"},
    {"name": "python", "pronouns": "rust", "birthday": "rust", "about": "python", "unit": "python"},
]


@needs_program
@pytest.mark.parametrize("more", [(), ("kill",)])
@pytest.mark.parametrize("crowd", CROWDS, ids=["style in Python", "style in Rust", "details"])
def test_nothing_is_lost_when_both_change_one_file_at_once(
    tmp_path: Path, crowd: dict[str, str], more: tuple[str, ...]
) -> None:
    """Each changes a part of its own and looks after every change that it is there."""
    settings = tmp_path / "config/config.toml"
    settings.parent.mkdir(mode=0o700)
    settings.write_text("# mine\n[format]\n# and this\n", encoding="utf-8")
    running = {
        field: subprocess.Popen([sys.executable, CROWD, side, tmp_path, field, str(SECONDS), *more])
        for field, side in crowd.items()
    }
    for one in running.values():
        one.wait()
    assert [one.returncode for one in running.values()] == [0] * len(running)
    for field, side in crowd.items():
        did = json.loads((tmp_path / f"did-{field}").read_text(encoding="utf-8"))
        assert did["made"] >= 5, f"{field} had no turn"
        assert side == "python" or did["answered"] >= 5, f"{field} went on in Python"
        assert bool(did["unsure"]) <= bool(more)
    text = settings.read_text(encoding="utf-8")
    assert "# mine\n" in text
    assert "# and this\n" in text
