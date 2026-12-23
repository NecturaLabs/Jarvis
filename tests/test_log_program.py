"""The log files Rust writes, beside those Python writes for the same lines, and both at once.

Runs with the example of `host-rs/logs`:
`JARVIS_LOG_PROGRAM=<host-rs target>/release/examples/written`.
"""

import collections
import contextlib
import json
import logging
import os
import re
import resource
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Self

import pytest
from ctl_cases import NAMED, ask_program, environment

from jarvis import contract, logfiles, logread, paths
from jarvis.logline import event
from jarvis_host import cli
from jarvis_host.childlog import ChildLog

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from types import TracebackType

PROGRAM: Final = os.environ.get("JARVIS_LOG_PROGRAM", "")
MIB: Final = 1 << 20
pytestmark = [
    pytest.mark.skipif(not PROGRAM, reason="needs the example of host-rs/logs"),
    pytest.mark.usefixtures("_no_handler"),
]
__all__ = ["environment"]  # a fixture
# A key's shape, made here so that no scanner takes this file for a leak.
KEY: Final = "ghp_" + "a1B2" * 9


class Rust:
    """The example program, which writes to the logs in `state` as it is told."""

    def __init__(self, state: Path, process: str = "web", settings: str = "", **env: str) -> None:
        clean = {name: value for name, value in os.environ.items() if name != "JARVIS_LOG_LEVEL"}
        self.program = subprocess.Popen(
            [PROGRAM, str(state), process, settings and f"[logging]\n{settings}"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**clean, **env},
            text=True,
            restore_signals=False,  # a file at its limit is an error then, and no signal
        )
        self.pid = self.program.pid

    def ask(self, **what: object) -> int:
        """Do one thing, and return the answer."""
        assert self.program.stdin is not None
        assert self.program.stdout is not None
        self.program.stdin.write(json.dumps(what) + "\n")
        self.program.stdin.flush()
        return int(self.program.stdout.readline())

    def line(self, said: object, **labels: str) -> None:
        self.ask(do="line", line=said if isinstance(said, str) else json.dumps(said), labels=labels)

    def close(self) -> str:
        """End the program, and return what it said on its standard error."""
        _, error = self.program.communicate(timeout=60)
        assert self.program.returncode == 0, error
        return error

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        if self.program.poll() is None:
            self.program.communicate(timeout=60)


@pytest.fixture(name="_no_handler")
def _fresh_logger() -> Iterator[None]:
    root = logging.getLogger()
    before = root.level
    root.setLevel(logging.INFO)
    yield
    logfiles.uninstall()
    root.setLevel(before)


def installed(root: Path, *, file_mb: int = 10, total_mb: int = 500) -> None:
    logfiles.install(
        root,
        "web",
        level=logging.INFO,
        max_bytes=file_mb * MIB,
        keep_days=7,
        max_total=total_mb * MIB,
    )


def python_takes(lines: list[object], pid: int, **labels: str) -> None:
    """Have Python log the lines as those of a program it started and trusts."""
    with ChildLog("web", trusted=True, labels=labels) as log:
        end = os.dup(log.fileno())
        os.set_blocking(end, True)  # nothing may be dropped here
        log.started(pid)
        with os.fdopen(end, "w", encoding="utf-8") as pipe:
            for said in lines:
                pipe.write((said if isinstance(said, str) else json.dumps(said)) + "\n")
    for thread in threading.enumerate():
        if thread.name == "jarvis-log-web":
            thread.join(30)


def today() -> date:
    return datetime.now().astimezone().date()


def now(back: float = 0) -> str:
    then = datetime.now(UTC) - timedelta(seconds=back)
    return then.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.jsonl"))


def text(root: Path) -> str:
    return "".join(file.read_text(encoding="utf-8") for file in files(root))


