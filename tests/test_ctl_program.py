"""The program behind `jarvisctl`: what it answers, and that Python does the rest in its process.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import pty
import random
import re
import resource
import shutil
import signal
import socket
import subprocess
import termios
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast, override
from zipfile import ZipFile

import pytest
from ctl_cases import (
    NAMED,
    OLD_SETTINGS,
    PAGES,
    ROOT,
    STATUS,
    ask_program,
    environment,
    forget_typing,
    keep_file,
    pytestmark,
    same_answer,
    same_refusal,
    state,
    tree_of,
    units,
    voice_service,
)
from python_commands import by_name
from recorded_answers import recorded
from strata_key import make_remote_key

from jarvis import __version__, config, contract, paths
from jarvis.secretfile import write_private, write_private_json
from jarvis_host import modes, services
from jarvis_host.pc.hearing import save_authority

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from ctl_cases import Units
    from recorded_answers import Recorded


@pytest.mark.parametrize("width", [20, 33, 47, 64, 80, 200])
def test_every_help_page_is_the_one_python_writes(
    environment: Path, recorded: Recorded, width: int
) -> None:
    (environment / "bin" / "python").unlink()  # so that it cannot be asked
    for page in PAGES:
        same_answer(environment, recorded, *page, "--help", COLUMNS=str(width))


__all__ = ["environment", "pytestmark", "recorded", "state", "units"]


def test_the_script_takes_this_program_for_the_one_it_starts(tmp_path: Path) -> None:
    """It goes by the line the program says of itself."""
    checkout = tmp_path / "checkout"
    said = subprocess.run([NAMED, "--version"], capture_output=True, check=True, timeout=20).stdout
    script = ROOT / "packages" / "jarvis-host" / "scripts" / "jarvisctl"
    for name, text in {
        ".venv/bin/jarvisctl": script.read_text(encoding="utf-8"),
        "host-rs/target/release/jarvis-ctl": f"#!/bin/sh\necho '{said.decode().strip()}'\n",
    }.items():
        path = checkout / name
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o700)

    done = subprocess.run(
        [checkout / ".venv/bin/jarvisctl", "logs"],
        capture_output=True,
        env={},
        check=True,  # without the program there is no Python here either
        timeout=20,
    )

    assert done.stdout == said


def _given_to_python(environment: Path, *words: str) -> tuple[str, dict[str, object]]:
    """Return the command and the arguments that Python is started with for a line."""
    done = ask_program(environment, *words)
    started = done.stdout.partition("-P -m jarvis_host.cli ")[2]
    command, _, given = started.partition(" ")
    assert done.returncode == 7
    return command, json.loads(given)


@pytest.mark.parametrize(
    ("words", "given"),
    [
        (["say", "two words", "--wav", "a b"], {"text": "two words", "wav": "a b"}),
        (
            ["say", "--wav=a", "--text-file", "-", "--speed", " 2 ", "--force", "--voice", "x y"],
            {"text_file": "-", "wav": "a", "speed": 2.0, "force": True, "voice": "x y"},
        ),
        (["say", "\u05e9\n'\"", "--wav", "a", "--timings", "b"], {"wav": "a", "timings": "b"}),
        (["speech-test", "record", "--count", "3", "--mus"], {"count": 3, "music": True}),
        (["speech-test", "compare", "a", "b c"], {"scores": ["a", "b c"]}),
        (["speech-test", "score", "--no-hint", "--out", "o"], {"no_hint": True, "out": "o"}),
        (["speech-test", "score", "--engine", "e", "--model", "m", "--dir", "d"], {"dir": "d"}),
    ],
)
def test_python_gets_every_argument_by_its_name(
    environment: Path, words: list[str], given: dict[str, object]
) -> None:
    """So nothing but this program reads a line; Python has no parser of its own."""
    if words[0] == "speech-test":
        given |= {"action": words[1]}
    if "--engine" in words:
        given |= {"engine": "e", "model": "m"}
    if "--timings" in words:
        given |= {"text": words[1]}

    command, got = _given_to_python(environment, *words)

    assert (command, got) == (words[0], by_name(words[0], given) | {"agent": False})
    assert {type(value) for value in got.values()} >= {bool}


def test_python_speaks_for_an_agent(environment: Path) -> None:
    for words in (["--agent"], []):
        done = subprocess.run(
            [NAMED, "command", environment, "say", "a", "--wav", "b", *words],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
            env=os.environ | {"JARVIS_AGENT_FORMAT": "" if words else "1"},
        )
        assert json.loads(done.stdout.partition(".cli say ")[2])["agent"] is True


def test_help_and_the_version_need_no_python(environment: Path) -> None:
    (environment / "bin" / "python").unlink()

    assert ask_program(environment, "--version").stdout == f"jarvisctl {__version__}\n"
    listed = ask_program(environment, "help").stdout
    assert listed == ask_program(environment, "-h").stdout
    assert "Everyday" in listed


@pytest.mark.parametrize(
    "words",
    [
        # What units, editors and other programs start: it ends as Python, and stays one process.
        ["run"],
        ["speech"],
        ["-p", ""],
        ["-p", "two words"],
    ],
)
def test_python_takes_over_what_is_still_its_own(
    environment: Path, tmp_path: Path, words: list[str]
) -> None:
    with subprocess.Popen(
        [NAMED, "command", environment, *words], stdout=subprocess.PIPE, text=True, cwd=tmp_path
    ) as started:
        said, _ = started.communicate(timeout=20)

    line = f"{started.pid} {tmp_path} {' '.join(['-P -m jarvis_host.cli', *words])}\n"
    assert (said, started.returncode) == (line, 7)  # the same process, and Python's exit code


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "words",
    [
        ["pause", "--json"],
        ["pause", "--json", "--agent"],
        ["pause", "now"],
        ["statu"],
        ["speed", "9"],
        ["wake", "on", "hey_jarvis"],
        ["statu", "--help"],
        ["webchat", "nothing", "--help"],
        ["--agent", "nothing", "--help"],
        ["help", "me"],
        ["unload", "now"],
        ["logs", "--follow", "--limit", "x", "--agent"],
        ["logs", "--since", "soon"],
        ["logs", "--level", "bad"],
        ["logs", "--files", "more"],
        ["logs", "--files=yes"],
        ["logs", "--limit"],
        ["archive"],
        ["archive", "a.zip", "b.zip"],
        ["archive", "-", "x"],
        ["forget"],
        ["forget", "--everything", "now"],
    ],
)
def test_a_line_that_is_wrong_is_refused_for_the_same_reason(
    environment: Path, recorded: Recorded, words: list[str]
) -> None:
    assert same_refusal(environment, recorded, *words).returncode == 2


def test_words_that_are_no_text_are_refused(environment: Path) -> None:
    done = ask_program(environment, b"\xff", "--help")

    assert (done.stdout, done.returncode) == ("", 2)
    assert "not valid UTF-8" in done.stderr


def test_a_version_that_is_not_certain_is_not_told(environment: Path) -> None:
    lib = environment / "lib" / "python3.14" / "site-packages"
    (lib / "jarvis-0.0.1.dist-info").mkdir()

    done = ask_program(environment, "--version")

    assert (done.stdout, done.returncode) == ("", 1)
    assert "uv sync --locked" in done.stderr


def test_a_program_of_other_sources_says_how_to_repair_it(environment: Path) -> None:
    host = environment.parent / "host-rs"
    host.unlink()
    host.mkdir()

    for words in (["--help"], ["--version"], ["status"], ["no such"], ["--agent", "logs", "-h"]):
        done = ask_program(environment, *words)
        said = done.stderr or done.stdout
        assert done.returncode == 127, words
        assert f"bash '{environment.parent}/install.sh' --programs" in said, words
    # A service of the voice goes on.
    assert ask_program(environment, "run").returncode == 7
    # What is given by name could have other names there.
    assert ask_program(environment, "say", "a", "--wav", "b").returncode == 127


def test_without_any_python_the_reason_is_said(environment: Path) -> None:
    (environment / "bin" / "python").unlink()

    done = ask_program(environment, "run")  # one that Python always answers

    assert done.returncode == 127
    assert "cannot be started" in done.stderr


NOW = datetime.now().astimezone()
RECORDS: list[dict[str, object]] = [
    {"ts": NOW - timedelta(minutes=3), "level": "INFO", "logger": "jarvis.a", "msg": "second"},
    {"ts": NOW - timedelta(minutes=9), "level": "DEBUG", "event": "a.b", "msg": "first", "n": 1.0},
    {
        "ts": NOW - timedelta(hours=5),
        "level": "ERROR",
        "logger": "jarvis.b",
        "msg": "broke\x1b[31m here\x07",
        "process": "run",
        "request": "r12",
        "channel": "voice",
        "source": "mic",
        "account": "me",
        "exc": "Traceback\n  File x\nValueError: no",
        "found": {"it's": [None, True, "\u05e9\n"], "at": 1e16},
    },
    {"ts": NOW - timedelta(days=2), "level": "WARNING", "msg": "", "process": "web", "e": ""},
]


@pytest.fixture
def logs(state: Path, recorded: Recorded) -> Path:
    """Log files with four records, one line cut short and files that are no logs."""
    today = state / "logs" / str(NOW.date())  # soon after midnight all four are of days before
    today.mkdir(parents=True)
    (today / "run-1.jsonl").touch()
    for record in RECORDS:
        at = record["ts"]
        assert isinstance(at, datetime)
        recorded.hide_time(at, f"when {record['msg'] or 'nothing'} was said".splitlines()[0])
        folder = state / "logs" / str(at.date())
        folder.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            record | {"ts": at.isoformat(timespec="milliseconds")}, ensure_ascii=False
        )
        with (folder / f"{record.get('process', 'run')}-1.jsonl").open("a", encoding="utf-8") as to:
            to.write(f'{line}\n{{"ts": "cut\n[1]\n')
        (folder / "notes.txt").write_text(f"{line}\n", encoding="utf-8")
    return state / "logs"


@pytest.mark.parametrize(
    ("words", "count"),
    [
        (["--files"], 4),
        (["--since", "2h"], 2),
        (["--since=1D", "--level", "info"], 2),
        (["--level", "error"], 1),
        (["--request", "r1"], 1),
        (["--request", "r2"], 0),
        (["--account", "me", "--program", "run"], 1),
        (["--program", "web"], 1),
        (["--limit", "3"], 3),
        (["--limit", "0", "--limit=1"], 1),
    ],
)
def test_the_log_files_are_read_and_shown_as_python_does(
    environment: Path,
    logs: Path,
    recorded: Recorded,
    words: list[str],
    count: int,
) -> None:
    assert logs.is_dir()

    same_answer(environment, recorded, "logs", *words)
    told = same_answer(environment, recorded, "logs", *words, "--agent").stdout

    assert json.loads(told)["count"] == count
    assert (
        same_answer(environment, recorded, "logs", *words, JARVIS_AGENT_FORMAT=" On ").stdout
        == told
    )


def test_the_days_of_the_log_folders_are_the_users_own(
    environment: Path,
    state: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
) -> None:
    """Counted in UTC, the first day would be the next one and its folder left out."""
    now = datetime.now(UTC)
    hours = (now.hour - 6) % 24 or 24
    at = (now - timedelta(hours=hours) + timedelta(minutes=5)).astimezone(
        timezone(timedelta(hours=-12))
    )
    folder = state / "logs" / str(at.date())
    folder.mkdir(parents=True)
    recorded.hide_time(at, "early")
    line = json.dumps({"ts": at.isoformat(), "level": "INFO", "msg": "early"})
    (folder / "run-1.jsonl").write_text(f"{line}\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "Etc/GMT+12")
        time.tzset()
        try:
            assert (
                "early" in same_answer(environment, recorded, "logs", "--since", f"{hours}h").stdout
            )
        finally:
            patch.undo()
            time.tzset()


@pytest.mark.parametrize(
    "line",
    [
        '{"ts": "2026-02-30T10:00:00Z", "level": "INFO", "msg": 1}',  # no such day
        '{"ts": "2026-02-20T10:00:00Z", "level": "INFO", "msg": NaN}',
        '{"ts": "2026-02-20T10:00:00Z", "level": "INFO", "msg": 12345678901234567890123}',
    ],
)
def test_an_unusual_log_line_is_shown_as_python_shows_it(
    environment: Path, logs: Path, recorded: Recorded, line: str
) -> None:
    (logs / str(NOW.date()) / "run-2.jsonl").write_text(f"{line}\n", encoding="utf-8")

    assert same_answer(environment, recorded, "logs", "--files").returncode == 0


def test_half_a_letter_in_a_log_is_marked(environment: Path, logs: Path) -> None:
    line = '{"ts": "2026-02-20T10:00:00Z", "level": "INFO", "msg": "a\\ud800b"}\n'
    (logs / str(NOW.date()) / "run-2.jsonl").write_text(line, encoding="utf-8")

    done = ask_program(environment, "logs", "--files")

    assert "?: a\ufffdb" in done.stdout
    assert done.returncode == 0


@pytest.mark.parametrize("words", [["--limit", "-1"], ["--file"]])
def test_the_logs_are_asked_for_in_other_ways(
    environment: Path, logs: Path, recorded: Recorded, words: list[str]
) -> None:
    assert logs.is_dir()

    assert same_answer(environment, recorded, "logs", *words).returncode == 0


def test_logs_without_a_journal_say_so(environment: Path, logs: Path) -> None:
    assert logs.is_dir()

    done = ask_program(environment, "logs")

    assert (done.stdout, done.returncode) == ("", 1)
    assert done.stderr.startswith("jarvis: could not read the journal: ")


UNIT = {"_SYSTEMD_USER_UNIT": services.JARVIS_UNIT, "PRIORITY": "6"}
SECOND = 1_782_907_200_000_000
JOURNAL: list[dict[str, object]] = [
    UNIT | {"MESSAGE": "WARNING jarvis_host.voice: Capture ended\n\tDetail\x07", "x": 1},
    UNIT | {"MESSAGE": "  a line below it"},
    UNIT | {"MESSAGE": 'INFO httpx: HTTP Request: GET http://h/v1/models "HTTP/1.1 200 OK"'},
    UNIT | {"MESSAGE": "Traceback (most recent call last):", "__REALTIME_TIMESTAMP": "later"},
    UNIT | {"MESSAGE": [104, 105, 255], "PRIORITY": "3"},
    {"_SYSTEMD_USER_UNIT": services.STRATA_UNIT, "MESSAGE": "[strata] ready\r\nand warm"},
    {"_SYSTEMD_USER_UNIT": "init.scope", "USER_UNIT": services.SPEECH_UNIT, "MESSAGE": "Started"},
    {"MESSAGE": "  "},
]


def _journal(place: Callable[..., Path], entries: str, *then: str) -> None:
    """Put a stand-in for `journalctl` on the test's search path: it says what it was asked."""
    kept = paths.state_dir() / "entries"
    kept.write_text(entries, encoding="utf-8")
    asked = paths.state_dir() / "asked"
    said = f'echo "$$" "$@" > "{asked}"\ncat "{kept}"\n'
    place("journalctl", script=said + "\n".join(then))


