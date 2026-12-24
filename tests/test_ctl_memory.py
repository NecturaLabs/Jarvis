"""`jarvisctl memory` in Rust: on the same memories it says and leaves what Python does.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`.
"""

import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest
from ctl_cases import by_python
from recorded_answers import recorded

from jarvis import config, contract, paths
from jarvis.longterm.store import MemoryStore
from jarvis.secretfile import write_private

if TYPE_CHECKING:
    from collections.abc import Callable

    from recorded_answers import Recorded

__all__ = ["recorded"]

NAMED = os.environ.get("JARVIS_CTL_PROGRAM", "")
pytestmark = [
    pytest.mark.skipif(not NAMED, reason="needs the built program"),
    pytest.mark.usefixtures("host_namespace"),
]

ROOT = Path(__file__).resolve().parent.parent
DAY_S = 86_400.0
MEMORIES: list[tuple[str, list[str], bool, float]] = [  # words, topics, outside, days ago
    ("The dentist is Dr. Okafor on Mill Lane.", ["health", "teeth"], False, 90),
    ("The spare key is under the blue flowerpot.", [], True, 60.5),
    ("\u05d4\u05de\u05e4\u05ea\u05d7 \u05d4\u05e9\u05e0\u05d9.", ["\u05d1\u05d9\u05ea"], True, 41),
    ("The {bike} is red \U0001f6b2, not 100% blue.", ["cy{0}cling"], False, 31),
    ("The dentist's practice on Mill Lane closes at five.", [], False, 2),
]
CARD = "The card is 4111 1111 1111 1111."


@pytest.fixture
def environment(tmp_path: Path) -> Path:
    """The Python folder of a checkout with the sources of this one. Its Python ends with 7."""
    checkout = tmp_path / "checkout"
    python = checkout / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    for name in ("contracts", "host-rs", "cli-rs"):
        (checkout / name).symlink_to(ROOT / name)
    python.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    python.chmod(0o700)
    return checkout / ".venv"


@pytest.fixture(params=["folder", "link"])
def state(request: pytest.FixtureRequest, recorded: Recorded) -> Path:
    """The host's own state folder, with memories of several ages.

    Each test runs a second time with the user's state on another drive, which a link leads to.
    """
    config.save(config.Config())
    if request.param == "link":
        above = paths.state_dir().parent
        drive = above.with_name("another drive")
        if above.exists():
            above.rename(drive)
        else:
            drive.mkdir(parents=True)
        above.symlink_to(drive)
    for text, topics, outside, days in MEMORIES:
        at = time.time() - days * DAY_S
        told = datetime.fromtimestamp(at, UTC)
        recorded.hide(told.isoformat(timespec="seconds"), f"{days} days ago")
        for shown in (told, told.astimezone()):  # it can be another day here
            recorded.hide(f"{shown:%Y-%m-%d}", f"{days} days ago, shown")
        MemoryStore(paths.memory_file(), clock=lambda at=at: at).save(
            text, topics=topics, outside=outside, separate=True
        )
    return paths.state_dir()


class Left(NamedTuple):
    """What a call says and leaves, with the times of the call itself taken out."""

    out: str
    err: str
    code: int
    rows: list[Any]
    events: list[Any]
    files: list[str]


def _left(out: str, err: str, code: int, state: Path) -> Left:
    rows: list[Any] = []
    file = state / "memory.sqlite"
    if file.is_file() and file.read_bytes()[:6] == b"SQLite":
        db = sqlite3.connect(f"file:{file}?mode=ro", uri=True)
        now = time.time()
        rows = [
            (*row, round((now - saved) / DAY_S, 2))
            for saved, *row in db.execute(
                "SELECT saved, id, text, topics, outside, recalled, revision FROM memories"
            )
        ]
        db.close()
    log = state / "audit.jsonl"
    events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    for event in events:
        assert next(iter(event)) == "ts"
        assert event.pop("ts")
    files = sorted(str(path.relative_to(state)) for path in state.rglob("*"))
    files = [name for name in files if not name.endswith((".backup", "actions.lock"))]
    today = rf'("(?:changed|used)": ")(?:{time.strftime("%Y-%m-%dT", time.gmtime())}[^"]+)'
    return Left(re.sub(today, r"\1now", out), err, code, rows, events, files)


