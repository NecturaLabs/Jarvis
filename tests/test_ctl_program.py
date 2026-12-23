"""The Rust program behind `jarvisctl`: what it answers is what Python would, and Python does the
rest in the same process.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`.
"""

import contextlib
import fcntl
import io
import json
import logging
import os
import pty
import resource
import shutil
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, cast, override
from zipfile import ZipFile

import pytest

from jarvis import __version__, config, config_migrate, contract, logread, paths
from jarvis.secretfile import write_private, write_private_json
from jarvis_host import modes, privacy, services
from jarvis_host.cli import data, parser, start, status
from jarvis_host.pc.hearing import save_authority

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    type Units = Callable[[str, str], None]

NAMED = os.environ.get("JARVIS_CTL_PROGRAM", "")
pytestmark = pytest.mark.skipif(not NAMED, reason="needs the built program")

ROOT = Path(__file__).resolve().parent.parent
PAGES: list[list[str]] = [
    [],
    *([name] for name in sorted(parser.COMMAND_NAMES)),
    *(
        [name, action]
        for group in contract.jarvisctl()["groups"]
        for name, command in group["commands"].items()
        for action in command.get("actions", {}).get("of", {})
    ),
]
# In place of Python: says how it was started, then ends as a command that failed.
PYTHON = '#!/bin/sh\necho "$$ $(pwd) $*"\nexit 7\n'


@pytest.fixture
def environment(tmp_path: Path) -> Path:
    """The Python folder of a checkout with the sources of this one."""
    checkout = tmp_path / "a check out"
    (checkout / ".venv" / "bin").mkdir(parents=True)
    for name in ("contracts", "host-rs", "cli-rs"):
        (checkout / name).symlink_to(ROOT / name)
    packages = checkout / ".venv" / "lib" / "python3.14" / "site-packages"
    (packages / f"jarvis-{__version__}.dist-info").mkdir(parents=True)
    (packages / "jarvis_host-9.9.9.dist-info").mkdir()
    python = checkout / ".venv" / "bin" / "python"
    python.write_text(PYTHON, encoding="utf-8")
    python.chmod(0o700)
    return checkout / ".venv"


@pytest.fixture
def state(host_namespace: None) -> Path:
    """The host's own state folder, empty."""
    del host_namespace
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    return paths.state_dir()


def _ask(environment: Path, *words: str | bytes, **env: str) -> subprocess.CompletedProcess[str]:
    """Ask the program, always in this test's own folders and never in those of the user."""
    done = subprocess.run(
        [NAMED, "command", environment, *words],
        capture_output=True,
        text=True,
        errors="surrogateescape",
        env=dict(os.environ) | env,
        check=False,
        timeout=20,
    )
    assert "panicked" not in done.stderr  # Python takes over then too, and hides it
    return done


@pytest.mark.parametrize("width", [20, 33, 47, 64, 80, 200])
def test_every_help_page_is_the_one_python_writes(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    width: int,
) -> None:
    (environment / "bin" / "python").unlink()  # so that it cannot be asked
    monkeypatch.setenv("COLUMNS", str(width))
    made = parser.build_parser()
    for page in PAGES:
        with pytest.raises(SystemExit):
            made.parse_args([*page, "--help"])

        got = _ask(environment, *page, "--help", COLUMNS=str(width))

        assert (got.stdout, got.returncode) == (capsys.readouterr().out, 0), page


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


def test_help_and_the_version_need_no_python(environment: Path) -> None:
    (environment / "bin" / "python").unlink()

    assert _ask(environment, "--version").stdout == f"jarvisctl {__version__}\n"
    listed = _ask(environment, "help").stdout
    assert listed == _ask(environment, "-h").stdout
    assert "Everyday" in listed


@pytest.mark.parametrize(
    "words",
    [
        ["pause", "--json"],
        ["--agent"],
        ["statu"],
        ["speed", "1.2"],
        ["wake", "on", "hey_jarvis"],
        ["statu", "--help"],
        ["webchat", "nothing", "--help"],
        ["--agent", "--help"],
        ["help", "me"],
        ["--version", "--version"],
        ["say", "two words", "--wav", "a b"],
        # What units, editors and other programs start: it ends as Python, and stays one process.
        ["run"],
        ["speech"],
        ["webchat", "serve"],
        ["acp"],
        ["-p"],
        ["-p", "two words"],
    ],
)
def test_python_takes_over_what_the_program_does_not_answer(
    environment: Path, tmp_path: Path, words: list[str]
) -> None:
    with subprocess.Popen(
        [NAMED, "command", environment, *words], stdout=subprocess.PIPE, text=True, cwd=tmp_path
    ) as started:
        said, _ = started.communicate(timeout=20)

    line = f"{started.pid} {tmp_path} {' '.join(['-P -m jarvis_host.cli', *words])}\n"
    assert (said, started.returncode) == (line, 7)  # the same process, and Python's exit code


def test_python_answers_an_agent_and_words_that_are_no_text(environment: Path) -> None:
    assert _ask(environment, "--help", JARVIS_AGENT_FORMAT="1").returncode == 7
    assert _ask(environment, b"\xff", "--help").returncode == 7


def test_python_answers_where_the_version_is_not_certain(environment: Path) -> None:
    lib = environment / "lib" / "python3.14" / "site-packages"
    (lib / "jarvis-0.0.1.dist-info").mkdir()

    assert _ask(environment, "--version").returncode == 7


def test_a_program_of_other_sources_leaves_all_to_python(environment: Path) -> None:
    host = environment.parent / "host-rs"
    host.unlink()
    host.mkdir()

    assert _ask(environment, "--help").returncode == 7
    assert _ask(environment, "--version").returncode == 7


def test_without_any_python_the_reason_is_said(environment: Path) -> None:
    (environment / "bin" / "python").unlink()

    done = _ask(environment, "acp")  # one that Python always answers

    assert done.returncode == 127
    assert "cannot be started" in done.stderr