def _watched(environment: Path, *words: str, terminal: bool) -> tuple[str, int]:
    """What the program says until its journal ends, on a terminal or into a pipe."""
    ours, theirs = pty.openpty() if terminal else os.pipe()
    if terminal:
        mode = termios.tcgetattr(theirs)
        mode[1] &= ~termios.OPOST  # line ends stay as they are written
        termios.tcsetattr(theirs, termios.TCSANOW, mode)
    with subprocess.Popen([NAMED, "command", environment, *words], stdout=theirs) as started:
        os.close(theirs)
        said = b""
        with contextlib.suppress(OSError):  # a terminal whose program ended
            while piece := os.read(ours, 1 << 16):
                said += piece
        os.close(ours)
    return said.decode(), started.returncode


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    ("terminal", "env", "coloured"),
    [
        (True, {}, True),
        (False, {}, False),
        (True, {"NO_COLOR": "1"}, False),
        (True, {"TERM": "dumb"}, False),
    ],
)
def test_a_check_has_its_colour_on_a_terminal_alone(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    terminal: bool,
    env: dict[str, str],
    coloured: bool,
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    said, _ = _watched(environment, "doctor", "--no-service", "--quick", terminal=terminal)

    assert ("\x1b[1;31mFAIL\x1b[0m " in said, "\x1b" in said) == (coloured, coloured)
    assert "FAIL config" in said.replace("\x1b[1;31m", "").replace("\x1b[0m", "")


def _hide_the_journals_times(recorded: Recorded) -> None:
    """They are shown in the time of the PC."""
    for second in (SECOND // 1_000_000, SECOND // 1_000_000 + 1):
        shown = datetime.fromtimestamp(second, UTC).astimezone()
        recorded.hide(shown.strftime("%Y-%m-%d %H:%M:%S"), "then")


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "settings",
    [
        "",
        '[strata]\nmode = "remote"\nurl = "http://127.0.0.1:9000"\n',
        '[strata]\nmode = "backend"\n',
    ],
)
@pytest.mark.parametrize("terminal", [False, True])
def test_the_journal_is_asked_for_and_shown_as_python_does(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_program: Callable[..., Path],
    settings: str,
    recorded: Recorded,
    *,
    terminal: bool,
) -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(settings, encoding="utf-8")
    entries = [{"__REALTIME_TIMESTAMP": str(SECOND + at)} | e for at, e in enumerate(JOURNAL)]
    _journal(
        stub_program,
        "".join(json.dumps(entry) + "\n" for entry in entries) + "no entry\n",
        "exit 3",
    )
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    asked = paths.state_dir() / "asked"

    _hide_the_journals_times(recorded)

    said, code = _watched(environment, "logs", terminal=terminal)
    recorded.same((said, code))
    words = asked.read_text(encoding="utf-8").split()[1:]
    recorded.same(words)
    assert ("\x1b[" in said) is terminal
    assert code == 3
    assert "200 OK" not in said


@contextlib.contextmanager
def _following(environment: Path, *words: str) -> Generator[subprocess.Popen[str]]:
    with subprocess.Popen(
        [NAMED, "command", environment, "logs", *words],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as started:
        try:
            yield started
        finally:
            started.kill()


def _gone(process: int) -> bool:
    try:
        os.kill(process, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("ends", ["interrupt", "closed pipe"])
def test_whoever_watches_the_journal_can_leave_it(
    environment: Path, stub_program: Callable[..., Path], ends: str
) -> None:
    """It ends with 0 then, and leaves no `journalctl` behind."""
    line = json.dumps(UNIT | {"MESSAGE": "here"})
    says = f"n=0\nwhile [ $n -lt 600 ]; do n=$((n + 1)); sleep 0.05; echo '{line}'; done"
    _journal(stub_program, line + "\n", says)  # for half a minute at most

    with _following(environment) as started:
        assert started.stdout is not None
        assert "here" in started.stdout.readline()
        reader = int((paths.state_dir() / "asked").read_text(encoding="utf-8").split()[0])
        if ends == "interrupt":
            started.send_signal(signal.SIGINT)
        else:
            started.stdout.close()

        assert started.wait(10) == 0
        assert started.stderr is not None
        assert not started.stderr.read()
    until = time.monotonic() + 10
    while not _gone(reader) and time.monotonic() < until:
        time.sleep(0.02)
    assert _gone(reader)


def test_new_log_records_are_shown_as_they_are_written(environment: Path, logs: Path) -> None:
    file = logs / str(NOW.date()) / "run-1.jsonl"
    at = NOW.isoformat(timespec="milliseconds")

    with _following(environment, "--follow", "--level", "info") as started:
        assert started.stdout is not None
        first = [started.stdout.readline() for _ in range(6)]
        assert "second" in first[-1]
        with file.open("a", encoding="utf-8") as to:
            to.write(f'{{"ts": "{at}", "level": "DEBUG", "msg": "not asked for"}}\n')
            to.write(f'{{"ts": "{at}", "level": "INFO", "msg": "ne')
            to.flush()
            time.sleep(0.6)  # longer than from one look to the next
            to.write('w", "took": NaN, "said": "\\ud800\\ud83d\\ude00"}\n')

        shown = started.stdout.readline()

        # What only Python takes for JSON is shown too: nothing can be left to it any more.
        assert shown == f"{at[:10]} {at[11:19]} INFO ?: new (took=nan said=\ufffd\U0001f600)\n"
        started.send_signal(signal.SIGINT)
        assert started.wait(10) == 0


def test_no_new_log_record_is_lost_for_what_only_python_takes_for_json(
    environment: Path, logs: Path, recorded: Recorded
) -> None:
    """Nothing can be left to Python any more, so each is shown as Python would show it."""
    start_of = f'{{"ts": "{NOW.isoformat(timespec="milliseconds")}", "level": "INFO", "msg": '
    lines = [
        start_of + rest
        for rest in (
            '"loss: NaN now"}',
            '"rows [NaN]"}',
            '"text \\\\ud83d in words"}',
            '"id 12345678901234567890123"}',
            '"said: NaN, \\"Infinity\\"", "took": NaN, "most": [-Infinity, {"NaN": Infinity}]}',
            '"\\\\\\ud83d \\ud83d\\ude00", "n": 18446744073709551616, "m": -9223372036854775809}',
            '1e999, "x": [-1e999, 123456789012345678901.5, -0, 1E+2, "1e999"]}',
            '"last"}',
        )
    ]

    with _following(environment, "--follow", "--level", "info") as started:
        assert started.stdout is not None
        while "second" not in started.stdout.readline():
            pass
        with (logs / str(NOW.date()) / "run-1.jsonl").open("a", encoding="utf-8") as to:
            to.write("".join(f"{line}\n" for line in lines))

        shown = [started.stdout.readline()]
        while shown[-1] and not shown[-1].endswith(": last\n"):
            shown.append(started.stdout.readline())

        recorded.hide_time(NOW, "now")
        recorded.same(shown)


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "changed",
    [
        {},
        {"state": "model loading"},
        {"model": "unreachable"},
        {"model": "missing"},
        {"profile": "sandbox"},  # the service is still to move
        {"profile": None, "exit": 5},
    ],
)
def test_a_running_service_says_the_same_through_both(
    environment: Path, recorded: Recorded, changed: dict[str, object]
) -> None:
    with voice_service(json.dumps(STATUS | changed).encode() + b"\n"):
        said = same_answer(environment, recorded, "status").stdout
        assert said.startswith("jarvis: ")
        assert (
            json.loads(same_answer(environment, recorded, "status", "--json").stdout)["running"]
            is True
        )
        assert '"\u05e9 ' in same_answer(environment, recorded, "--agent", "status").stdout


def _nobody_serves_the_model(mode: str = "") -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    with socket.create_server(("127.0.0.1", 0)) as once:
        port = once.getsockname()[1]  # no one listens there any more
    settings = f"[strata]\nport = {port}\n{mode}"
    (paths.config_dir() / "config.toml").write_text(settings, encoding="utf-8")


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "reply",
    [b"", b"no\n", b"[]\n", b'{"ok": false, "error": "busy"}\n'],
)
def test_a_service_that_answers_otherwise_is_told_of(
    environment: Path, recorded: Recorded, reply: bytes
) -> None:
    _nobody_serves_the_model()
    with voice_service(reply):
        same_answer(environment, recorded, "status")
        same_answer(environment, recorded, "status", "--json")


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "settings", ['[strata]\nmode = "remote"\n', "[strata\n", "[chat]\nno_such_key = 1\n"]
)
def test_settings_that_are_wrong_end_the_status(environment: Path, settings: str) -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(settings, encoding="utf-8")

    with voice_service(json.dumps(STATUS).encode() + b"\n"):
        done = ask_program(environment, "status")

    assert (done.stdout, done.returncode) == ("", 2)
    assert done.stderr.startswith("jarvis: ")