def _rust(environment: Path, words: list[str], typed: str, **env: str) -> tuple[str, str, int]:
    done = subprocess.run(
        [NAMED, "command", environment, "memory", *words],
        input=typed,
        capture_output=True,
        text=True,
        env=dict(os.environ) | env,
        check=False,
        timeout=20,
    )
    assert "panicked" not in done.stderr
    return done.stdout, done.stderr, done.returncode


def _python(state: Path, words: tuple[str, ...], typed: str) -> Left:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("sys.stdin", io.StringIO(typed))
        code, out, err = by_python("memory", *words)
    return _left(out, err, code, state)


@pytest.fixture
def same(environment: Path, state: Path, tmp_path: Path, recorded: Recorded) -> Callable[..., Left]:
    """Ask the program, and return what it does, which is what is kept of Python."""

    def ask(*words: str, typed: str = "") -> Left:
        def python() -> Left:
            before = tmp_path / "before"
            shutil.copytree(state, before, symlinks=True)
            left = _python(state, words, typed)
            shutil.rmtree(state)
            shutil.copytree(before, state, symlinks=True)
            shutil.rmtree(before)
            return left

        told = recorded.python(python)
        rust = _left(*_rust(environment, list(words), typed), state)
        assert recorded.plain(rust) == told, words
        return rust

    return ask


READS = [
    [],
    ["list"],
    ["--all"],
    ["list", "--all"],
    ["search", "dentist", "Okafor"],
    ["search", "DENTIST'S five"],
    ["search", "\u05d4\u05de\u05e4\u05ea\u05d7"],
    ["search", "the of and"],
    ["search", "nothing here"],
    ["search", ""],
    ["search"],
    ["search", "dentist", "--all"],
    ["--unused", "30"],
    ["--unused=1"],
    ["--unused", "3", "--unused", "40"],
    ["search", "dentist", "--unused", "0042"],
    ["--unused", "999999"],
    ["list", "dentist"],
    ["--topics", "x"],
    ["search", "x", "--topics", ""],
    ["list", "x", "--topics", "y"],
]


@pytest.mark.parametrize("agent", [(), ("--agent",)])
def test_the_memories_are_listed_and_found_as_in_python(
    same: Callable[..., Left], agent: tuple[str, ...]
) -> None:
    codes = [same(*words, *agent).code for words in READS]
    assert codes == [0] * 17 + [2] * 4
    if not agent:
        assert same().out.count("\n") == 1 + len(MEMORIES)


@pytest.mark.parametrize("many", [19, 20, 21, 201])
def test_a_long_list_is_cut_where_python_cuts_it(same: Callable[..., Left], many: int) -> None:
    store = MemoryStore(paths.memory_file())
    for number in range(many - len(MEMORIES)):
        store.save(f"Box {number} in the attic holds item {number * 37}.", separate=True)
    assert f"{min(many, 20)}" in same().out.splitlines()[0]
    for words in (["--all"], ["search", "attic"], ["search", "the", "box", "--agent"]):
        same(*words)


@pytest.mark.parametrize("agent", [(), ("--agent",)])
def test_memories_are_forgotten_as_in_python(
    same: Callable[..., Left], agent: tuple[str, ...]
) -> None:
    for words, typed, left in (
        (["1"], "y\n", 4),
        (["1"], " YES \n", 4),
        (["1", "3", "01", "5"], "y", 2),
        (["1"], "\n", 5),
        (["1"], "", 5),
        (["1"], "yes please\n", 5),
        (["1", "9", "8"], "y\n", 5),
        (["2", "1", "--yes"], "", 3),
        (["dentist"], "y\n", 5),
        (["1", "all"], "y\n", 5),
        ([], "y\n", 5),
        (["\u0661"], "y\n", 5),
        (["1", "--topics", "x"], "y\n", 5),
        (["1", "--all", "--unused", "3"], "y\n", 4),
    ):
        state = paths.state_dir()
        kept = state.with_name("kept")
        shutil.copytree(state, kept)
        done = same("forget", *words, *agent, typed=typed)
        asks = bool(agent) and "--yes" not in words
        assert len(done.rows) == (5 if asks else left), words
        assert len(done.events) == (len(done.rows) < 5)
        shutil.rmtree(state)
        kept.rename(state)