def _same(
    environment: Path, capsys: pytest.CaptureFixture[str], *words: str, **env: str
) -> subprocess.CompletedProcess[str]:
    """Ask both, and return the answer they agree on. The stand-in for Python would end with 7."""
    got = _ask(environment, *words, **env)
    with pytest.MonkeyPatch.context() as patch:
        for name, value in env.items():
            patch.setenv(name, value)
        code = start.main(words)
    assert (got.stdout, got.returncode) == (capsys.readouterr().out, code), words
    return got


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
def logs(state: Path) -> Path:
    """Log files with four records, one line cut short and files that are no logs."""
    today = state / "logs" / str(NOW.date())  # soon after midnight all four are of days before
    today.mkdir(parents=True)
    (today / "run-1.jsonl").touch()
    for record in RECORDS:
        at = record["ts"]
        assert isinstance(at, datetime)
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
    capsys: pytest.CaptureFixture[str],
    words: list[str],
    count: int,
) -> None:
    assert logs.is_dir()

    _same(environment, capsys, "logs", *words)
    told = _same(environment, capsys, "logs", *words, "--agent").stdout

    assert json.loads(told)["count"] == count
    assert _same(environment, capsys, "logs", *words, JARVIS_AGENT_FORMAT=" On ").stdout == told


def test_the_days_of_the_log_folders_are_the_users_own(
    environment: Path,
    state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Counted in UTC, the first day would be the next one and its folder left out."""
    now = datetime.now(UTC)
    hours = (now.hour - 6) % 24 or 24
    at = (now - timedelta(hours=hours) + timedelta(minutes=5)).astimezone(
        timezone(timedelta(hours=-12))
    )
    folder = state / "logs" / str(at.date())
    folder.mkdir(parents=True)
    line = json.dumps({"ts": at.isoformat(), "level": "INFO", "msg": "early"})
    (folder / "run-1.jsonl").write_text(f"{line}\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "Etc/GMT+12")
        time.tzset()
        try:
            assert "early" in _same(environment, capsys, "logs", "--since", f"{hours}h").stdout
        finally:
            patch.undo()
            time.tzset()


@pytest.mark.parametrize(
    "line",
    [
        '{"ts": "2026-02-30T10:00:00Z", "level": "INFO", "msg": 1}',  # no such day
        '{"ts": "2026-02-20T10:00:00", "level": "INFO", "msg": 1}',  # no offset
        '{"ts": "2026-02-20T10:00:00Z", "level": "INFO", "msg": NaN}',
        '{"ts": "2026-02-20T10:00:00Z", "level": "INFO", "msg": 12345678901234567890123}',
        '{"ts": "2026-02-20T10:00:00Z", "level": "INFO", "msg": "\\ud800"}',
    ],
)
def test_python_reads_the_log_lines_it_reads_differently(
    environment: Path, logs: Path, line: str
) -> None:
    (logs / str(NOW.date()) / "run-2.jsonl").write_text(f"{line}\n", encoding="utf-8")

    assert _ask(environment, "logs", "--files").returncode == 7


@pytest.mark.parametrize(
    "words",
    [
        ["logs"],  # no journal here
        ["logs", "--agent"],
        ["logs", "--files", "--follow", "--agent"],
        ["logs", "--since", "soon"],
        ["logs", "--level", "bad"],
        ["logs", "--limit", "-1"],
        ["logs", "--file"],
        ["logs", "--files", "more"],
        ["logs", "--files=yes"],
        ["logs", "--limit"],
    ],
)
def test_python_does_what_the_program_does_not_read(
    environment: Path, logs: Path, words: list[str]
) -> None:
    assert logs.is_dir()

    assert _ask(environment, *words).returncode == 7


def test_the_sandbox_is_left_to_python(environment: Path, logs: Path) -> None:
    (logs.parent / "profile").write_text("sandbox\n", encoding="utf-8")

    assert _ask(environment, "logs", "--files").returncode == 7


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


def _journal(place: Callable[..., Path], entries: str, *then: str) -> Path:
    """Put a stand-in for `journalctl` on the test's search path: it says what it was asked."""
    kept = paths.state_dir() / "entries"
    kept.write_text(entries, encoding="utf-8")
    asked = paths.state_dir() / "asked"
    said = f'echo "$$" "$@" > "{asked}"\ncat "{kept}"\n'
    place("journalctl", script=said + "\n".join(then))
    return place("a-journal", script=said + "\n".join(then))  # `journalctl` itself is refused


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


def _python_watched(
    monkeypatch: pytest.MonkeyPatch, journal: Path, *words: str, terminal: bool
) -> tuple[str, int]:
    out = io.StringIO()
    monkeypatch.setattr(out, "isatty", lambda: terminal)
    popen = subprocess.Popen

    def fake(command: list[str], *, stdout: int, encoding: str) -> subprocess.Popen[str]:
        assert command[0] == "journalctl"
        return popen([journal, *command[1:]], stdout=stdout, encoding=encoding)

    monkeypatch.setattr(subprocess, "Popen", fake)
    with contextlib.redirect_stdout(out):
        code = start.main(words)
    return out.getvalue(), code


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "settings",
    ["", "[audio]\nspeech_process = true\n", '[strata]\nmode = "backend"\n'],
)
@pytest.mark.parametrize("terminal", [False, True])
def test_the_journal_is_asked_for_and_shown_as_python_does(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_program: Callable[..., Path],
    settings: str,
    *,
    terminal: bool,
) -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(settings, encoding="utf-8")
    entries = [{"__REALTIME_TIMESTAMP": str(SECOND + at)} | e for at, e in enumerate(JOURNAL)]
    stand_in = _journal(
        stub_program,
        "".join(json.dumps(entry) + "\n" for entry in entries) + "no entry\n",
        "exit 3",
    )
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    asked = paths.state_dir() / "asked"

    said, code = _watched(environment, "logs", terminal=terminal)
    words = asked.read_text(encoding="utf-8").split()[1:]

    assert (said, code) == _python_watched(monkeypatch, stand_in, "logs", terminal=terminal)
    assert words == asked.read_text(encoding="utf-8").split()[1:]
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
    """Python ends with 0 then as well, and leaves no `journalctl` behind."""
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
    environment: Path, logs: Path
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

        assert shown == [logread.render(json.loads(line)) + "\n" for line in lines]