@pytest.mark.usefixtures("state", "units")
@pytest.mark.parametrize("mode", ["remote", "backend"])
@pytest.mark.parametrize("words", [["status"], ["status", "--json"], [], ["model"], ["unload"]])
def test_a_model_server_of_others_is_told_of(
    environment: Path, recorded: Recorded, mode: str, words: list[str]
) -> None:
    """There is no key for it, so nobody is asked anything."""
    url = 'url = "https://127.0.0.1:1"\n' if mode == "remote" else ""
    _nobody_serves_the_model(f'mode = "{mode}"\n{url}')

    said = same_answer(environment, recorded, *words).stdout

    assert ("key missing for this endpoint" in said) is (words != ["unload"])


@pytest.mark.usefixtures("state")
def test_a_service_that_answers_slowly_is_waited_for(environment: Path) -> None:
    with voice_service(json.dumps(STATUS).encode() + b"\n", pause=0.01):
        done = ask_program(environment, "status")

    assert (done.returncode, done.stdout.startswith("jarvis: idle, ")) == (0, True)


class _ModelServer(ThreadingHTTPServer):
    """A model server as far as `status` asks it: answers by path, and who asked."""

    def __init__(self, answers: dict[str, object]) -> None:
        super().__init__(("127.0.0.1", 0), _Answers)
        self.answers = answers
        self.asked: list[tuple[str, str | None]] = []