def strange_lines() -> list[dict[str, Any]]:
    """Return lines with everything in them that is kept, changed, cut or left out."""
    whole = {
        "ts": now(5),
        "level": "WARNING",
        "event": "web.request.ended",
        "msg": "A web request ended",
        "request": "0123abcd",
        "session": "20261222-180405-a1b2c3",
        "account": "local",
        "channel": "web",
        "source": "typed",
        "logger": "jarvis_host.webchat",
        "outcome": "failed",
        "error": "ConnectError",
        "duration_ms": 412,
        "part": 1.23456,
        "small": 0.00001,
        "less": -7,
        "resumed": True,
        "route": "/api/send",
    }
    odd: list[dict[str, Any]] = [
        {"msg": f"a key {KEY} and password=hunter22 in it"},
        {"msg": "https://me:secret@example.com/x"},
        {"msg": "two\nlines\tand\x07a\x1b[31mcolour\u2028end\u202e"},
        {"msg": "ghp_" + "a1B2" * 4 + "\u200b" + "a1B2" * 5},
        {"msg": "ü" * 700},
        {"msg": "x" * 480 + " " + KEY},
        {"msg": "x" * 491 + " " + KEY},  # too little is left of it to be known as one
        {"msg": 'said "so" \\ and 🐦'},
        {"level": "LOUD"},
        {"level": "CRITICAL"},
        {"level": "DEBUG"},
        {"event": "words that are no name"},
        {"event": "one"},
        {"event": "a.b.c.d.e.f"},
        {"event": "a.b.c.d.e"},
        {"request": "NOTHEX00"},
        {"request": "0" * 33},
        {"account": "two words", "channel": "", "source": None},
        {"outcome": "herons"},
        {"outcome": None, "error": "what the user asked"},
        {"error": "a" * 97, "route": "é", "list": [1], "nothing": None, "of": {"a": 1}},
        {"Upper": 1, "with-dash": 1, "a" * 33: 1, "_a": 1, "9a": 1, "a" * 32: 1},
        {f"f{number}": number for number in range(40)},
        {"exc": f'Traceback (most recent call last):\n  File "a.py"\nValueError {KEY}'},
        {"exc": "x" * 9000},
        {"process": "other", "pid": 1},
        {"ts": now(4000)},
        {"ts": now(-4000)},
        {"ts": "noon"},
        {"dropped": 3},
        {"thread": "a thread", "logger": "a logger"},
        {"big": 2**53 + 1, "large": 1e300, "tiny": 5e-324, "zero": -0.0, "whole": 3.0},
    ]
    return [whole, *({**whole, **said} for said in odd)]


def test_a_line_is_the_one_python_writes_byte_for_byte(tmp_path: Path) -> None:
    lines = [{"thread": "MainThread", **said} for said in strange_lines()]
    with Rust(tmp_path / "rust") as rust:
        for said in lines:
            rust.line(said)
        rust.close()
    installed(tmp_path / "python")
    python_takes(list(lines), rust.pid)

    ours, theirs = (
        text(root).splitlines() for root in (tmp_path / "rust" / "logs", tmp_path / "python")
    )
    kept = [said for said in lines if said["level"] != "DEBUG"]
    for said, *both in zip(kept, ours, theirs, strict=True):
        # A time that is not believed is the one of now.
        of_now = r'^\{"ts": "[^"]+"' if said["ts"] != lines[0]["ts"] else "^$"
        mine, other = (re.sub(of_now, "", line) for line in both)
        assert mine == other
    assert "ghp_" not in text(tmp_path / "rust" / "logs")
    assert "hunter22" not in text(tmp_path / "rust" / "logs")


@pytest.mark.parametrize("zone", ["TST-2", "TST+9:30", "UTC"])
def test_an_event_has_the_fields_of_pythons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zone: str
) -> None:
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    with Rust(tmp_path / "rust") as rust:
        labels = {"channel": "ask", "source": "typed", "account": "local"}
        rust.ask(do="events", count=1, pad="x", labels=labels)
        rust.close()
    installed(tmp_path / "python")
    with logfiles.request_labels(request="0123abcd", **labels):
        event(
            logging.getLogger("jarvis.test"),
            "tool.call.ended",
            "A tool call ended",
            outcome="ok",
            calls=0,
            what="x",
        )
    monkeypatch.undo()
    time.tzset()

    (ours,), (theirs,) = (
        logread.read(root) for root in (tmp_path / "rust" / "logs", tmp_path / "python")
    )
    assert ours["ts"][-6:] == theirs["ts"][-6:]
    assert ours["pid"] == rust.pid
    for one in (ours, theirs):
        for own in ("ts", "pid", "thread"):
            one.pop(own, None)
    assert theirs.pop("logger") == "jarvis.test"  # a line of Rust has its event for that
    assert ours == theirs