@contextlib.contextmanager
def _service(reply: bytes, pause: float = 0) -> Generator[None]:
    """The voice service, as far as its control socket: it answers every request with `reply`.

    With `pause` it answers a byte at a time and waits as long before each.
    """
    paths.runtime_dir().mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_UNIX) as door:
        door.bind(str(paths.runtime_dir() / "control.sock"))
        door.listen()

        def serve() -> None:
            with contextlib.suppress(OSError):
                while True:
                    asking, _ = door.accept()
                    with asking, contextlib.suppress(BrokenPipeError):
                        asked = asking.recv(4096)
                        assert asked == b'{"command": "status"}\n'
                        for part in [bytes([one]) for one in reply] if pause else [reply]:
                            time.sleep(pause)
                            asking.sendall(part)

        served = threading.Thread(target=serve, daemon=True)
        served.start()
        try:
            yield
        finally:
            door.shutdown(socket.SHUT_RDWR)
            served.join(5)


STATUS: dict[str, object] = {
    "ok": True,
    "state": "idle",
    "paused": False,
    "model": "ready",
    "profile": "live",
    "note": "\u05e9 \u2028",
    "level": 0.5,
}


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
    environment: Path, capsys: pytest.CaptureFixture[str], changed: dict[str, object]
) -> None:
    with _service(json.dumps(STATUS | changed).encode() + b"\n"):
        said = _same(environment, capsys, "status").stdout
        assert said.startswith("jarvis: ")
        assert json.loads(_same(environment, capsys, "status", "--json").stdout)["running"] is True
        assert '"\u05e9 ' in _same(environment, capsys, "--agent", "status").stdout


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "reply",
    [b"", b"no\n", b"[]\n", b'{"ok": false, "error": "busy"}\n', b'{"ok": true, "state": 1}\n'],
)
def test_python_tells_of_a_service_that_answers_otherwise(environment: Path, reply: bytes) -> None:
    with _service(reply):
        assert _ask(environment, "status").returncode == 7


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "settings", ['[strata]\nmode = "remote"\n', "[strata\n", "[chat]\nno_such_key = 1\n"]
)
def test_python_reads_other_settings_for_the_status(environment: Path, settings: str) -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(settings, encoding="utf-8")

    with _service(json.dumps(STATUS).encode() + b"\n"):
        assert _ask(environment, "status").returncode == 7


@pytest.mark.usefixtures("state")
def test_a_service_that_answers_slowly_is_left_to_python_soon(environment: Path) -> None:
    """Python waits for it again, and longer, so a wait here comes on top."""
    with _service(json.dumps(STATUS).encode() + b"\n", pause=0.05):  # 6 s and more in all
        began = time.monotonic()
        assert _ask(environment, "status").returncode == 7
        assert time.monotonic() - began < 3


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
    capsys: pytest.CaptureFixture[str],
    listed: object,
    ends: tuple[str, int],
) -> None:
    model_server.answers["/v1/models"] = listed

    done = _same(environment, capsys, "status")

    said = f"jarvis: not running, model: {ends[0]}, profile: live\n"
    assert (done.stdout, done.returncode) == (said, ends[1])
    assert _same(environment, capsys, "status", "--json").returncode == 0
    assert _same(environment, capsys, "status", "--agent").returncode == 0
    assert model_server.asked == [("/v1/models", "Bearer a-key")] * 6


def test_a_model_file_that_is_gone_is_told(
    environment: Path, model_server: _ModelServer, state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model_server.answers.clear()
    (state / "model.gguf").unlink()

    assert "is its drive mounted?" in _same(environment, capsys, "status").stdout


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
    capsys: pytest.CaptureFixture[str],
    answer: object,
    *,
    code: int,
) -> None:
    asked = "/v1/unload application/json {}"
    model_server.answers[asked] = answer

    got = _ask(environment, "unload")

    assert model_server.asked == [(asked, "Bearer a-key")]
    assert got.returncode == code
    assert _same(environment, capsys, "unload").stdout == got.stdout
    assert _same(environment, capsys, "unload", "--agent").returncode == code
    assert model_server.asked == [(asked, "Bearer a-key")] * 5


