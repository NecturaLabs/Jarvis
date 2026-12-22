"""The Rust program behind `jarvisctl`: what it answers is what Python would, and Python does the
rest in the same process.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`.
"""

import contextlib
import json
import os
import socket
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from jarvis import __version__, contract, paths
from jarvis_host.cli import parser, start

if TYPE_CHECKING:
    from collections.abc import Generator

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
        ["logs"],
        ["logs", "--files", "--follow"],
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


@contextlib.contextmanager
def _service(reply: bytes) -> Generator[None]:
    """The voice service, as far as its control socket: it answers every request with `reply`."""
    paths.runtime_dir().mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_UNIX) as door:
        door.bind(str(paths.runtime_dir() / "control.sock"))
        door.listen()

        def serve() -> None:
            with contextlib.suppress(OSError):
                while True:
                    asking, _ = door.accept()
                    with asking:
                        asked = asking.recv(4096)
                        asking.sendall(reply if asked == b'{"command": "status"}\n' else b"?\n")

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