class _Answers(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        server = cast("_ModelServer", self.server)
        server.asked.append((self.path, self.headers.get("Authorization")))
        answer = server.answers.get(self.path)
        if isinstance(answer, bytes):
            self.wfile.write(answer)
            self.close_connection = True
            return
        body = json.dumps(answer).encode()
        self.send_response(404 if answer is None else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.path += f" {self.headers['Content-Type']} {body}"
        self.do_GET()

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Say nothing."""


@pytest.fixture
def model_server(state: Path) -> Generator[_ModelServer]:
    """The server the settings name, with its key and a model file that is there."""
    model = state / "model.gguf"
    model.touch()
    run = {"exe": "component:strata-x", "args": ["--native", str(model)]}
    (state / "run.json").write_text(json.dumps(run), encoding="utf-8")
    write_private(state / "strata.env", "# the key\nSTRATA_API_KEY='a-key'\n")
    listed = {"data": [{"id": "m", "status": {"value": "loaded"}}]}
    with _ModelServer({"/v1/models": listed}) as server:
        paths.config_dir().mkdir(parents=True, exist_ok=True)
        (paths.config_dir() / "config.toml").write_text(
            f'[strata]\nport = {server.server_port}\nrun_config = "{state / "run.json"}"\n',
            encoding="utf-8",
        )
        serving = threading.Thread(target=server.serve_forever, args=(0.01,))
        serving.start()
        try:
            yield server
        finally:
            server.shutdown()
            serving.join()


@pytest.mark.parametrize(
    ("listed", "ends"),
    [
        ({"data": [{"status": {"value": "loaded"}}]}, ("loaded", 0)),
        ({"data": []}, ("unloaded", 0)),
        ({"data": [{"id": "m"}]}, ("server unreachable", 1)),
        (None, ("server unreachable", 1)),
    ],
)
def test_without_the_service_the_model_servers_state_is_told(
    environment: Path,
    model_server: _ModelServer,
    recorded: Recorded,
    listed: object,
    ends: tuple[str, int],
) -> None:
    model_server.answers["/v1/models"] = listed

    done = same_answer(environment, recorded, "status")

    said = f"jarvis: not running, model: {ends[0]}, profile: live\n"
    assert (done.stdout, done.returncode) == (said, ends[1])
    assert same_answer(environment, recorded, "status", "--json").returncode == 0
    assert same_answer(environment, recorded, "status", "--agent").returncode == 0
    assert model_server.asked == [("/v1/models", "Bearer a-key")] * 3


def test_the_doctor_asks_the_model_server_for_its_state_and_for_nothing_else(
    environment: Path, model_server: _ModelServer
) -> None:
    """A health check never makes a token, and a model that is not loaded stays so."""

    def told() -> str:
        said = ask_program(environment, "doctor", "--quick").stdout
        [line] = [line for line in said.splitlines()[:-1] if "Strata server (" in line]
        return line.partition("  -> ")[0]

    assert told() == "ok   Strata server (loaded)"
    model_server.answers["/v1/models"] = {"data": []}
    assert told() == "ok   Strata server (unloaded)"
    model_server.answers["/v1/models"] = None
    assert told() == "FAIL Strata server (unreachable)"
    assert {path for path, _ in model_server.asked} == {"/v1/models"}
    assert "a-key" not in ask_program(environment, "doctor", "--quick").stdout


@pytest.mark.parametrize("mode", ["remote", "backend"])
def test_a_model_server_of_others_is_asked_with_its_own_key(
    environment: Path,
    model_server: _ModelServer,
    stub_program: Callable[..., Path],
    mode: Literal["remote", "backend"],
) -> None:
    """Its name and how long it took are told, on a remote client and on the backend itself."""
    stub_program("systemctl", script="echo inactive")
    port = model_server.server_port
    where = f'url = "http://127.0.0.1:{port}"' if mode == "remote" else f"port = {port}"
    settings = paths.config_dir() / "config.toml"
    settings.write_text(f'[strata]\nmode = "{mode}"\n{where}\n', encoding="utf-8")
    write_private(paths.backend_strata_key_file(), "STRATA_API_KEY=its-key\n")
    make_remote_key(config.load(), "its-key")
    listed = {"id": "flash", "status": {"value": "loaded"}, "context_length": 8192}
    model_server.answers["/v1/models"] = {"data": [listed]}

    status = json.loads(ask_program(environment, "status", "--agent").stdout)
    doctor = ask_program(environment, "doctor", "--quick", "--agent").stdout
    said = ask_program(environment, "doctor", "--quick").stdout

    told = {name: status[name] for name in ("ok", "model", "model_name", "model_reachable")}
    assert told == {"ok": True, "model": "loaded", "model_name": "flash", "model_reachable": True}
    assert status["model_latency_ms"] >= 0
    [line] = [line for line in said.splitlines() if "flash" in line]
    assert re.fullmatch(
        r"ok   (remote model server|Strata backend) .*flash \(loaded, \d+ ms\)", line
    )
    assert ("Spotify" in said, "wake word" in said) == (mode == "remote",) * 2
    assert (json.loads(doctor)["command"], len(doctor.splitlines())) == ("doctor", 1)
    assert "its-key" not in said + doctor
    assert model_server.asked == [("/v1/models", "Bearer its-key")] * 3


@pytest.mark.usefixtures("state")
def test_a_service_that_runs_and_does_not_answer_is_not_said_to_be_stopped(
    environment: Path, stub_program: Callable[..., Path]
) -> None:
    """It may still wait for a model server on another computer, which is off."""
    stub_program("systemctl", script="echo active")
    _nobody_serves_the_model('mode = "remote"\nurl = "http://127.0.0.1:1"\n')
    make_remote_key(config.load(), "its-key")

    shown = json.loads(ask_program(environment, "status", "--json").stdout)

    assert (shown["running"], shown["model_reachable"]) == (True, False)


def test_a_model_file_that_is_gone_is_told(
    environment: Path, model_server: _ModelServer, state: Path, recorded: Recorded
) -> None:
    model_server.answers.clear()
    (state / "model.gguf").unlink()

    assert "is its drive mounted?" in same_answer(environment, recorded, "status").stdout


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        ({"ok": True}, 0),
        (b"HTTP/1.1 204 No Content\r\n\r\n", 0),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nno", 0),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n{", 1),
        (b"HTTP/1.1 409 Conflict\r\nContent-Length: 0\r\n\r\n", 1),
        (b"HTTP/1.1 302 Found\r\nLocation: /v1/models\r\nContent-Length: 0\r\n\r\n", 1),
        (b"no HTTP", 1),
        (b"", 1),
        (None, 1),
    ],
)
def test_the_model_is_unloaded_by_one_request(
    environment: Path,
    model_server: _ModelServer,
    recorded: Recorded,
    answer: object,
    *,
    code: int,
) -> None:
    asked = "/v1/unload application/json {}"
    model_server.answers[asked] = answer

    got = ask_program(environment, "unload")

    assert model_server.asked == [(asked, "Bearer a-key")]
    assert got.returncode == code
    assert same_answer(environment, recorded, "unload").stdout == got.stdout
    assert same_answer(environment, recorded, "unload", "--agent").returncode == code
    assert model_server.asked == [(asked, "Bearer a-key")] * 3


@pytest.mark.usefixtures("state")
def test_a_model_that_cannot_be_asked_is_not_unloaded(
    environment: Path, recorded: Recorded
) -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    settings = paths.config_dir() / "config.toml"
    with socket.create_server(("127.0.0.1", 0)) as once:
        port = once.getsockname()[1]  # no one listens there any more
    settings.write_text(f"[strata]\nport = {port}\n", encoding="utf-8")

    assert (
        "could not unload" in same_answer(environment, recorded, "unload").stdout
    )  # there is no key
    write_private(paths.strata_key_file(), "STRATA_API_KEY=a-key\n")
    assert same_answer(environment, recorded, "unload").returncode == 1
    settings.write_text(
        '[strata]\nmode = "remote"\nurl = "https://127.0.0.1:1"\n', encoding="utf-8"
    )
    assert "on the backend" in same_answer(environment, recorded, "unload").stdout


def test_no_request_is_sent_without_a_key(
    environment: Path, model_server: _ModelServer, state: Path, recorded: Recorded
) -> None:
    (state / "strata.env").unlink()

    assert "unreachable" in same_answer(environment, recorded, "status", "--performance").stdout
    assert not model_server.asked


@pytest.mark.parametrize("wrong", ["open to others", "a link", "blank", "ends in a space"])
def test_a_key_that_is_not_as_written_is_never_sent(
    environment: Path, model_server: _ModelServer, state: Path, wrong: str
) -> None:
    keys = state / "strata.env"
    if wrong == "open to others":
        keys.chmod(0o644)
    elif wrong == "a link":
        keys.rename(state / "elsewhere")
        keys.symlink_to(state / "elsewhere")
    else:
        write_private(keys, f'STRATA_API_KEY="{"  " if wrong == "blank" else "a-key "}"\n')

    done = ask_program(environment, "status")

    assert ("model: server unreachable" in done.stdout, done.returncode) == (True, 1)
    assert not model_server.asked


LOADED = b'{"data": [{"status": {"value": "loaded"}}]}'


@pytest.mark.parametrize(
    "answer",
    [
        b"HTTP/1.1 200 OK\r\n\r\n" + LOADED + b" " * (9 << 20),
        b"HTTP/1.1 200 OK\r\n" + b"X: y\r\n" * 150 + b"\r\n" + LOADED,
        b"HTTP/2.0 200 OK\r\n\r\n" + LOADED,
        b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n" + LOADED,
        b"HTTP/1.1 200 OK\r\n\r\nno JSON",
    ],
    ids=["long", "many headers", "another HTTP", "cut short", "no JSON"],
)
def test_an_unusual_answer_of_the_model_server_is_none(
    environment: Path, model_server: _ModelServer, answer: bytes
) -> None:
    model_server.answers["/v1/models"] = answer

    done = ask_program(environment, "status")

    assert ("model: server unreachable" in done.stdout, done.returncode) == (True, 1)


def test_the_key_goes_to_the_model_server_alone(
    environment: Path, model_server: _ModelServer, recorded: Recorded
) -> None:
    """No redirect is followed and no proxy is used."""
    model_server.answers["/elsewhere"] = json.loads(LOADED)
    with _ModelServer({}) as other:
        proxy = f"http://127.0.0.1:{other.server_port}"
        serving = threading.Thread(target=other.serve_forever, args=(0.01,))
        serving.start()
        proxies = dict.fromkeys(("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"), proxy)
        assert "loaded" in same_answer(environment, recorded, "status", **proxies).stdout
        for place in ("/elsewhere", f"{proxy}/elsewhere"):
            model_server.answers["/v1/models"] = (
                f"HTTP/1.1 302 Found\r\nLocation: {place}\r\nContent-Length: 0\r\n\r\n"
            ).encode()
            assert "unreachable" in same_answer(environment, recorded, "status").stdout
        other.shutdown()
        serving.join()

    assert not other.asked
    assert model_server.asked == [("/v1/models", "Bearer a-key")] * 3


@pytest.mark.parametrize("path", ["//v1", "/a//v1"])
def test_an_address_with_two_slashes_in_a_row_is_asked_as_python_asks_it(
    environment: Path,
    model_server: _ModelServer,
    recorded: Recorded,
    path: str,
) -> None:
    (paths.config_dir() / "config.toml").write_text(
        f'[model]\nbase_url = "http://127.0.0.1:{model_server.server_port}{path}"\n',
        encoding="utf-8",
    )

    same_answer(environment, recorded, "status")


@pytest.mark.parametrize("odd", ["9223372036854775809", "-0"])
def test_an_odd_number_is_shown_as_python_shows_it(
    environment: Path, model_server: _ModelServer, recorded: Recorded, odd: str
) -> None:
    metrics = f'{{"engine": {{"max_context": {odd}}}}}'
    model_server.answers["/metrics"] = b"HTTP/1.1 200 OK\r\n\r\n" + metrics.encode()

    same_answer(environment, recorded, "status", "--performance")


@pytest.mark.parametrize(
    "metrics",
    [
        {
            "engine": {"max_context": 131072, "drafting": "mtp"},
            "hardware": {"ram_used": 98_765_432_109, "gpu_mem_used": 1_310_720},
            "requests": [
                {
                    "first_engine_token_s": 0.123456,
                    "prompt_ms": 1234567.891,
                    "prompt_tokens": 3,
                    "reused": 2,
                    "output_tokens": 0.125,
                    "decode_ms": 1000,
                    "drafts_accepted": 5,
                    "drafts_offered": 4,
                }
            ],
        },
        {"engine": {"drafting": "other", "max_context": True}, "requests": [5, {"reused": -1}]},
        [],
        None,
    ],
)
def test_the_last_requests_measurements_are_told(
    environment: Path,
    model_server: _ModelServer,
    recorded: Recorded,
    metrics: object,
) -> None:
    model_server.answers["/metrics"] = metrics

    said = same_answer(environment, recorded, "status", "--performance").stdout

    assert said.startswith("Strata context ")
    assert said.endswith("jarvis: not running, model: loaded, profile: live\n")
    told = same_answer(environment, recorded, "status", "--performance", "--json").stdout
    assert len(json.loads(told)["performance"]) == 11
    with voice_service(json.dumps(STATUS).encode() + b"\n"):
        assert same_answer(environment, recorded, "status", "--performance").stdout.count("\n") == 4


@pytest.mark.usefixtures("model_server")
def test_a_service_with_too_many_waiting_counts_as_none(
    environment: Path, recorded: Recorded
) -> None:
    """Python does not wait for room either."""
    paths.runtime_dir().mkdir(parents=True, exist_ok=True)
    place = str(paths.runtime_dir() / "control.sock")
    with socket.socket(socket.AF_UNIX) as door, contextlib.ExitStack() as waiting:
        door.bind(place)
        door.listen(0)
        for _ in range(3):
            one = waiting.enter_context(socket.socket(socket.AF_UNIX))
            one.setblocking(False)
            with contextlib.suppress(BlockingIOError):
                one.connect(place)

        assert "not running, model: loaded" in same_answer(environment, recorded, "status").stdout


@pytest.mark.parametrize(
    ("voice", "server", "first"),
    [
        ("inactive", "inactive", "jarvis: stopped   model server: stopped"),
        ("active", "active", "jarvis: running   model server: running   model: loaded"),
        ("activating", "failed", "jarvis: starting   model server: failed"),
        ("{server}", "inactive", "jarvis: {server}   model server: stopped"),
    ],
)
def test_without_a_command_what_runs_is_told(
    environment: Path,
    model_server: _ModelServer,
    units: Units,
    recorded: Recorded,
    *,
    voice: str,
    server: str,
    first: str,
) -> None:
    units(voice, server)

    lines = same_answer(environment, recorded).stdout.splitlines()

    assert lines[:3] == [
        first,
        "pc audio: off",
        "Spotify login: run jarvisctl spotify-login",
    ]
    assert len(lines) == (4 if voice == "active" else 5)
    assert len(model_server.asked) == (server == "active")


@pytest.mark.parametrize("listed", [None, {}, {"data": [{"status": {"value": ""}}]}])
def test_a_model_server_that_tells_no_state_leaves_it_out(
    environment: Path,
    model_server: _ModelServer,
    units: Units,
    recorded: Recorded,
    listed: object,
) -> None:
    units("inactive", "active")
    model_server.answers["/v1/models"] = listed

    first = same_answer(environment, recorded).stdout.splitlines()[0]

    assert first == "jarvis: stopped   model server: running"


@pytest.mark.usefixtures("model_server")
@pytest.mark.parametrize("terminal", [False, True])
def test_on_a_terminal_the_live_log_follows(
    environment: Path,
    units: Units,
    stub_program: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
    *,
    terminal: bool,
) -> None:
    units("active", "active")
    _journal(stub_program, json.dumps(UNIT | {"MESSAGE": "here"}) + "\n", "exit 3")
    monkeypatch.setenv("TERM", "xterm")

    said = _watched(environment, terminal=terminal)

    recorded.same(said)
    assert said[1] == (3 if terminal else 0)
    assert ("live log" in said[0], "here" in said[0]) == (terminal, terminal)


@pytest.mark.parametrize("listens", ["false", "true"])
@pytest.mark.parametrize("apps", [[], ["discord"], [" Zoom ", "discord", "zoom"], ["Ä-Ruf"]])
@pytest.mark.parametrize("given", [None, "for these", "for others", "taken back"])
def test_what_is_heard_on_the_pc_is_told(
    environment: Path,
    state: Path,
    units: Units,
    recorded: Recorded,
    *,
    listens: str,
    apps: list[str],
    given: str | None,
) -> None:
    units("inactive", "inactive")
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(
        f"[audio]\nlisten_to_pc = {listens}\npc_audio_apps = {json.dumps(apps)}\n",
        encoding="utf-8",
    )
    if given:
        heard = config.load().audio
        if given == "for others":
            heard = heard.model_copy(update={"pc_audio_apps": ("other",)})
        save_authority(heard, state / "pc-audio-authority.json", granted=given != "taken back")

    line = same_answer(environment, recorded).stdout.splitlines()[1]

    assert ("authority on" in line) is (given == "for these")
    assert line.startswith("pc audio: on (") is (listens == "true")


@pytest.mark.parametrize(
    ("days", "said"),
    [
        (0.5, "Spotify login (182 days left)"),
        (168.5, "Spotify login (14 days left; renew soon with `jarvisctl spotify-login`)"),
        (167.5, "Spotify login (15 days left)"),
        (182.5, "Spotify login expired: run jarvisctl spotify-login"),
        (900, "Spotify login expired: run jarvisctl spotify-login"),
        (None, "Spotify login (expiry unknown: logged in before Jarvis kept the date)"),
    ],
)
def test_how_long_the_spotify_login_lasts_is_told(
    environment: Path,
    state: Path,
    units: Units,
    recorded: Recorded,
    *,
    days: float | None,
    said: str,
) -> None:
    units("inactive", "inactive")
    login: dict[str, object] = {"access_token": "a", "refresh_token": "b", "expires_at": 1}
    if days is not None:
        login["authorized_at"] = time.time() - days * 86400
    write_private_json(state / "spotify-token.json", login)

    shown = same_answer(environment, recorded).stdout

    assert shown.splitlines()[2] == said


@pytest.mark.parametrize("token", ["access_token", "refresh_token"])
@pytest.mark.parametrize("held", [None, "", 1])
def test_a_spotify_login_without_one_of_its_tokens_lasts_nobody_knows_how_long(
    environment: Path, state: Path, units: Units, token: str, held: object
) -> None:
    """The doctor says the same. Its first use has the user log in again."""
    units("inactive", "inactive")
    login: dict[str, object] = {"access_token": "a", "refresh_token": "b", "expires_at": 1}
    write_private_json(state / "spotify-token.json", login)
    assert ask_program(environment).returncode == 0

    login[token] = held
    write_private_json(state / "spotify-token.json", login)

    done = ask_program(environment)

    assert ("Spotify login (expiry unknown" in done.stdout, done.returncode) == (True, 0)


@pytest.mark.parametrize("name", ["pc-audio-authority.json", "spotify-token.json"])
@pytest.mark.parametrize("holds", ["", "[]", '{"version": 2}', "open to others", "a link"])
def test_a_private_file_that_is_not_as_written_gives_nothing(
    environment: Path, state: Path, units: Units, name: str, holds: str
) -> None:
    units("inactive", "inactive")
    assert ask_program(environment).returncode == 0
    write_private(state / name, holds)
    if holds == "open to others":
        write_private(state / name, "{}")
        (state / name).chmod(0o640)
    elif holds == "a link":
        (state / name).rename(state / "elsewhere")
        (state / name).symlink_to(state / "elsewhere")

    done = ask_program(environment)

    assert ("authority on" in done.stdout, done.returncode) == (False, 0)


@pytest.mark.usefixtures("state")
def test_a_systemd_that_does_not_answer_is_told_of(environment: Path, units: Units) -> None:
    units("", "inactive")

    done = ask_program(environment)

    assert (done.stdout.splitlines()[0], done.returncode) == (
        "jarvis: unknown   model server: stopped",
        0,
    )


@pytest.mark.parametrize(
    ("settings", "said"),
    [
        ("", "LiveKit hey_jarvis, yo_jarvis (threshold 0.5)"),
        (
            """wake_words = ["yo_jarvis", "b"]
wake_threshold = 0.25
[audio.wake_thresholds]
b = 0.7
off_one = 0.9
""",
            "LiveKit yo_jarvis, b (threshold 0.25; b 0.7)",
        ),
        ('wake_engine = "azure"\n', "Azure keyword model (not set)"),
        (
            'wake_engine = "azure"\nazure_keyword_model = "/a b/{model}.table"\n',
            "Azure keyword model /a b/{model}.table",
        ),
    ],
)
def test_the_wake_words_and_their_models_are_told(
    environment: Path,
    state: Path,
    recorded: Recorded,
    settings: str,
    said: str,
) -> None:
    del state
    _set_audio(settings)
    models = config.load().data_dir / "wake"
    models.mkdir(parents=True)
    for name in ("yo_jarvis.onnx", "off_one.onnx", "Not-One.onnx", ".onnx", "a.txt"):
        (models / name).touch()
    (models / "folder.onnx").mkdir()

    lines = same_answer(environment, recorded, "wake").stdout.splitlines()

    assert lines[0] == f"wake word: {said}"
    assert "folder" not in " ".join(lines[1:])
    assert any(line.startswith("  off off_one") for line in lines)
    told = json.loads(same_answer(environment, recorded, "wake", "--agent").stdout)
    assert (told["output"], told["errors"]) == (lines, [])


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("command", ["speed", "pc-audio", "wake"])
def test_a_setting_is_shown_and_not_changed(
    environment: Path, recorded: Recorded, command: str
) -> None:
    _set_audio("speech_speed = 1\nlisten_to_pc = true\n")
    before = (paths.config_dir() / "config.toml").read_bytes()

    assert same_answer(environment, recorded, command).returncode == 0
    assert json.loads(same_answer(environment, recorded, "--agent", command).stdout)["ok"] is True

    assert (paths.config_dir() / "config.toml").read_bytes() == before
    (paths.config_dir() / "config.toml").write_text("[audio]\nspeech_speed = 9\n")
    done = ask_program(environment, command)
    assert (done.returncode, done.stderr.startswith("jarvis: ")) == (2, True)


@pytest.mark.usefixtures("state")
def test_an_app_name_that_breaks_a_line_is_told_to_an_agent_in_two(
    environment: Path, recorded: Recorded
) -> None:
    _set_audio('listen_to_pc = true\npc_audio_apps = ["a\u2028b"]\n')

    assert "a\u2028b" in same_answer(environment, recorded, "pc-audio").stdout
    told = json.loads(same_answer(environment, recorded, "pc-audio", "--agent").stdout)
    assert [line[-1] for line in told["output"]] == ["a", ")"]


@contextlib.contextmanager
def _acting(reply: bytes | None) -> Generator[list[bytes]]:
    """The voice service: notes each line it is sent, then answers, or hangs up with `None`."""
    paths.runtime_dir().mkdir(parents=True, exist_ok=True)
    place = paths.runtime_dir() / "control.sock"
    asked: list[bytes] = []
    with socket.socket(socket.AF_UNIX) as door:
        door.bind(str(place))
        door.listen()

        def serve() -> None:
            with contextlib.suppress(OSError):
                while True:
                    asking, _ = door.accept()
                    with asking, contextlib.suppress(BrokenPipeError):
                        if reply is None:
                            asked.append(asking.recv(5))  # what is left unread cuts the line
                            continue
                        asked.append(asking.recv(4096))
                        asking.sendall(reply)

        threading.Thread(target=serve, daemon=True).start()
        try:
            yield asked
        finally:
            door.shutdown(socket.SHUT_RDWR)
            place.unlink()


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "words",
    [
        [],
        *(
            [*words, *agent]
            for words in (["speed"], ["wake"], ["pc-audio"], ["status"])
            for agent in ([], ["--agent"])
        ),
        ["status", "--json"],
    ],
)
def test_settings_no_longer_read_are_named_and_the_program_goes_on(
    environment: Path,
    units: Units,
    recorded: Recorded,
    words: list[str],
) -> None:
    """The stand-in for Python would end with 7, so who answered is seen, too."""
    units("inactive", "inactive")
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(OLD_SETTINGS, encoding="utf-8")

    with voice_service(json.dumps(STATUS).encode() + b"\n"):
        got = ask_program(environment, *words)
        recorded.same((got.returncode, got.stdout, got.stderr))

    names = ["model.max_tokens", "chat.resume"]
    notes = [f"config: {name} is no longer read; remove it" for name in names]
    if "--agent" in words:
        assert (json.loads(got.stdout)["errors"], got.stderr) == (notes, "")
    else:
        assert got.stderr.splitlines() == notes


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("words", [[], ["status"], ["speed"], ["wake", "--agent"], ["logs"]])
@pytest.mark.parametrize("fault", ["no_such_key = 1\n", "[strata]\nmode = 5\n", "[chat\n"])
def test_settings_that_are_wrong_are_said_before_those_no_longer_read(
    environment: Path, units: Units, words: list[str], fault: str
) -> None:
    units("inactive", "inactive")
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(OLD_SETTINGS + fault, encoding="utf-8")

    done = ask_program(environment, *words)

    said = done.stdout if "--agent" in words else done.stderr
    assert (done.returncode, "config: " in said) == (2, False)
    assert "jarvis: " in said


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("words", [[], ["status"]])
def test_settings_no_longer_read_are_named_once_with_a_far_model_server(
    environment: Path, units: Units, words: list[str]
) -> None:
    units("inactive", "inactive")
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    settings = OLD_SETTINGS + '[strata]\nmode = "remote"\nurl = "https://127.0.0.1:1"\n'
    (paths.config_dir() / "config.toml").write_text(settings, encoding="utf-8")
    assert config.load().strata.mode == "remote"

    done = ask_program(environment, *words)

    lines = done.stderr.splitlines()
    assert done.returncode == 1  # there is no key for the server
    assert lines
    assert all(line.startswith("config: ") for line in lines)
    assert len(set(lines)) == len(lines)


def test_settings_no_longer_read_are_named_when_the_model_is_unloaded(
    environment: Path, model_server: _ModelServer
) -> None:
    settings = paths.config_dir() / "config.toml"
    settings.write_text(OLD_SETTINGS + settings.read_text(encoding="utf-8"), encoding="utf-8")
    model_server.answers["/v1/unload application/json {}"] = {"ok": True}

    done, told = ask_program(environment, "unload"), ask_program(environment, "unload", "--agent")

    notes = done.stderr.splitlines()
    assert [note.split()[1] for note in notes] == ["model.max_tokens", "chat.resume"]
    assert (json.loads(told.stdout)["errors"], told.stderr) == (notes, "")
    assert len(model_server.asked) == 2


@pytest.mark.usefixtures("state")
def test_settings_no_longer_read_are_named_before_the_journal(
    environment: Path, stub_program: Callable[..., Path]
) -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(OLD_SETTINGS, encoding="utf-8")
    _journal(stub_program, json.dumps(UNIT | {"MESSAGE": "here"}) + "\n")

    done = ask_program(environment, "logs")

    assert (done.returncode, done.stderr.count("is no longer read")) == (0, 2)
    assert done.stdout.endswith("here\n")


@pytest.mark.usefixtures("state")
def test_settings_no_longer_read_are_left_to_python_with_logs_that_have_no_journal(
    environment: Path,
) -> None:
    keep_file(paths.config_dir() / "config.toml", OLD_SETTINGS)

    done = ask_program(environment, "logs")

    *notes, why = done.stderr.splitlines()
    assert done.returncode == 1
    assert notes
    assert all(note.startswith("config: ") for note in notes)
    assert "journal" in why


@pytest.mark.usefixtures("state")
def test_settings_no_longer_read_are_named_once_before_the_live_log(
    environment: Path,
    units: Units,
    stub_program: Callable[..., Path],
    capfd: pytest.CaptureFixture[str],
) -> None:
    units("active", "inactive")
    keep_file(paths.config_dir() / "config.toml", OLD_SETTINGS)
    _journal(stub_program, json.dumps(UNIT | {"MESSAGE": "here"}) + "\n")

    said, code = _watched(environment, terminal=True)

    assert (code, "live log" in said, "here" in said) == (0, True, True)
    notes = capfd.readouterr().err.splitlines()
    assert [note.split()[1] for note in notes] == ["model.max_tokens", "chat.resume"]


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("wanted", ["1", "no"])
def test_settings_no_longer_read_are_named_where_the_variable_says(
    environment: Path, wanted: str
) -> None:
    keep_file(paths.config_dir() / "config.toml", OLD_SETTINGS)

    done = ask_program(environment, "speed", JARVIS_AGENT_FORMAT=wanted)

    told = json.loads(done.stdout)["errors"] if wanted == "1" else done.stderr.splitlines()
    assert [note.split()[1] for note in told] == ["model.max_tokens", "chat.resume"]
    assert (done.returncode, not done.stderr) == (0, wanted == "1")


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("command", ["pause", "resume", "hush"])
@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (b'{"ok": true, "changed": true}\n', 0),
        (b'{"ok": true, "changed": false}\nmore', 0),
        (b'{"ok": 1}', 0),
        (b'{"ok": false, "error": "busy \\u05e9\\n\\u001b[31mnow"}\n', 1),
        (b'{"ok": false, "error": null}\n', 1),
        (b'{"error": ["it\'s", 1.0]}\n', 1),
        (b"{}\n", 1),
        (b"[1]\n", 1),
        (b"no\n", 1),
        (b"", 1),
        (None, 1),
    ],
)
def test_the_voice_service_is_told_once_and_python_never_says_it_again(
    environment: Path,
    recorded: Recorded,
    command: str,
    reply: bytes | None,
    *,
    code: int,
) -> None:
    with _acting(reply) as asked:
        got = ask_program(environment, command)
        assert got.returncode == code
        assert asked == [f'{{"command": "{command}"}}\n'.encode()[: 5 if reply is None else None]]
        assert same_answer(environment, recorded, command).stdout == got.stdout
        told = json.loads(same_answer(environment, recorded, command, "--agent").stdout)
        assert (told["ok"], told["exit"]) == (code == 0, code)
        assert len(asked) == 3  # one for each time that it was asked


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("command", ["pause", "resume", "hush"])
def test_no_voice_service_is_told_so(environment: Path, recorded: Recorded, command: str) -> None:
    assert "not running" in same_answer(environment, recorded, command).stdout
    assert same_answer(environment, recorded, "--agent", command).returncode == 1


@pytest.mark.usefixtures("state")
def test_a_voice_service_that_hangs_is_given_up_after_the_same_wait(environment: Path) -> None:
    """`control.send` waits ten seconds."""
    paths.runtime_dir().mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_UNIX) as door:
        door.bind(str(paths.runtime_dir() / "control.sock"))
        door.listen()
        began = time.monotonic()

        done = ask_program(environment, "pause")

        assert 9.5 < time.monotonic() - began < 13
    assert (done.stdout, done.returncode) == ("jarvis: Jarvis did not answer in time\n", 1)


SPOKEN: list[dict[str, object]] = [
    {"event": "service_started"},
    {"event": "request", "text": "first", "input_recording": "utterance-7.wav"},
    {"event": "reply", "text": "", "stopped": True},
    {"event": "recording_saved", "speaker": "jarvis", "filename": "output-2.wav"},
    {"event": "recording_saved", "speaker": "jarvis", "filename": "output-3.wav"},
    {"event": "schedule_due", "action": "do"},
    {"event": "memory_expired"},
    {"event": "memory_cleared"},
    {"event": "request", "text": "planned\r\nin \u05e2\u05d1", "origin": "pc_audio"},
    {"event": "request", "text": "heard", "origin": "pc_audio", "input_recording": "x"},
    {"event": "reply", "text": "yes"},
]
TYPED: list[dict[str, object]] = [
    {"via": "acp", "session": "jarvis-kept", "event": "request", "text": "kept"},
    {"via": "acp", "session": "jarvis-gone", "event": "request", "text": "gone"},
    {"via": "ask", "session": "one", "event": "request", "text": "asked", "ts": ""},
    {"via": "ask", "session": "no/name", "event": "request", "text": "asked, too"},
    {"via": "chat", "event": "request", "text": "in the chat's own log"},
    {"event": "request", "text": "from before", "source": "note"},
    {"event": "tool_result", "text": "never", "ts": None, "result": [1.5, {"a": "\ud800"}]},
]


RECORDED_AT = 1_782_907_200  # when the recordings that are archived were made


def _noise(length: int) -> bytes:
    """What no archive makes smaller, and which is the same in each run."""
    return random.Random(length).randbytes(length)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up sound


def _lines(rows: list[dict[str, object]]) -> str:
    return "".join(json.dumps({"ts": "2026-12-01T10:00:00+00:00"} | row) + "\n" for row in rows)


@pytest.fixture
def kept(state: Path) -> Path:
    """Conversations and recordings of every kind, and files that are none. Returns the folder."""
    # The last one of a move of the logs that broke off.
    keep_file(
        state / "audit.jsonl.6", _lines([{"via": "voice", "event": "request", "text": "first"}])
    )
    keep_file(state / "audit.jsonl.7", _lines([{"event": "request", "text": "too old"}]))
    keep_file(state / "audit.jsonl.2", _lines([{"via": "voice"} | row for row in SPOKEN]))
    keep_file(state / "audit.jsonl", '[1]\n\n{"event": "reply", "te\n' + _lines(TYPED) + '{"event"')
    for name in ("jarvis-kept", "other"):
        keep_file(state / "acp-sessions" / f"{name}.json", "{}")
    chats = state / "chat-archive"
    keep_file(chats / "b.json", '{"version": 2}')
    keep_file(chats / "b.log.jsonl", _lines(TYPED))
    keep_file(chats / "a.json", json.dumps({"version": 1, "log": [SPOKEN[1], 5, SPOKEN[2]]}))
    keep_file(chats / "a.memory.json", '{"version": 1, "log": [{"event": "request"}]}')
    keep_file(chats / "cut.json", '{"version": 1, "log": [')
    keep_file(chats / "empty.json", "")
    for name in ("output-2.wav", "output-10.wav", "utterance-1.wav", "output-2.wav.part"):
        keep_file(state / "recordings" / name, b"RIFF" * 9)
    for name in ("utterance-7.wav", "utterance-\u0663.wav", "output-1.wav"):
        keep_file(state.parent / "mic" / name, _noise(50_000))
    for path in state.parent.rglob("*.wav"):
        os.utime(path, (RECORDED_AT, RECORDED_AT))
    (state.parent / "out").mkdir()
    return state.parent


def _dated(made: tuple[int, ...]) -> object:
    """A date in a ZIP: it is told in the time of the PC."""
    if made == time.localtime(RECORDED_AT)[:6]:
        return "of the recording"
    since = datetime.now().astimezone() - datetime(*made[:6]).astimezone()  # ty: ignore[invalid-argument-type]
    return "now" if timedelta(seconds=-5) < since < timedelta(minutes=5) else made


def _inside(archive: Path) -> list[tuple[str, object, int, int, bytes]]:
    """What is in a ZIP, in order."""
    assert archive.stat().st_mode & 0o777 == 0o600
    with ZipFile(archive) as made:
        return [
            (
                each.filename,
                _dated(each.date_time),
                each.compress_type,
                each.external_attr >> 16 & 0o777,
                made.read(each),
            )
            for each in made.infolist()
        ]


@pytest.mark.parametrize(
    ("words", "env"),
    [
        ([], {}),
        (["--input-recordings", "mic"], {}),
        (["--input-recordings=./mic//", "--agent"], {"JARVIS_DEBUG_AUDIO_DIR": "nowhere"}),
        ([], {"JARVIS_DEBUG_AUDIO_DIR": "mic"}),
        ([], {"JARVIS_DEBUG_AUDIO_DIR": "nowhere"}),
    ],
)
def test_the_archive_is_the_one_python_writes(
    environment: Path,
    kept: Path,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
    words: list[str],
    *,
    env: dict[str, str],
) -> None:
    monkeypatch.chdir(kept)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    asked = ("archive", "./out/a=b.zip", *words)

    got = ask_program(environment, *asked)

    mine = _inside(kept / "out" / "a=b.zip")
    assert [each.name for each in (kept / "out").iterdir()] == ["a=b.zip"]
    (kept / "out" / "a=b.zip").unlink()
    recorded.same((got.returncode, got.stdout))
    assert got.returncode == 0
    recorded.same(_told(mine))
    assert len(mine) == (14 if words or env.get("JARVIS_DEBUG_AUDIO_DIR") == "mic" else 12)
    texts = {name: content for name, *_, content in mine}
    assert b"] Owner: first\n" in texts["transcripts/voice-001.txt"]
    assert texts["transcripts/voice-003.txt"] == (
        b"[2026-12-01T10:00:00+00:00] Scheduled request: planned\r\nin \xd7\xa2\xd7\x91\n"
        b"[2026-12-01T10:00:00+00:00] PC audio: heard\n"
        b"[2026-12-01T10:00:00+00:00] Jarvis: yes\n"
    )


def _told(inside: list[tuple[str, object, int, int, bytes]]) -> list[tuple[object, ...]]:
    """The same, with the sum of a sound in its place."""
    return [
        (*about, hashlib.sha256(content).hexdigest() if len(content) > 5000 else content)
        for *about, content in inside
    ]


def _no_large_files() -> None:
    """Refuse to write more, as a full drive does."""
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (40_000, 40_000))


def test_an_archive_that_cannot_be_whole_leaves_nothing(environment: Path, kept: Path) -> None:
    keep_file(kept / "jarvis-host" / "recordings" / "output-5.wav", _noise(200_000))

    done = subprocess.run(
        [NAMED, "command", environment, "archive", kept / "out" / "a.zip"],
        capture_output=True,
        text=True,
        preexec_fn=_no_large_files,
        check=False,
        timeout=20,
    )

    assert done.returncode == 1
    assert done.stderr.startswith("jarvis: could not export the archive: ")
    assert not list((kept / "out").iterdir())


SPOILED: dict[str, Callable[[Path], object]] = {
    "a file of that name": lambda kept: keep_file(kept / "out" / "a.zip", "there"),
    "a link of that name": lambda kept: (kept / "out" / "a.zip").symlink_to("nowhere"),
    "no folder for it": lambda kept: (kept / "out").rmdir(),
    "a recording that is a link": lambda kept: (
        kept / "jarvis-host" / "recordings" / "output-4.wav"
    ).symlink_to("x"),
    "a recording open to others": lambda kept: (
        kept / "jarvis-host" / "recordings" / "output-2.wav"
    ).chmod(0o644),
    "a log open to others": lambda kept: (kept / "jarvis-host" / "audit.jsonl").chmod(0o640),
    "a session open to others": lambda kept: (
        kept / "jarvis-host" / "acp-sessions" / "jarvis-kept.json"
    ).chmod(0o640),
    "a log that is no text": lambda kept: keep_file(
        kept / "jarvis-host" / "audit.jsonl", b'{"event": "\xff"}\n'
    ),
    "a number only Python knows": lambda kept: keep_file(
        kept / "jarvis-host" / "audit.jsonl.5", '{"event": NaN}\n'
    ),
    "such a number in a chat": lambda kept: keep_file(
        kept / "jarvis-host" / "chat-archive" / "c.json", '{"version": NaN}'
    ),
    "a request without words": lambda kept: keep_file(
        kept / "jarvis-host" / "audit.jsonl", '{"event": "request", "text": null}\n'
    ),
}


# A log is read by the line: one that is odd takes no other with it.
READ = {
    "a number only Python knows",
    "such a number in a chat",
    "a request without words",
}


@pytest.mark.parametrize("how", SPOILED)
def test_an_archive_is_refused_as_python_refuses_it(
    environment: Path, kept: Path, recorded: Recorded, how: str
) -> None:
    SPOILED[how](kept)
    before = sorted(kept.rglob("*"))
    made = kept / "out" / "a.zip"
    words = ("archive", str(made))

    got = ask_program(environment, *words)

    if how in READ:
        mine = _inside(made)
        made.unlink()
        assert got.returncode == 0
        recorded.same((got.returncode, got.stdout))
        recorded.same(_told(mine))
        return
    assert sorted(kept.rglob("*")) == before

    def refusal(code: int, out: str, err: str) -> tuple[object, ...]:
        """Why, each says in words of its own."""
        return code, out, err.partition(": ")[0], "could not export" in err

    told = refusal(got.returncode, got.stdout, got.stderr)
    assert told[:3] in {(1, "", "jarvis"), (2, "", "jarvis")}
    recorded.same(told)


def test_an_archive_needs_the_folder_of_recordings_it_is_given(
    environment: Path,
    kept: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
) -> None:
    monkeypatch.chdir(kept / "out")

    done = same_refusal(environment, recorded, "archive", "a.zip", "--input-recordings", "nowhere")

    assert (done.returncode, "nowhere" in done.stderr) == (1, True)
    assert not list((kept / "out").iterdir())


def _remember(state: Path) -> Path:
    """Make everything `contracts/kept.json` names, and copies set aside. Returns a folder outside
    that a link among them leads to."""
    outside = state.parent.parent / "outside"
    if state.is_dir():
        shutil.rmtree(state)
    keep_file(outside / "mine", "mine")
    kept = contract.kept()
    places = [place for kind in kept["goes"] for place in kind["places"]]
    for name in [*places, *(name.replace("*", "m") for name in kept["stays"] if name != "profile")]:
        is_file = "." in name or name in {"chat-history", "voice-restart-pending"}
        keep_file(state / name if is_file else state / name / "in" / "a file", name)
    for mark in kept["set_aside"]:
        keep_file(state / f"notes.json{mark}1", mark)
        keep_file(state / f"audit.jsonl{mark[:-1]}", "no copy of ours")
    (state / "wake-clips" / "in" / "link").symlink_to(outside)
    shutil.rmtree(state / "recordings")
    (state / "recordings").symlink_to(outside)
    (state / "chat-pictures" / "waiting").symlink_to("nowhere")
    os.mkfifo(state / "persona.json.bad-")
    return outside


@pytest.mark.parametrize(
    ("typed", "code"),
    [
        ("forget everything\n", 0),
        ("  Forget EVERYTHING\t\nno\n", 0),
        ("forget everything", 0),
        ("forget everything now\n", 1),
        ("\nforget everything\n", 1),
        ("yes\n", 1),
        ("", 1),
    ],
)
def test_forgetting_deletes_and_leaves_what_it_does_in_python(
    environment: Path,
    state: Path,
    units: Units,
    recorded: Recorded,
    *,
    typed: str,
    code: int,
) -> None:
    units("inactive", "failed")
    outside = _remember(state)
    before = tree_of(state)

    got = forget_typing(environment, typed, "--everything")

    left = tree_of(state)
    assert tree_of(outside) == {"mine": "mine"}
    _remember(state)
    assert (got.returncode, got.stderr) == (code, "")
    recorded.same((code, got.stdout, ""))
    recorded.same(left)
    stay = {name.replace("*", "m") for name in contract.kept()["stays"]} - {"profile"}
    stay |= {f"audit.jsonl{mark[:-1]}" for mark in contract.kept()["set_aside"]}
    if code == 0:
        assert {name for name in left if "/" not in name} == stay
        assert "sandbox/transcripts" not in left
        assert "sandbox/in/a file" in left
    else:
        assert left == before


def _names(folder: Path) -> set[str]:
    return {path.name for path in folder.iterdir()}


def test_no_request_begins_while_all_is_forgotten(
    environment: Path, state: Path, units: Units
) -> None:
    """What it says of the first thing it deleted finds no room, so it stands still there."""
    units("inactive", "inactive")
    _remember(state)
    there = _names(state)
    out, told = os.pipe()
    with subprocess.Popen(
        [NAMED, "command", environment, "forget", "--everything"],
        stdin=subprocess.PIPE,
        stdout=told,
        stderr=subprocess.PIPE,
    ) as forgets:
        asked = b""
        while not asked.endswith(b"to go on: "):
            asked += os.read(out, 4096)
        os.set_blocking(told, False)
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(told, b"." * 4096)
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(told, b".")
        os.set_blocking(told, True)
        os.close(told)
        assert forgets.stdin is not None
        forgets.stdin.write(b"forget everything\n")
        forgets.stdin.flush()
        until, some = time.monotonic() + 20, there
        while time.monotonic() < until:
            before, some = some, _names(state)
            if before == some != there:
                break
            time.sleep(0.1)
        with (state / "mode-answering.lock").open("rb") as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        with os.fdopen(out, "rb") as rest:
            rest.read()
        assert forgets.wait(20) == 0
    assert _names(state) < some < there


@pytest.mark.parametrize(
    ("voice", "server", "locked", "why"),
    [
        ("active", "inactive", "", "the voice service would write"),
        ("activating", "active", "", "the voice service would write"),
        ("inactive", "reloading", "", "the model server is writing"),
        ("inactive", "inactive", "voice-service.lock", "the voice service would write"),
        ("inactive", "inactive", "mode-answering.lock", "a request is being answered"),
    ],
)
def test_nothing_is_forgotten_while_jarvis_runs(
    environment: Path,
    state: Path,
    units: Units,
    recorded: Recorded,
    *,
    voice: str,
    server: str,
    locked: str,
    why: str,
) -> None:
    units(voice, server)
    _remember(state)
    before = tree_of(state)

    with (state / (locked or "other.lock")).open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        got = forget_typing(environment, "forget everything\n", "--everything")
        assert (got.returncode, got.stdout) == (2, "")
        recorded.same((2, "", got.stderr))

    assert why in got.stderr
    (state / "other.lock").unlink(missing_ok=True)
    assert tree_of(state) == before


def test_nothing_is_forgotten_when_a_request_began_at_the_question(
    environment: Path, state: Path, units: Units
) -> None:
    units("inactive", "inactive")
    _remember(state)
    before = tree_of(state)
    with subprocess.Popen(
        [NAMED, "command", environment, "forget", "--everything"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as asking:
        assert asking.stdout is not None
        shown = b""
        while not shown.endswith(b"to go on: "):
            more = asking.stdout.read(1)
            assert more, shown
            shown += more
        with modes.Answering():
            rest, wrong = asking.communicate(b"forget everything\n", timeout=20)

    assert (rest, asking.returncode) == (b"", 2)
    assert wrong.decode() == f"{contract.kept()['said']['answering']}\n"
    assert tree_of(state) == before


def test_what_cannot_be_deleted_is_named_and_the_rest_still_goes(
    environment: Path, state: Path, units: Units, recorded: Recorded
) -> None:
    units("inactive", "inactive")
    outside = _remember(state)
    shutil.move(state / "sandbox", outside.parent / "sandbox")
    (state / "sandbox").symlink_to(outside.parent / "sandbox")
    shut = state / "logs" / "in"
    shut.chmod(0o500)

    got = forget_typing(environment, "forget everything\n", "--everything")

    assert got.returncode == 1
    assert got.stdout.splitlines()[-2:] == [
        f"FAIL could not delete {what}  -> delete it by hand"
        for what in (
            f"the sandbox's session transcripts: {state / 'sandbox'} is a link",
            f"the diagnostic logs: [Errno 13] Permission denied: '{shut}'",
        )
    ]
    assert not (state / "strata.log").exists()
    assert (outside.parent / "sandbox" / "transcripts" / "in" / "a file").exists()
    again = forget_typing(environment, "forget everything\n", "--everything")
    assert again.returncode == 1
    failed = re.findall(r"FAIL .*", again.stdout)
    try:
        # Of what is left by then, Python deletes nothing either.
        recorded.same(([], failed))
    finally:
        shut.chmod(0o700)


@pytest.mark.parametrize("systemd", ["answers", "is silent"])
@pytest.mark.parametrize("fault", ["closed", "no reader", "full", "only to read"])
def test_nothing_is_deleted_when_the_question_cannot_be_written(
    environment: Path, state: Path, units: Units, systemd: str, fault: str
) -> None:
    units("inactive" if systemd == "answers" else "", "inactive")
    _remember(state)
    before = tree_of(state)
    reader, unread = os.pipe()
    os.close(reader)
    full = os.open("/dev/full", os.O_WRONLY)
    read = os.open(keep_file(state.parent / "a file", ""), os.O_RDONLY)

    done = subprocess.run(
        [NAMED, "command", environment, "forget", "--everything"],
        input="forget everything\n",
        stdout={"no reader": unread, "full": full, "only to read": read}.get(fault),
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=(lambda: os.close(1)) if fault == "closed" else None,
        check=False,
        timeout=30,
    )

    for end in (unread, full, read):
        os.close(end)
    assert tree_of(state) == before
    assert (done.returncode, done.stderr) == (2, f"{contract.kept()['said']['not_shown']}\n")


def test_a_copy_the_user_made_of_the_memory_is_left(
    environment: Path,
    state: Path,
    units: Units,
    recorded: Recorded,
) -> None:
    """Jarvis makes no `memory.sqlite.backup`, so it is a file like any it does not know."""
    units("inactive", "inactive")
    keep_file(state / "memory.sqlite", "the memory")
    copy = keep_file(state / "memory.sqlite.backup", "the user's copy")
    typed = "forget everything\n"

    first = forget_typing(environment, typed, "--everything")

    assert (first.returncode, "deleted long-term memory" in first.stdout) == (0, True)
    assert not (state / "memory.sqlite").exists()
    second = forget_typing(environment, typed, "--everything")
    assert second.returncode == 0
    recorded.same((0, second.stdout, second.stderr))
    assert second.stdout == "Nothing is kept: there is nothing to forget.\n"
    assert copy.read_text(encoding="utf-8") == "the user's copy"


def test_nothing_kept_asks_nothing(environment: Path, state: Path, units: Units) -> None:
    units("inactive", "inactive")
    assert state.is_dir()

    got = forget_typing(environment, "", "--everything")

    assert (got.stdout, got.returncode) == ("Nothing is kept: there is nothing to forget.\n", 0)


def test_nothing_is_forgotten_when_the_question_is_not_seen(
    environment: Path,
    state: Path,
    units: Units,
    recorded: Recorded,
) -> None:
    """An output that was closed before the start shows nothing. One sent to nowhere is a choice."""
    units("inactive", "inactive")
    _remember(state)
    before = tree_of(state)
    typed = "forget everything\n"

    got = subprocess.run(
        [NAMED, "command", environment, "forget", "--everything"],
        input=typed,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=lambda: os.close(1),
        check=False,
        timeout=20,
    )

    assert tree_of(state) == before

    recorded.same((got.returncode, got.stderr))
    assert ("could not be shown" in got.stderr, got.returncode) == (True, 2)
    assert tree_of(state) == before
    with Path(os.devnull).open("w", encoding="utf-8") as nowhere:
        assert (
            forget_typing(environment, typed, "--everything", to=nowhere.fileno()).returncode == 0
        )


def test_nothing_is_forgotten_that_was_not_asked_for_in_full(
    environment: Path, state: Path, units: Units
) -> None:
    units("inactive", "inactive")
    _remember(state)
    before = tree_of(state)
    typed = "forget everything\n"

    for words in ([], ["--agent"], ["--everything", "now"], ["--everything", "--agent"]):
        assert forget_typing(environment, typed, *words).returncode == 2
    (state / "voice-service.lock").unlink()
    (state / "voice-service.lock").symlink_to("nowhere")
    done = forget_typing(environment, typed, "--everything")
    assert (done.returncode, "voice-service.lock" in done.stderr) == (2, True)

    (state / "voice-service.lock").unlink()
    keep_file(state / "voice-service.lock", "voice-service.lock")
    assert tree_of(state) == before


def _set_audio(lines: str) -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(f"[audio]\n{lines}", encoding="utf-8")