@pytest.mark.parametrize("agent", [(), ("--agent",)])
def test_memories_are_corrected_as_in_python(
    same: Callable[..., Left], agent: tuple[str, ...]
) -> None:
    for words, code in (
        (["1", "The dentist is", "Dr. Lindqvist."], 0),
        (["2", "The spare key is with the neighbour."], 0),
        (["3", "The key is gone."], 0),
        (["3", "The key is gone.", "--topics", "a, B ,,\u00a0c\u00a0"], 0),
        (["3", "The key is gone.", "--topics", ""], 0),
        (["1", MEMORIES[0][0], "--topics", "teeth"], 0),
        (["1", MEMORIES[0][0]], 0),
        (["1", MEMORIES[1][0]], 1),
        (["1", CARD], 1),
        (["1", "one\nline \x07 and more"], 0),
        (["1", "x" * 299], 0),
        (["1", "word " * 80], 2),
        (["1", "?!"], 2),
        (["1", "The dentist moved.", "--topics", "y" * 60], None),
        (["1", "The dentist moved.", "--topics", CARD], None),
        (["9", "Some new words."], 1),
        (["1"], 2),
        (["1", " \u00a0"], 2),
        (["one", "Some new words."], 2),
        ([], 2),
        (["1", "The dentist moved.", "--yes", "--all"], 0),
    ):
        state = paths.state_dir()
        kept = state.with_name("kept")
        shutil.copytree(state, kept)
        done = same("correct", *words, *agent)
        assert code in {None, done.code}, (words, done)
        assert len(done.events) == (done.code == 0)
        shutil.rmtree(state)
        kept.rename(state)


@pytest.mark.parametrize("agent", [(), ("--agent",)])
@pytest.mark.parametrize(
    ("words", "is_told"),
    [
        (["forget", "1", "2", "--yes"], True),
        (["correct", "1", "The dentist moved."], True),
        (["forget", "1", "9", "--yes"], False),
        (["correct", "1"], False),
        ([], False),
    ],
)
def test_settings_no_longer_read_are_named_when_a_change_needs_them(
    same: Callable[..., Left],
    words: list[str],
    is_told: bool,
    agent: tuple[str, ...],
) -> None:
    settings = "schema_version = 1\n[model]\nmax_tokens = 5\n"
    (paths.config_dir() / "config.toml").write_text(settings, encoding="utf-8")

    done = same(*words, *agent)

    note = "config: model.max_tokens is no longer read; remove it"
    assert (done.out + done.err).count(note) == is_told


def _open_to_others(file: Path) -> None:
    file.chmod(0o644)


def _a_link(file: Path) -> None:
    file.rename(file.with_name("elsewhere"))
    file.symlink_to("elsewhere")


def _damaged(file: Path) -> None:
    write_private(file, "no database " * 400)


def _newer(file: Path) -> None:
    db = sqlite3.connect(file)
    db.execute("PRAGMA user_version = 99")
    db.close()


def _absent(file: Path) -> None:
    file.unlink()


@pytest.mark.parametrize("harm", [_open_to_others, _a_link, _damaged, _newer, _absent])
def test_a_file_that_cannot_be_used_is_told_as_in_python(
    same: Callable[..., Left], harm: Callable[[Path], None]
) -> None:
    harm(paths.memory_file())
    for words in (
        [],
        ["--agent"],
        ["search", "dentist"],
        ["--unused", "3"],
        ["forget", "1", "--yes"],
        ["correct", "1", "New words."],
    ):
        assert same(*words).code == (0 if harm is _absent and "1" not in words else 1), words


@pytest.mark.parametrize("words", [[], ["forget", "1", "--yes"], ["correct", "1", "New words."]])
def test_a_file_that_stays_locked_is_told_as_in_python(
    environment: Path, state: Path, recorded: Recorded, words: list[str]
) -> None:
    """The other program may be Jarvis itself, in either language: SQLite's lock is one for both."""
    db = sqlite3.connect(state / "memory.sqlite", isolation_level=None)
    db.execute("BEGIN EXCLUSIVE")
    out, err, code = _rust(environment, words, "")
    recorded.same((code, out, err), lambda: by_python("memory", *words))
    db.execute("ROLLBACK")
    db.close()
    assert code == 1
    assert _rust(environment, words, "")[2] == 0  # and once it is free, it works


