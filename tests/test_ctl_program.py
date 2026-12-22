"""The Rust program behind `jarvisctl`: what it answers is what Python would, and Python does the
rest in the same process.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`.
"""

import contextlib
import io
import json
import os
import pty
import signal
import socket
import subprocess
import termios
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from jarvis import __version__, contract, logread, paths
from jarvis_host import services
from jarvis_host.cli import parser, start

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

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
    done = subprocess.run(
        [NAMED, "command", environment, *words],
        capture_output=True,
        text=True,
        errors="surrogateescape",
        env=env,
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


def test_help_and_the_version_need_no_python(environment: Path) -> None:
    (environment / "bin" / "python").unlink()

    assert _ask(environment, "--version").stdout == f"jarvisctl {__version__}\n"
    listed = _ask(environment, "help").stdout
    assert listed == _ask(environment, "-h").stdout
    assert "Everyday" in listed


@pytest.mark.parametrize(
    "words",
    [
        [],
        ["status", "--json"],
        ["statu"],
        ["statu", "--help"],
        ["webchat", "nothing", "--help"],
        ["--agent", "--help"],
        ["help", "me"],
        ["--version", "--version"],
        ["say", "two words", "--wav", "a b"],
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

    done = _ask(environment, "status")

    assert done.returncode == 127
    assert "cannot be started" in done.stderr


def _same(
    environment: Path, capsys: pytest.CaptureFixture[str], *words: str, **env: str
) -> subprocess.CompletedProcess[str]:
    """Ask both, and return the answer they agree on. The stand-in for Python would end with 7."""
    got = _ask(environment, *words, **(dict(os.environ) | env))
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

    assert _ask(environment, "logs", "--files", **os.environ).returncode == 7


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
        ["status", "--performance"],
        ["status"],  # the service does not run
    ],
)
def test_python_does_what_the_program_does_not_read(
    environment: Path, logs: Path, words: list[str]
) -> None:
    assert logs.is_dir()

    assert _ask(environment, *words, **os.environ).returncode == 7


def test_the_sandbox_is_left_to_python(environment: Path, logs: Path) -> None:
    (logs.parent / "profile").write_text("sandbox\n", encoding="utf-8")

    assert _ask(environment, "logs", "--files", **os.environ).returncode == 7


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

    ours, theirs = pty.openpty() if terminal else os.pipe()
    if terminal:
        mode = termios.tcgetattr(theirs)
        mode[1] &= ~termios.OPOST  # line ends stay as they are written
        termios.tcsetattr(theirs, termios.TCSANOW, mode)
    with subprocess.Popen([NAMED, "command", environment, "logs"], stdout=theirs) as started:
        os.close(theirs)
        said = b""
        with contextlib.suppress(OSError):  # a terminal whose program ended
            while piece := os.read(ours, 1 << 16):
                said += piece
        os.close(ours)
    words = asked.read_text(encoding="utf-8").split()[1:]
    out = io.StringIO()
    monkeypatch.setattr(out, "isatty", lambda: terminal)
    popen = subprocess.Popen

    def fake(command: list[str], *, stdout: int, encoding: str) -> subprocess.Popen[str]:
        assert command[0] == "journalctl"
        return popen([stand_in, *command[1:]], stdout=stdout, encoding=encoding)

    monkeypatch.setattr(subprocess, "Popen", fake)
    with contextlib.redirect_stdout(out):
        code = start.main(["logs"])

    assert (said.decode(), started.returncode) == (out.getvalue(), code)
    assert words == asked.read_text(encoding="utf-8").split()[1:]
    assert ("\x1b[" in said.decode()) is terminal
    assert code == 3
    assert "200 OK" not in out.getvalue()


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
    _journal(stub_program, line + "\n", f"while sleep 0.05; do echo '{line}'; done")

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
        assert _ask(environment, "status", **os.environ).returncode == 7


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "settings", ['[strata]\nmode = "remote"\n', "[strata\n", "[chat]\nno_such_key = 1\n"]
)
def test_python_reads_other_settings_for_the_status(environment: Path, settings: str) -> None:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "config.toml").write_text(settings, encoding="utf-8")

    with _service(json.dumps(STATUS).encode() + b"\n"):
        assert _ask(environment, "status", **os.environ).returncode == 7


@pytest.mark.usefixtures("state")
def test_a_service_that_answers_slowly_is_left_to_python_soon(environment: Path) -> None:
    """Python waits for it again, and longer, so a wait here comes on top."""
    with _service(json.dumps(STATUS).encode() + b"\n", pause=0.05):  # 6 s and more in all
        began = time.monotonic()
        assert _ask(environment, "status", **os.environ).returncode == 7
        assert time.monotonic() - began < 3


@pytest.mark.usefixtures("state")
def test_a_service_with_too_many_waiting_is_left_to_python(environment: Path) -> None:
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

        assert _ask(environment, "status", **os.environ).returncode == 7