def test_files_are_begun_named_and_shut_as_pythons(tmp_path: Path) -> None:
    ours, theirs = tmp_path / "rust" / "logs", tmp_path / "python"
    pad = "x" * 90
    lines: list[object] = [
        {"ts": now(1), "level": level, "event": "a.b", "msg": "y" * 400, "thread": "t"}
        | {"request": "0123abcd", "account": account}
        | {f"f{number}": pad for number in range(20)}
        for account, level, count in (
            ("one", "INFO", 300),
            ("one", "ERROR", 300),
            ("two", "INFO", 150),
            ("", "INFO", 300),
        )
        for _ in range(count)
    ]
    for root in (ours, theirs):
        root.mkdir(parents=True, mode=0o755)
        old = root / "2020-01-01"
        old.mkdir()
        (old / "a.jsonl").write_text("x")
        week = root / (today() - timedelta(days=6)).isoformat()
        week.mkdir()
        (week / "a-web.jsonl").write_bytes(b"x" * 9 * MIB)
        (week / "b-web.jsonl").write_bytes(b"x" * MIB)
        (root / "mine").mkdir()
    umask = os.umask(0)
    try:
        with Rust(tmp_path / "rust", settings="max_file_mb = 1\nmax_total_mb = 10") as rust:
            for said in lines:
                rust.line(said)
            rust.close()
        installed(theirs, file_mb=1, total_mb=10)
        python_takes(lines, rust.pid)
    finally:
        os.umask(umask)

    def seen(root: Path) -> list[tuple[str, int, list[str]]]:
        found = []
        for path in sorted(root.rglob("*")):
            name = re.sub(r"^\d\d-\d\d-\d\d(\.\d{3})?-", "", path.name)
            # The program's own words that a limit was reached have the time and `logger`.
            texts = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
            kept = [
                re.sub(r'"(?:ts|pid|logger)": (?:"[^"]*"|\d+), ', "", text)
                if "logs.full" in text
                else text
                for text in texts
                if path.suffix == ".jsonl"
            ]
            found.append((name, stat.S_IMODE(path.stat().st_mode), kept))
        return found

    assert seen(ours) == seen(theirs)
    assert [stat.S_IMODE(path.stat().st_mode) for path in (ours, files(ours)[-1])] == [0o700, 0o600]
    assert not (ours / "2020-01-01").exists()
    assert "logs.full" in text(ours)
    assert len(files(ours)) > 2


@pytest.mark.parametrize("times", [1, 2])
def test_a_day_past_its_limit_takes_as_much_as_pythons(tmp_path: Path, times: int) -> None:
    roots = [tmp_path / "rust" / "logs", tmp_path / "python"]
    for root in roots:
        folder = root / today().isoformat()
        folder.mkdir(parents=True)
        with (folder / "00-00-00-a.jsonl").open("wb") as file:
            file.truncate(times * 10 * MIB)
    lines: list[object] = [
        {"ts": now(), "level": level, "msg": "It ended"} for level in ("INFO", "WARNING", "ERROR")
    ]
    with Rust(tmp_path / "rust", settings="max_total_mb = 10") as rust:
        for said in lines:
            rust.line(said)
        rust.close()
    installed(roots[1], total_mb=10)
    python_takes(lines, rust.pid)

    levels = [
        [json.loads(line)["level"] for line in files(root)[-1].read_text().splitlines()]
        for root in roots
    ]
    assert levels[0] == levels[1] == ["WARNING"] + (["WARNING", "ERROR"] if times == 1 else [])


# One of several programs that log as fast as they can: `<logs> <number of lines>`.
_CROWD = """
import logging, sys
from pathlib import Path
from jarvis import logfiles
from jarvis.logline import event
room = {"max_bytes": 1 << 20, "keep_days": 7, "max_total": 500 << 20}
logfiles.install(Path(sys.argv[1]), "web", level=20, **room)
logging.getLogger().setLevel(20)
with logfiles.request_labels(channel="web", source="typed", request="0123abcd"):
    for number in range(int(sys.argv[2])):
        log = logging.getLogger("jarvis.test")
        event(log, "tool.call.ended", "A tool call ended", calls=number, what="p" * 90)
"""
LINES: Final = 20000