@pytest.mark.parametrize(
    "words",
    [
        ["forget", "99999999999999999999"],
        ["frobnicate"],
        ["--unused", "0"],
        ["--unused", "-3"],
        ["--unused", "soon"],
        ["--unused", "1_0"],
        ["--unused", "soon", "--unused", "3"],
        ["--unused"],
        ["correct", "1", "words", "--topics", "-x"],
    ],
)
def test_a_wrong_call_changes_nothing(environment: Path, state: Path, words: list[str]) -> None:
    before = (state / "memory.sqlite").read_bytes()
    out, err, code = _rust(environment, words, "y\n")
    assert (out, bool(err)) == ("", True)
    assert code == (1 if words[0] == "forget" else 2)
    assert (state / "memory.sqlite").read_bytes() == before


def test_settings_that_are_wrong_stop_a_change_before_it_begins(
    environment: Path, state: Path
) -> None:
    paths.config_file().write_text("[privacy]\nkeep_days = -4\n", encoding="utf-8")
    assert _rust(environment, ["forget", "1", "--yes"], "")[2] == 2
    assert _rust(environment, [], "")[2] == 0
    assert len(_left("", "", 0, state).rows) == 5


@pytest.mark.parametrize("change", ["corrected", "made anew", "open to others"])
def test_the_yes_is_for_what_was_shown(environment: Path, state: Path, change: str) -> None:
    file = state / "memory.sqlite"
    with subprocess.Popen(
        [NAMED, "command", environment, "memory", "forget", "1"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as asked:
        assert asked.stdout is not None
        shown = ""
        while not shown.endswith("[y/N] "):
            shown += asked.stdout.read(1)
        assert "Okafor" in shown  # the line comes before the question
        if change == "corrected":
            MemoryStore(file).save("The dentist is Dr. Lindqvist.", replaces=1)
        elif change == "made anew":
            file.unlink()
            MemoryStore(file).save("The dentist is Dr. Okafor on Mill Lane.", topics=["other"])
        else:
            file.chmod(0o644)
        _, err = asked.communicate("y\n", timeout=20)
    file.chmod(0o600)

    kind = "cannot_use" if change == "open to others" else "changed"
    said = contract.jarvisctl()["memory"]["said"][kind].split("{")[0]
    assert (asked.returncode, said in err) == (1, True)
    assert MemoryStore(file).get(1) is not None
    assert not (state / "audit.jsonl").exists()


def test_nothing_is_forgotten_when_the_memories_cannot_be_shown(
    environment: Path, state: Path
) -> None:
    with Path("/dev/full").open("w", encoding="utf-8") as full:
        done = subprocess.run(
            [NAMED, "command", environment, "memory", "forget", "1"],
            input="y\n",
            stdout=full,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=20,
        )
    assert done.returncode == 1
    assert len(_left("", "", 0, state).rows) == 5


def test_a_copy_that_stays_and_a_log_that_cannot_be_written_are_told(
    environment: Path, state: Path
) -> None:
    (state / "memory.sqlite.jarvis-before-first-change").mkdir()
    out, err, code = _rust(environment, ["forget", "1", "--yes"], "")
    assert "forgot [1]" in out
    assert "memory.sqlite.jarvis-before-first-change" in err
    assert code == 1

    (state / "memory.sqlite.jarvis-before-first-change").rmdir()
    (state / "audit.jsonl").unlink()
    (state / "audit.jsonl").mkdir()
    out, err, code = _rust(environment, ["forget", "2", "--yes", "--agent"], "")
    answer = json.loads(out)
    assert (code, err, answer["ok"]) == (1, "", False)
    assert "the change was made, but the audit log could not be written" in answer["errors"][0]
    out, err, code = _rust(environment, ["correct", "3", "The owner sails."], "")
    assert "The owner sails." in out
    assert "the audit log could not be written" in err
    assert code == 1


def test_the_sandbox_shows_its_own_memories(same: Callable[..., Left], state: Path) -> None:
    write_private(state / "profile", "sandbox\n")
    MemoryStore(paths.sandbox_state_dir() / "memory.sqlite").save("The sandbox is made of oak.")
    assert "made of oak" in same().out
    assert "Okafor" not in same("search", "dentist", "--agent").out
    assert len(same("forget", "1", "--yes").rows) == len(MEMORIES)