@pytest.mark.usefixtures("state")
def test_a_model_that_cannot_be_asked_is_not_unloaded(
    environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    settings = paths.config_dir() / "config.toml"
    with socket.create_server(("127.0.0.1", 0)) as once:
        port = once.getsockname()[1]  # no one listens there any more
    settings.write_text(f"[strata]\nport = {port}\n", encoding="utf-8")

    assert "could not unload" in _same(environment, capsys, "unload").stdout  # there is no key
    write_private(paths.strata_key_file(), "STRATA_API_KEY=a-key\n")
    assert _same(environment, capsys, "unload").returncode == 1
    assert _ask(environment, "unload", "now").returncode == 7
    settings.write_text(
        '[strata]\nmode = "remote"\n[model]\nbase_url = "https://x.example/v1"\n', encoding="utf-8"
    )
    assert _ask(environment, "unload").returncode == 7


def test_no_request_is_sent_without_a_key(
    environment: Path, model_server: _ModelServer, state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (state / "strata.env").unlink()

    assert "unreachable" in _same(environment, capsys, "status", "--performance").stdout
    assert not model_server.asked


@pytest.mark.parametrize("wrong", ["open to others", "a link", "blank", "ends in a space"])
def test_a_key_that_is_not_as_written_is_left_to_python(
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

    assert _ask(environment, "status").returncode == 7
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
def test_an_unusual_answer_of_the_model_server_is_left_to_python(
    environment: Path, model_server: _ModelServer, answer: bytes
) -> None:
    model_server.answers["/v1/models"] = answer

    assert _ask(environment, "status").returncode == 7


def test_the_key_goes_to_the_model_server_alone(
    environment: Path, model_server: _ModelServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """No redirect is followed and no proxy is used."""
    model_server.answers["/elsewhere"] = json.loads(LOADED)
    with _ModelServer({}) as other:
        proxy = f"http://127.0.0.1:{other.server_port}"
        serving = threading.Thread(target=other.serve_forever, args=(0.01,))
        serving.start()
        proxies = dict.fromkeys(("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"), proxy)
        assert "loaded" in _same(environment, capsys, "status", **proxies).stdout
        for place in ("/elsewhere", f"{proxy}/elsewhere"):
            model_server.answers["/v1/models"] = (
                f"HTTP/1.1 302 Found\r\nLocation: {place}\r\nContent-Length: 0\r\n\r\n"
            ).encode()
            assert "unreachable" in _same(environment, capsys, "status").stdout
        other.shutdown()
        serving.join()

    assert not other.asked
    assert model_server.asked == [("/v1/models", "Bearer a-key")] * 6


@pytest.mark.parametrize("path", ["/v1//", "//v1", "/a//v1"])
def test_an_address_with_two_slashes_in_a_row_is_left_to_python(
    environment: Path, model_server: _ModelServer, path: str
) -> None:
    (paths.config_dir() / "config.toml").write_text(
        f'[model]\nbase_url = "http://127.0.0.1:{model_server.server_port}{path}"\n',
        encoding="utf-8",
    )

    assert _ask(environment, "status").returncode == 7
    assert not model_server.asked


@pytest.mark.parametrize("odd", ["9223372036854775809", "-0", "-0.0"])
def test_a_number_python_shows_in_its_own_way_is_left_to_it(
    environment: Path, model_server: _ModelServer, odd: str
) -> None:
    metrics = f'{{"engine": {{"max_context": {odd}}}}}'
    model_server.answers["/metrics"] = b"HTTP/1.1 200 OK\r\n\r\n" + metrics.encode()

    assert _ask(environment, "status", "--performance").returncode == 7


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
    capsys: pytest.CaptureFixture[str],
    metrics: object,
) -> None:
    model_server.answers["/metrics"] = metrics

    said = _same(environment, capsys, "status", "--performance").stdout

    assert said.startswith("Strata context ")
    assert said.endswith("jarvis: not running, model: loaded, profile: live\n")
    told = _same(environment, capsys, "status", "--performance", "--json").stdout
    assert len(json.loads(told)["performance"]) == 11
    with _service(json.dumps(STATUS).encode() + b"\n"):
        assert _same(environment, capsys, "status", "--performance").stdout.count("\n") == 4


@pytest.mark.usefixtures("model_server")
def test_a_service_with_too_many_waiting_counts_as_none(
    environment: Path, capsys: pytest.CaptureFixture[str]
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

        assert "not running, model: loaded" in _same(environment, capsys, "status").stdout


@pytest.fixture
def units(monkeypatch: pytest.MonkeyPatch, stub_program: Callable[..., Path]) -> Units:
    """Say to both programs how the voice service and the model server are."""

    def told(voice: str, server: str) -> None:
        states = {services.JARVIS_UNIT: voice, services.STRATA_UNIT: server}
        monkeypatch.setattr(status, "unit_state", states.__getitem__)
        cases = "".join(f'"--user is-active {unit}") echo {of};;\n' for unit, of in states.items())
        stub_program("systemctl", script=f'case "$*" in\n{cases}*) exit 9;;\nesac\n')

    return told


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
    capsys: pytest.CaptureFixture[str],
    *,
    voice: str,
    server: str,
    first: str,
) -> None:
    units(voice, server)

    lines = _same(environment, capsys).stdout.splitlines()

    assert lines[:3] == [
        first,
        "pc audio: off",
        "Spotify login: run jarvisctl spotify-login",
    ]
    assert len(lines) == (4 if voice == "active" else 5)
    assert len(model_server.asked) == (2 if server == "active" else 0)


@pytest.mark.parametrize("listed", [None, {}, {"data": [{"status": {"value": ""}}]}])
def test_a_model_server_that_tells_no_state_leaves_it_out(
    environment: Path,
    model_server: _ModelServer,
    units: Units,
    capsys: pytest.CaptureFixture[str],
    listed: object,
) -> None:
    units("inactive", "active")
    model_server.answers["/v1/models"] = listed

    first = _same(environment, capsys).stdout.splitlines()[0]

    assert first == "jarvis: stopped   model server: running"


@pytest.mark.usefixtures("model_server")
@pytest.mark.parametrize("terminal", [False, True])
def test_on_a_terminal_the_live_log_follows(
    environment: Path,
    units: Units,
    stub_program: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    *,
    terminal: bool,
) -> None:
    units("active", "active")
    stand_in = _journal(stub_program, json.dumps(UNIT | {"MESSAGE": "here"}) + "\n", "exit 3")
    monkeypatch.setenv("TERM", "xterm")

    said = _watched(environment, terminal=terminal)

    assert said == _python_watched(monkeypatch, stand_in, terminal=terminal)
    assert said[1] == (3 if terminal else 0)
    assert ("live log" in said[0], "here" in said[0]) == (terminal, terminal)


@pytest.mark.parametrize("listens", ["false", "true"])
@pytest.mark.parametrize("apps", [[], ["discord"], [" Zoom ", "discord", "zoom"], ["Ä-Ruf"]])
@pytest.mark.parametrize("given", [None, "for these", "for others", "taken back"])
def test_what_is_heard_on_the_pc_is_told(
    environment: Path,
    state: Path,
    units: Units,
    capsys: pytest.CaptureFixture[str],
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

    if given and apps == ["Ä-Ruf"]:
        assert _ask(environment).returncode == 7  # Python makes such letters small
        return
    line = _same(environment, capsys).stdout.splitlines()[1]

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
    capsys: pytest.CaptureFixture[str],
    *,
    days: float | None,
    said: str,
) -> None:
    units("inactive", "inactive")
    login: dict[str, object] = {"access_token": "a", "refresh_token": "b", "expires_at": 1}
    if days is not None:
        login["authorized_at"] = time.time() - days * 86400
    write_private_json(state / "spotify-token.json", login)

    shown = _same(environment, capsys).stdout

    assert shown.splitlines()[2] == said


@pytest.mark.parametrize("token", ["access_token", "refresh_token"])
@pytest.mark.parametrize("held", [None, "", 1])
def test_a_spotify_login_without_one_of_its_tokens_is_left_to_python(
    environment: Path, state: Path, units: Units, token: str, held: object
) -> None:
    units("inactive", "inactive")
    login: dict[str, object] = {"access_token": "a", "refresh_token": "b", "expires_at": 1}
    write_private_json(state / "spotify-token.json", login)
    assert _ask(environment).returncode == 0

    login[token] = held
    write_private_json(state / "spotify-token.json", login)

    assert _ask(environment).returncode == 7


@pytest.mark.parametrize("name", ["pc-audio-authority.json", "spotify-token.json"])
@pytest.mark.parametrize("holds", ["", "[]", '{"version": 2}', "open to others", "a link"])
def test_a_private_file_that_is_not_as_written_is_left_to_python(
    environment: Path, state: Path, units: Units, name: str, holds: str
) -> None:
    units("inactive", "inactive")
    assert _ask(environment).returncode == 0
    write_private(state / name, holds)
    if holds == "open to others":
        write_private(state / name, "{}")
        (state / name).chmod(0o640)
    elif holds == "a link":
        (state / name).rename(state / "elsewhere")
        (state / name).symlink_to(state / "elsewhere")

    assert _ask(environment).returncode == 7


@pytest.mark.usefixtures("state")
def test_a_systemd_that_does_not_answer_is_left_to_python(environment: Path, units: Units) -> None:
    units("", "inactive")

    assert _ask(environment).returncode == 7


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
    capsys: pytest.CaptureFixture[str],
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

    lines = _same(environment, capsys, "wake").stdout.splitlines()

    assert lines[0] == f"wake word: {said}"
    assert "folder" not in " ".join(lines[1:])
    assert any(line.startswith("  off off_one") for line in lines)
    told = json.loads(_same(environment, capsys, "wake", "--agent").stdout)
    assert (told["output"], told["errors"]) == (lines, [])


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("command", ["speed", "pc-audio", "wake"])
def test_a_setting_is_shown_and_never_changed_here(
    environment: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    _set_audio("speech_speed = 1\nlisten_to_pc = true\n")
    before = (paths.config_dir() / "config.toml").read_bytes()

    assert _same(environment, capsys, command).returncode == 0
    assert json.loads(_same(environment, capsys, "--agent", command).stdout)["ok"] is True

    given = {"speed": "1.5", "pc-audio": "off", "wake": "azure"}[command]
    assert _ask(environment, command, given).returncode == 7
    assert (paths.config_dir() / "config.toml").read_bytes() == before
    (paths.config_dir() / "config.toml").write_text("[audio]\nspeech_speed = 9\n")
    assert _ask(environment, command).returncode == 7  # Python says what is wrong with it
    _set_audio("")
    (paths.state_dir() / "profile").write_text("sandbox\n", encoding="utf-8")
    assert _ask(environment, command).returncode == 7


@pytest.mark.usefixtures("state")
def test_an_app_name_that_breaks_a_line_is_told_to_an_agent_in_two(
    environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_audio('listen_to_pc = true\npc_audio_apps = ["a\u2028b"]\n')

    assert "a\u2028b" in _same(environment, capsys, "pc-audio").stdout
    told = json.loads(_same(environment, capsys, "pc-audio", "--agent").stdout)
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


# Of a release that asked before it acted, with two settings that nothing reads any more.
OLD_SETTINGS = "schema_version = 1\n[model]\nmax_tokens = 5\n[chat]\nresume = 5\n"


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
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    words: list[str],
) -> None:
    """The stand-in for Python would end with 7, so who answered is seen, too."""
    units("inactive", "inactive")
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(OLD_SETTINGS, encoding="utf-8")
    # As in a process of its own: it said none of it before, and no one but it collects the log.
    monkeypatch.setattr(config_migrate, "_WARNED", set[str]())
    monkeypatch.setattr(logging.getLogger(), "handlers", list[logging.Handler]())

    with _service(json.dumps(STATUS).encode() + b"\n"):
        got = _ask(environment, *words)
        code = start.main(words)

    said = capsys.readouterr()
    assert (got.stdout, got.stderr, got.returncode) == (said.out, said.err, code)
    names = ["model.max_tokens", "chat.resume"]
    notes = [f"config: {name} is no longer read; remove it" for name in names]
    if "--agent" in words:
        assert (json.loads(got.stdout)["errors"], got.stderr) == (notes, "")
    else:
        assert got.stderr.splitlines() == notes


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("words", [[], ["status"], ["speed"], ["wake", "--agent"], ["logs"]])
@pytest.mark.parametrize("fault", ["no_such_key = 1\n", "[strata]\nmode = 5\n", "[chat\n"])
def test_settings_no_longer_read_beside_wrong_ones_are_named_by_python_alone(
    environment: Path, units: Units, words: list[str], fault: str
) -> None:
    """Python names them when it reads the file, so a word of this program would be the second."""
    units("inactive", "inactive")
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(OLD_SETTINGS + fault, encoding="utf-8")

    done = _ask(environment, *words)

    assert (done.returncode, done.stderr) == (7, "")


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("words", [[], ["status"]])
def test_settings_no_longer_read_are_named_once_when_python_has_to_answer(
    environment: Path, units: Units, words: list[str]
) -> None:
    """The settings are right here, and what comes after them is for Python."""
    units("inactive", "inactive")
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    settings = OLD_SETTINGS + '[strata]\nmode = "remote"\nurl = "https://x.example"\n'
    (paths.config_dir() / "config.toml").write_text(settings, encoding="utf-8")
    assert config.load().strata.mode == "remote"

    done = _ask(environment, *words)

    assert (done.returncode, done.stderr) == (7, "")


def test_settings_no_longer_read_are_named_when_the_model_is_unloaded(
    environment: Path, model_server: _ModelServer
) -> None:
    settings = paths.config_dir() / "config.toml"
    settings.write_text(OLD_SETTINGS + settings.read_text(encoding="utf-8"), encoding="utf-8")
    model_server.answers["/v1/unload application/json {}"] = {"ok": True}

    done, told = _ask(environment, "unload"), _ask(environment, "unload", "--agent")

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

    done = _ask(environment, "logs")

    assert (done.returncode, done.stderr.count("is no longer read")) == (0, 2)
    assert done.stdout.endswith("here\n")


@pytest.mark.usefixtures("state")
def test_settings_no_longer_read_are_left_to_python_with_logs_that_have_no_journal(
    environment: Path,
) -> None:
    _keep(paths.config_dir() / "config.toml", OLD_SETTINGS)

    done = _ask(environment, "logs")

    assert (done.returncode, done.stderr) == (7, "")


@pytest.mark.usefixtures("state")
def test_settings_no_longer_read_are_named_once_before_the_live_log(
    environment: Path,
    units: Units,
    stub_program: Callable[..., Path],
    capfd: pytest.CaptureFixture[str],
) -> None:
    units("active", "inactive")
    _keep(paths.config_dir() / "config.toml", OLD_SETTINGS)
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
    _keep(paths.config_dir() / "config.toml", OLD_SETTINGS)

    done = _ask(environment, "speed", JARVIS_AGENT_FORMAT=wanted)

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
    capsys: pytest.CaptureFixture[str],
    command: str,
    reply: bytes | None,
    *,
    code: int,
) -> None:
    with _acting(reply) as asked:
        got = _ask(environment, command)
        assert got.returncode == code
        assert asked == [f'{{"command": "{command}"}}\n'.encode()[: 5 if reply is None else None]]
        assert _same(environment, capsys, command).stdout == got.stdout
        told = json.loads(_same(environment, capsys, command, "--agent").stdout)
        assert (told["ok"], told["exit"]) == (code == 0, code)
        assert len(asked) == 5  # one for each time either program was asked


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("command", ["pause", "resume", "hush"])
def test_no_voice_service_is_told_so(
    environment: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert "not running" in _same(environment, capsys, command).stdout
    assert _same(environment, capsys, "--agent", command).returncode == 1
    assert _ask(environment, command, "now").returncode == 7


@pytest.mark.usefixtures("state")
def test_a_voice_service_that_hangs_is_given_up_after_the_same_wait(environment: Path) -> None:
    """`control.send` waits ten seconds."""
    paths.runtime_dir().mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_UNIX) as door:
        door.bind(str(paths.runtime_dir() / "control.sock"))
        door.listen()
        began = time.monotonic()

        done = _ask(environment, "pause")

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


def _keep(path: Path, content: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    path.chmod(0o600)
    return path


def _lines(rows: list[dict[str, object]]) -> str:
    return "".join(json.dumps({"ts": "2026-12-01T10:00:00+00:00"} | row) + "\n" for row in rows)


@pytest.fixture
def kept(state: Path) -> Path:
    """Conversations and recordings of every kind, and files that are none. Returns the folder."""
    # The last one of a move of the logs that broke off.
    _keep(state / "audit.jsonl.6", _lines([{"via": "voice", "event": "request", "text": "first"}]))
    _keep(state / "audit.jsonl.7", _lines([{"event": "request", "text": "too old"}]))
    _keep(state / "audit.jsonl.2", _lines([{"via": "voice"} | row for row in SPOKEN]))
    _keep(state / "audit.jsonl", '[1]\n\n{"event": "reply", "te\n' + _lines(TYPED) + '{"event"')
    for name in ("jarvis-kept", "other"):
        _keep(state / "acp-sessions" / f"{name}.json", "{}")
    chats = state / "chat-archive"
    _keep(chats / "b.json", '{"version": 2}')
    _keep(chats / "b.log.jsonl", _lines(TYPED))
    _keep(chats / "a.json", json.dumps({"version": 1, "log": [SPOKEN[1], 5, SPOKEN[2]]}))
    _keep(chats / "a.memory.json", '{"version": 1, "log": [{"event": "request"}]}')
    _keep(chats / "cut.json", '{"version": 1, "log": [')
    _keep(chats / "empty.json", "")
    for name in ("output-2.wav", "output-10.wav", "utterance-1.wav", "output-2.wav.part"):
        _keep(state / "recordings" / name, b"RIFF" * 9)
    for name in ("utterance-7.wav", "utterance-\u0663.wav", "output-1.wav"):
        _keep(state.parent / "mic" / name, os.urandom(50_000))
    (state.parent / "out").mkdir()
    return state.parent


def _inside(archive: Path) -> list[tuple[object, ...]]:
    """What is in a ZIP, in order. The minute may end between two of them, the day in no test."""
    assert archive.stat().st_mode & 0o777 == 0o600
    with ZipFile(archive) as made:
        return [
            (
                each.filename,
                each.date_time if each.filename.startswith("audio/") else each.date_time[:3],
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
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    words: list[str],
    *,
    env: dict[str, str],
) -> None:
    monkeypatch.chdir(kept)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    asked = ("archive", "./out/a=b.zip", *words)

    got = _ask(environment, *asked)

    mine = _inside(kept / "out" / "a=b.zip")
    assert [each.name for each in (kept / "out").iterdir()] == ["a=b.zip"]
    (kept / "out" / "a=b.zip").unlink()
    code = start.main(asked)
    assert (got.stdout, got.returncode) == (capsys.readouterr().out, code)
    assert code == 0
    assert mine == _inside(kept / "out" / "a=b.zip")
    assert len(mine) == (14 if words or env.get("JARVIS_DEBUG_AUDIO_DIR") == "mic" else 12)
    texts = {str(name): content for name, *_, content in mine}
    assert b"] Owner: first\n" in cast("bytes", texts["transcripts/voice-001.txt"])
    assert texts["transcripts/voice-003.txt"] == (
        b"[2026-12-01T10:00:00+00:00] Scheduled request: planned\r\nin \xd7\xa2\xd7\x91\n"
        b"[2026-12-01T10:00:00+00:00] PC audio: heard\n"
        b"[2026-12-01T10:00:00+00:00] Jarvis: yes\n"
    )


def _no_large_files() -> None:
    """Refuse to write more, as a full drive does."""
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (40_000, 40_000))


def test_an_archive_that_cannot_be_whole_leaves_nothing(environment: Path, kept: Path) -> None:
    _keep(kept / "jarvis-host" / "recordings" / "output-5.wav", os.urandom(200_000))

    done = subprocess.run(
        [NAMED, "command", environment, "archive", kept / "out" / "a.zip"],
        capture_output=True,
        text=True,
        preexec_fn=_no_large_files,
        check=False,
        timeout=20,
    )

    assert (done.returncode, done.stderr) == (7, "")  # Python says what is wrong
    assert not list((kept / "out").iterdir())


SPOILED: dict[str, Callable[[Path], object]] = {
    "a file of that name": lambda kept: _keep(kept / "out" / "a.zip", "there"),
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
    "a log that is no text": lambda kept: _keep(
        kept / "jarvis-host" / "audit.jsonl", b'{"event": "\xff"}\n'
    ),
    "a number only Python knows": lambda kept: _keep(
        kept / "jarvis-host" / "audit.jsonl.5", '{"event": NaN}\n'
    ),
    "such a number in a chat": lambda kept: _keep(
        kept / "jarvis-host" / "chat-archive" / "c.json", '{"version": NaN}'
    ),
    "a request without words": lambda kept: _keep(
        kept / "jarvis-host" / "audit.jsonl", '{"event": "request", "text": null}\n'
    ),
}


@pytest.mark.parametrize("how", SPOILED)
def test_what_python_reads_or_says_otherwise_is_left_to_it(
    environment: Path, kept: Path, how: str
) -> None:
    SPOILED[how](kept)
    before = sorted(kept.rglob("*"))

    assert _ask(environment, "archive", str(kept / "out" / "a.zip")).returncode == 7
    assert sorted(kept.rglob("*")) == before


@pytest.mark.parametrize(
    "words", [[], ["a.zip", "b.zip"], ["a.zip", "--input-recordings", "nowhere"], ["-", "x"]]
)
def test_an_archive_asked_for_otherwise_is_left_to_python(
    environment: Path, kept: Path, monkeypatch: pytest.MonkeyPatch, words: list[str]
) -> None:
    monkeypatch.chdir(kept / "out")

    assert _ask(environment, "archive", *words).returncode == 7
    assert not list((kept / "out").iterdir())


def _remember(state: Path) -> Path:
    """Make everything `contracts/kept.json` names, and copies set aside. Returns a folder outside
    that a link among them leads to."""
    outside = state.parent.parent / "outside"
    if state.is_dir():
        shutil.rmtree(state)
    _keep(outside / "mine", "mine")
    kept = contract.kept()
    places = [place for kind in kept["goes"] for place in kind["places"]]
    for name in [*places, *(name.replace("*", "m") for name in kept["stays"] if name != "profile")]:
        is_file = "." in name or name in {"chat-history", "voice-restart-pending"}
        _keep(state / name if is_file else state / name / "in" / "a file", name)
    for mark in kept["set_aside"]:
        _keep(state / f"notes.json{mark}1", mark)
        _keep(state / f"audit.jsonl{mark[:-1]}", "no copy of ours")
    (state / "wake-clips" / "in" / "link").symlink_to(outside)
    shutil.rmtree(state / "recordings")
    (state / "recordings").symlink_to(outside)
    (state / "chat-pictures" / "waiting").symlink_to("nowhere")
    os.mkfifo(state / "persona.json.bad-")
    return outside


def _left(state: Path) -> dict[str, str]:
    """What is in a folder, by its path in it: links are not followed."""
    return {
        str(path.relative_to(state)): (
            f"link to {path.readlink()}"
            if path.is_symlink()
            else path.read_text(encoding="utf-8")
            if path.is_file()
            else "folder"
            if path.is_dir()
            else "other"
        )
        for path in sorted(state.rglob("*"))
    }


def _forget(
    environment: Path, typed: str, *words: str, to: int = subprocess.PIPE
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [NAMED, "command", environment, "forget", *words],
        input=typed,
        stdout=to,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
        timeout=20,
    )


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
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    typed: str,
    code: int,
) -> None:
    units("inactive", "failed")
    monkeypatch.setattr(data, "unit_state", lambda _unit: "inactive")
    outside = _remember(state)
    before = _left(state)

    got = _forget(environment, typed, "--everything")

    left = _left(state)
    assert _left(outside) == {"mine": "mine"}
    _remember(state)
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    assert start.main(["forget", "--everything"]) == code
    assert (got.stdout, got.stderr, got.returncode) == (capsys.readouterr().out, "", code)
    assert left == _left(state)
    stay = {name.replace("*", "m") for name in contract.kept()["stays"]} - {"profile"}
    stay |= {f"audit.jsonl{mark[:-1]}" for mark in contract.kept()["set_aside"]}
    if code == 0:
        assert {name for name in left if "/" not in name} == stay
        assert "sandbox/transcripts" not in left
        assert "sandbox/in/a file" in left
    else:
        assert left == before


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
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    voice: str,
    server: str,
    locked: str,
    why: str,
) -> None:
    units(voice, server)
    states = {services.JARVIS_UNIT: voice, services.STRATA_UNIT: server}
    monkeypatch.setattr(data, "unit_state", states.__getitem__)
    _remember(state)
    before = _left(state)

    with (state / (locked or "other.lock")).open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        got = _forget(environment, "forget everything\n", "--everything")
        assert start.main(["forget", "--everything"]) == 2

    assert (got.stdout, got.stderr, got.returncode) == ("", capsys.readouterr().err, 2)
    assert why in got.stderr
    (state / "other.lock").unlink(missing_ok=True)
    assert _left(state) == before


def test_nothing_is_forgotten_when_a_request_began_at_the_question(
    environment: Path, state: Path, units: Units
) -> None:
    units("inactive", "inactive")
    _remember(state)
    before = _left(state)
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
    assert _left(state) == before


def test_what_cannot_be_deleted_is_named_and_the_rest_still_goes(
    environment: Path, state: Path, units: Units, capsys: pytest.CaptureFixture[str]
) -> None:
    units("inactive", "inactive")
    outside = _remember(state)
    shutil.move(state / "sandbox", outside.parent / "sandbox")
    (state / "sandbox").symlink_to(outside.parent / "sandbox")
    shut = state / "logs" / "in"
    shut.chmod(0o500)

    got = _forget(environment, "forget everything\n", "--everything")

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
    deleted, failed = privacy.forget_everything()  # what is left, by Python
    shut.chmod(0o700)
    assert deleted == []
    assert [f"FAIL could not delete {what}  -> delete it by hand" for what in failed] == (
        got.stdout.splitlines()[-2:]
    )
    assert not capsys.readouterr().out


@pytest.mark.parametrize("answers", ["rust", "python"])
@pytest.mark.parametrize("fault", ["closed", "no reader", "full", "only to read"])
def test_nothing_is_deleted_when_the_question_cannot_be_written(
    environment: Path, state: Path, units: Units, answers: str, fault: str
) -> None:
    """Python answers when systemd does not. It then gets what the program made of the output."""
    units("inactive" if answers == "rust" else "", "inactive")
    if answers == "python":
        python = environment / "bin" / "python"
        python.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n', encoding="utf-8")
    _remember(state)
    before = _left(state)
    reader, unread = os.pipe()
    os.close(reader)
    full = os.open("/dev/full", os.O_WRONLY)
    read = os.open(_keep(state.parent / "a file", ""), os.O_RDONLY)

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
    assert _left(state) == before
    # On some of GitHub's computers ONNX Runtime writes a line of its own about their hardware.
    said = [line for line in done.stderr.splitlines() if "[W:onnxruntime:" not in line]
    assert (done.returncode, said) == (2, [privacy.SAID["not_shown"]])


def test_a_copy_the_user_made_of_the_memory_is_left(
    environment: Path,
    state: Path,
    units: Units,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Jarvis makes no `memory.sqlite.backup`, so it is a file like any it does not know."""
    units("inactive", "inactive")
    monkeypatch.setattr(data, "unit_state", lambda _unit: "inactive")
    _keep(state / "memory.sqlite", "the memory")
    copy = _keep(state / "memory.sqlite.backup", "the user's copy")
    typed = "forget everything\n"

    first = _forget(environment, typed, "--everything")

    assert (first.returncode, "deleted long-term memory" in first.stdout) == (0, True)
    assert not (state / "memory.sqlite").exists()
    second = _forget(environment, typed, "--everything")
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    assert start.main(["forget", "--everything"]) == second.returncode == 0
    assert second.stdout == capsys.readouterr().out
    assert second.stdout == "Nothing is kept: there is nothing to forget.\n"
    assert copy.read_text(encoding="utf-8") == "the user's copy"


def test_nothing_kept_asks_nothing(
    environment: Path, state: Path, units: Units, capsys: pytest.CaptureFixture[str]
) -> None:
    units("inactive", "inactive")
    assert state.is_dir()

    got = _forget(environment, "", "--everything")

    assert (got.stdout, got.returncode) == ("Nothing is kept: there is nothing to forget.\n", 0)
    assert not capsys.readouterr().out


def test_nothing_is_forgotten_when_the_question_is_not_seen(
    environment: Path,
    state: Path,
    units: Units,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An output that was closed before the start shows nothing. One sent to nowhere is a choice."""
    units("inactive", "inactive")
    _remember(state)
    before = _left(state)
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

    assert _left(state) == before
    monkeypatch.setattr(data, "unit_state", lambda _unit: "inactive")
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    with monkeypatch.context() as closed:
        closed.setattr("sys.stdout", None)
        code = start.main(["forget", "--everything"])
    assert (got.stderr, got.returncode) == (capsys.readouterr().err, code)
    assert ("could not be shown" in got.stderr, code) == (True, 2)
    assert _left(state) == before
    with Path(os.devnull).open("w", encoding="utf-8") as nowhere:
        assert _forget(environment, typed, "--everything", to=nowhere.fileno()).returncode == 0


def test_another_way_to_forget_is_left_to_python(
    environment: Path, state: Path, units: Units
) -> None:
    units("inactive", "inactive")
    _remember(state)
    before = _left(state)
    typed = "forget everything\n"

    for words in ([], ["--everything", "--agent"], ["--every"], ["--everything", "now"]):
        assert _forget(environment, typed, *words).returncode == 7
    units("", "inactive")  # systemd does not answer
    assert _forget(environment, typed, "--everything").returncode == 7
    units("inactive", "inactive")
    (state / "profile").write_text("sandbox", encoding="utf-8")
    assert _forget(environment, typed, "--everything").returncode == 7
    (state / "profile").unlink()
    (state / "voice-service.lock").unlink()
    (state / "voice-service.lock").symlink_to("nowhere")
    assert _forget(environment, typed, "--everything").returncode == 7

    (state / "voice-service.lock").unlink()
    _keep(state / "voice-service.lock", "voice-service.lock")
    assert _left(state) == before


def _set_audio(lines: str) -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(f"[audio]\n{lines}", encoding="utf-8")