def test_programs_of_both_languages_write_at_once_and_lose_nothing(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    old = [root / (today() - timedelta(days=days)).isoformat() for days in range(7, 60)]
    code = [sys.executable, "-c", _CROWD, str(root), str(LINES)]
    python = [subprocess.Popen(code) for _ in range(2)]
    rust = [Rust(tmp_path, settings="max_file_mb = 1") for _ in range(2)]
    for one in rust:
        assert one.program.stdin is not None
        asked = {"do": "events", "threads": 4, "count": LINES // 4, "pad": "r" * 90}
        one.program.stdin.write(json.dumps(asked) + "\n")
        one.program.stdin.flush()
    made = 0
    # There is always something to clean up.
    while any(program.poll() is None for program in python):
        for folder in old:
            with contextlib.suppress(FileNotFoundError, FileExistsError):  # cleaned up meanwhile
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f"{made}.jsonl").write_text("x")
        made += 1
        time.sleep(0.05)
    assert [program.wait() for program in python] == [0, 0]
    assert [program.close() for program in rust] == ["", ""]

    found: collections.Counter[tuple[int, int]] = collections.Counter()
    parts: collections.Counter[int] = collections.Counter()
    for file in (root / today().isoformat()).iterdir():
        assert re.fullmatch(r"\d\d-\d\d-\d\d(\.\d{3})?-web\.jsonl", file.name)
        assert file.stat().st_size <= MIB
        whose = set()
        for line in file.read_bytes().splitlines(keepends=True):
            assert line.endswith(b"\n")
            entry = json.loads(line)
            found[entry["pid"], entry["calls"]] += 1
            whose.add(entry["pid"])
        assert len(whose) == 1
        parts[whose.pop()] += 1
    pids = [program.pid for program in (*python, *rust)]
    assert found == {(pid, number): 1 for pid in pids for number in range(LINES)}
    assert min(parts[pid] for pid in pids) > 1
    assert made > 1


@pytest.mark.usefixtures("host_namespace")
def test_jarvisctl_logs_reads_both(environment: Path, capfd: pytest.CaptureFixture[str]) -> None:
    root = paths.logs_dir()
    with Rust(root.parent, process="ask") as rust:
        rust.ask(do="events", count=2, labels={"channel": "ask", "source": "typed"})
        rust.close()
    installed(root)
    with logfiles.request_labels(channel="web", source="typed", request="0123abcd"):
        event(logging.getLogger("jarvis.test"), "tool.call.ended", "A tool call ended", calls=9)
    logfiles.uninstall()

    capfd.readouterr()
    assert cli.main(["logs", "--request", "0123"]) == 0
    said = capfd.readouterr().out
    assert said.count("[ask request 0123abcd ask/typed]") == 2
    assert said.count("[web request 0123abcd web/typed") == 1
    if NAMED:
        answer = ask_program(environment, "logs", "--request", "0123")
        assert (answer.stdout, answer.returncode) == (said, 0)


def test_a_disk_that_takes_only_a_part_leaves_whole_lines(tmp_path: Path) -> None:
    said = {"msg": "A thing ended", "event": "a.b"}
    with Rust(tmp_path) as rust:
        rust.line(said)
        (first,) = files(tmp_path / "logs")
        size = first.stat().st_size
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.prlimit(rust.pid, resource.RLIMIT_FSIZE, (size + 20, hard))
        rust.line(said)
        assert first.stat().st_size == size
        resource.prlimit(rust.pid, resource.RLIMIT_FSIZE, (soft, hard))
        rust.line(said)
        error = rust.close()
    entries = [json.loads(line) for line in text(tmp_path / "logs").splitlines()]
    assert [entry.get("dropped") for entry in entries] == [None, 1]
    assert error.count("could not write the log files in") == 1


def test_the_level_is_the_environments_then_the_settings(tmp_path: Path) -> None:
    for name, settings, kept in (
        ("", 'level = "error"', 1),
        ("debug", 'level = "error"', 4),
        ("critical", "", 0),
        ("loud", 'level = "warning"', 2),
    ):
        state = tmp_path / (name or "none")
        with Rust(state, settings=settings, JARVIS_LOG_LEVEL=name) as rust:
            for level in ("DEBUG", "INFO", "WARNING", "ERROR"):
                rust.line({"level": level, "msg": "It ended"})
            error = rust.close()
        assert len(text(state / "logs").splitlines()) == kept
        assert ("JARVIS_LOG_LEVEL=LOUD is not a log level" in error) == (name == "loud")


def test_what_is_no_line_is_counted(tmp_path: Path) -> None:
    with Rust(tmp_path) as rust:
        for said in ("words", "[1]", '{"msg": ', '{"msg": "It ended"}'):
            rust.line(said)
        rust.close()
    (entry,) = [json.loads(line) for line in text(tmp_path / "logs").splitlines()]
    assert entry["dropped"] == 3


def test_a_full_model_log_moves_as_python_moves_it(tmp_path: Path) -> None:
    files_contract = contract.LOGS["files"]
    log = tmp_path / files_contract["model_log"]
    log.write_bytes(b"x" * files_contract["model_log_bytes"] + b"end\n")
    with Rust(tmp_path) as rust:
        assert rust.ask(do="move") == 1
        assert rust.ask(do="move") == 0
        rust.close()
    assert log.read_bytes() == b""
    (kept,) = (tmp_path / "logs").rglob("*-strata.log")
    assert kept.stat().st_size == files_contract["model_log_bytes"]
    (entry,) = logread.read(tmp_path / "logs")
    assert (entry["event"], entry["bytes"]) == ("logs.model_log_moved", kept.stat().st_size + 4)
    assert files_contract["folder"] == paths.logs_dir().name
    assert files_contract["model_log"] == paths.strata_log_file().name
