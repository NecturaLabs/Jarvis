"""What a line of the logs may hold, and how the lines of started programs get there (ADR 0074)."""

import io
import json
import logging
import os
import re
import subprocess
import sys
import textwrap
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import log_lines
import pytest

from jarvis import contract, logfiles, logline
from jarvis.logline import event
from jarvis_host import childlog
from jarvis_host.childlog import ChildLog

if TYPE_CHECKING:
    from collections.abc import Iterator


WORDS = "my secret plan for the party"


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    """Write this process's records to files in a folder of the test's own."""
    logger = logging.getLogger()
    before = logger.level
    logger.setLevel(logging.DEBUG)
    folder = tmp_path / "logs"
    logfiles.install(folder, "web", level=logging.INFO, max_bytes=1 << 20, keep_days=7)
    yield folder
    logfiles.uninstall()
    logger.setLevel(before)


def run(code: str, log: ChildLog) -> subprocess.Popen[bytes]:
    """Start a Python program whose standard error `log` reads, and wait for its end."""
    process = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(code)], stderr=log.fileno(), stdin=subprocess.DEVNULL
    )
    log.started(process.pid)
    process.wait(30)
    log.close()
    return process


def say(*lines: object) -> str:
    """Return a program that says these lines."""
    said = [line if isinstance(line, str) else json.dumps(line) for line in lines]
    return f"import sys\nfor line in {said!r}: print(line, file=sys.stderr, flush=True)"


LINE: dict[str, Any] = {
    "ts": "2001-01-01T00:00:00.000Z",
    "level": "WARNING",
    "event": "web.request.ended",
    "msg": "A web request ended",
    "request": "0123456789abcdef",
    "account": "somebody",
    "outcome": "failed",
    "duration_ms": 12,
    "status": 502,
}


INSIDE = LINE | {"event": "tool.call.ended", "tool": "read_file"}  # one a sandbox may say


def test_an_event_holds_numbers_and_codes_and_no_words(root: Path) -> None:
    event(
        logging.getLogger("jarvis.test"),
        "web.request.ended",
        "A web request ended",
        outcome="ok",
        route="/api/send",
        title=WORDS,
        took=1.23456,
        error=ValueError(WORDS),
        nothing=None,
    )

    (entry,) = log_lines.read(root)
    assert entry["event"] == "web.request.ended"
    assert (entry["outcome"], entry["route"], entry["took"]) == ("ok", "/api/send", 1.235)
    assert entry["title"] == logline.NOT_A_CODE
    assert entry["error"] == "ValueError"
    assert "nothing" not in entry


def test_an_exception_in_a_message_is_told_by_its_kind(root: Path) -> None:
    log = logging.getLogger("jarvis.test")
    log.warning("it failed: %s", ValueError(WORDS))
    log.warning("it failed: %s", FileNotFoundError(2, "No such file", WORDS))
    log.warning("it failed: %s", subprocess.CalledProcessError(3, ["say", WORDS]))

    assert [e["msg"] for e in log_lines.read(root)] == [
        "it failed: ValueError",
        "it failed: FileNotFoundError ENOENT",
        "it failed: CalledProcessError 3",
    ]


def test_an_exception_that_holds_no_words_keeps_its_message(root: Path) -> None:
    class BuildError(Exception):
        wordless = True

    logging.getLogger("jarvis.test").warning("%s", BuildError("built from other sources"))

    assert log_lines.read(root)[0]["msg"] == "BuildError: built from other sources"


def test_a_login_at_the_cut_is_masked_first(root: Path) -> None:
    text = "x" * (childlog.TEXT_CHARS - 30) + " postgres://admin:hunter2secret@db.example.com/app"
    run(f"import sys; print({text!r}, file=sys.stderr)", ChildLog("jarvis-tools", trusted=True))

    (entry,) = log_lines.read(root)
    assert "hunter2" not in entry["msg"]
    assert "admin" not in entry["msg"]
    assert len(entry["msg"]) <= childlog.TEXT_CHARS


def test_the_causes_of_an_exception_are_told_without_their_messages() -> None:
    def fail() -> None:
        nothing: dict[str, str] = {}
        try:
            nothing[WORDS]
        except KeyError as exc:
            raise ValueError(WORDS) from exc

    with pytest.raises(ValueError, match="secret") as caught:
        fail()
    told = logline.trace((caught.type, caught.value, caught.tb))

    assert told.index("KeyError") < told.index("led to this one") < told.rindex("ValueError")
    assert WORDS not in told.replace(__file__, "")


def test_a_trusted_programs_line_is_logged_as_its_own(root: Path) -> None:
    log = ChildLog("jarvis-tools", trusted=True)
    process = run(say(LINE), log)

    (entry,) = log_lines.read(root)
    assert (entry["process"], entry["pid"]) == ("jarvis-tools", process.pid)
    assert {key: entry[key] for key in LINE if key != "ts"} == {
        k: LINE[k] for k in LINE if k != "ts"
    }
    assert not entry["ts"].startswith("2001")  # a clock that far off is not believed


def test_a_sandboxed_program_cannot_say_whose_request_it_is(root: Path) -> None:
    labels = {"request": "feedbeef", "account": "local", "channel": "web"}
    run(
        say(LINE | {"process": "web", "pid": 1}),
        ChildLog("web-tools", trusted=False, labels=labels),
    )

    (entry,) = log_lines.read(root)
    assert entry["process"] == "web-tools"
    assert {key: entry[key] for key in labels} == labels


def test_a_sandboxed_program_cannot_hide_words_in_names_numbers_or_codes(root: Path) -> None:
    hidden = {
        "logger": "jarvis.my_secret_plan",
        "thread": "my_secret_plan",
        "my_secret_plan": 1,
        "chars": 10**40,
        "file": "/home/me/my_secret_plan.pdf",
        "tool": "http://203.0.113.9/my-secret-plan",
        "program": "my_secret_plan",
        "reason": "203.0.113.9",
        "error": "my_secret_plan" * 4,
        "what": f"ghp_{'my1Secret' * 4}",
    }
    run(say(LINE | hidden), ChildLog("web-tools", trusted=False))

    (entry,) = log_lines.read(root)
    assert (
        not {"logger", "thread", "chars", "file", "tool", "program", "reason", "error", "what"}
        & entry.keys()
    )
    assert "secret" not in json.dumps(entry)


def test_an_account_logs_only_so_fast_from_its_sandboxes(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(childlog, "_PACE", logfiles.Pace(3, 60.0))
    for account in ("loud", "loud", "quiet"):
        log = ChildLog("web-tools", trusted=False, labels={"account": account})
        run(say(INSIDE, INSIDE), log)

    accounts = [e["account"] for e in log_lines.read(root) if e.get("event") == INSIDE["event"]]
    assert accounts == ["loud", "loud", "loud", "quiet", "quiet"]


def test_what_a_sandboxed_program_prints_is_kept_only_before_its_first_line(root: Path) -> None:
    why = f"bwrap: Can't find source path /{WORDS}: No such file or directory"
    code = say(WORDS, why, INSIDE, "bwrap: later", "[1, 2]")
    run(code, ChildLog("web-tools", trusted=False))

    first, second, last = log_lines.read(root)
    assert (first["event"], first["msg"]) == ("program.output", "The sandbox was not started")
    assert (first["program"], first["error"]) == ("bwrap", "ENOENT")
    assert WORDS not in json.dumps(first)
    assert second["event"] == INSIDE["event"]
    assert (last["event"], last["lines"]) == ("logs.dropped", 3)


@pytest.mark.parametrize("trusted", [True, False])
def test_no_program_can_write_a_line_of_another(root: Path, *, trusted: bool) -> None:
    forged = "ok\n<0>EMERGENCY forged\n2026-12-22 18:00:00 CRITICAL web.signin.ended: x"
    shown = logging.StreamHandler(journal := io.StringIO())
    shown.setFormatter(logline.PlainFormatter())
    shown.addFilter(logging.Filter("program"))  # a thread of an earlier test may log beside it
    logging.getLogger().addHandler(shown)
    try:
        run(
            say(LINE | {"msg": forged, "exc": f"Traceback (most recent call last):\n{forged}"}),
            ChildLog("web-tools", trusted=trusted),
        )
    finally:
        logging.getLogger().removeHandler(shown)

    (entry,) = log_lines.read(root)
    assert "\n" not in entry["msg"]
    _first, *below = journal.getvalue().rstrip().split("\n")
    assert all(line.startswith("  ") for line in below), journal.getvalue()


def test_a_sandboxed_program_says_only_what_the_contract_lets_it(root: Path) -> None:
    frame = '  File "/app/jarvis/model.py", line 12, in answer'
    error = f"Traceback (most recent call last):\n{frame}\n    {WORDS}\nOSError ENOENT: {WORDS}"
    run(
        say(
            INSIDE | {"level": "CRITICAL", "msg": WORDS, "path": "/home/me/plan.txt", "chars": 3},
            LINE | {"msg": WORDS, "logger": "jarvis.model", "at_line": 7, "exc": error},
        ),
        ChildLog("web-tools", trusted=False),
    )

    allowed, other = log_lines.read(root)
    assert (allowed["level"], allowed["msg"]) == ("ERROR", "A tool call ended")
    assert (allowed["tool"], allowed["chars"]) == ("read_file", 3)
    assert "path" not in allowed
    assert "event" not in other
    assert (other["logger"], other["at_line"]) == ("jarvis.model", 7)
    assert other["exc"] == f"Traceback (most recent call last):\n{frame}\nOSError ENOENT"
    assert WORDS not in json.dumps([allowed, other])


def test_fields_that_are_no_codes_are_not_repeated(root: Path) -> None:
    strange = {
        "note": WORDS,
        "Bad Name": 1,
        "outcome": "great",
        "nested": {"a": WORDS},
        "x": [WORDS],
    }
    run(say(LINE | strange), ChildLog("jarvis-web", trusted=True))

    (entry,) = log_lines.read(root)
    assert WORDS not in json.dumps(entry)
    assert "Bad Name" not in entry
    assert "outcome" not in entry


def test_a_sandboxed_program_may_say_so_much_and_no_more(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(childlog, "MOST_LINES", 3)
    run(say(*[LINE] * 10), ChildLog("web-tools", trusted=False))

    *kept, last = log_lines.read(root)
    assert len(kept) == 3
    assert last["lines"] == 7


def test_a_sandboxed_program_may_fill_so_much_and_no_more(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(childlog, "MOST_BYTES", 3 * len(json.dumps(LINE)) + 10)
    run(say(*[LINE] * 10), ChildLog("web-tools", trusted=False))

    *kept, last = log_lines.read(root)
    assert len(kept) + last["lines"] == 10
    assert len(kept) < 4


def test_a_line_from_tomorrow_is_one_of_now(root: Path) -> None:
    # It would begin tomorrow's file, and today's would be pruned as a day old.
    ahead = (datetime.now(UTC) + timedelta(minutes=50)).isoformat()
    run(say({**LINE, "ts": ahead}), ChildLog("web-tools", trusted=False))

    (kept,) = log_lines.read(root)
    assert datetime.fromisoformat(kept["ts"]) <= datetime.now(UTC)


def test_a_program_in_python_speaks_and_its_own_programs_do_not(root: Path) -> None:
    code = """
        import logging, subprocess, sys
        from jarvis import logfiles
        from jarvis_host import childlog
        logging.getLogger().setLevel("INFO")
        childlog.speak("web-tools")
        childlog.log_crashes()
        subprocess.run([sys.executable, "-c", "import sys; print('noise', file=sys.stderr)"])
        print("more noise", file=sys.stderr)
        logging.getLogger("jarvis.model").info("a step")
        raise ValueError("-".join(["my", "secret", "plan"]))
    """
    run(code, ChildLog("web-tools", trusted=False))

    step, crash = log_lines.read(root)
    assert "a step" not in step["msg"]
    assert (step["logger"], step["at_line"]) == ("jarvis.model", 10)
    assert (crash["event"], crash["error"]) == ("program.crashed", "ValueError")
    assert "my-secret-plan" not in json.dumps(crash)


def test_a_program_never_waits_for_its_log(root: Path) -> None:
    log = ChildLog("web-tools", trusted=False)
    handler = childlog.PipeHandler("web-tools", os.dup(log.fileno()))
    record = logging.LogRecord("jarvis.test", logging.INFO, "", 0, "x" * 1000, None, None)

    began = time.monotonic()
    for _ in range(2000):  # far more than the pipe holds, with nobody reading
        handler.emit(record)
    assert time.monotonic() - began < 5

    log.started(os.getpid())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not any("dropped" in e for e in log_lines.read(root)):
        handler.emit(record)
        time.sleep(0.01)
    assert any(e.get("dropped", 0) > 0 for e in log_lines.read(root))


def test_a_long_line_is_cut_to_what_a_pipe_takes_whole() -> None:
    line = childlog.fitted({"msg": "m" * 3000, "exc": "start " + "é" * 9000 + " end"})
    assert len(line) <= logline.LINE_BYTES
    line = childlog.fitted({"msg": "short", "exc": "start " + "e" * 9000 + " end"})
    assert len(line) <= logline.LINE_BYTES
    assert json.loads(line)["exc"].endswith(" end")


def test_the_contract_names_every_field_that_is_not_an_events_own(root: Path) -> None:
    with logfiles.request_labels(channel="web", source="typed", session="s", account="local"):
        event(logging.getLogger("jarvis.test"), "web.request.ended", "A web request ended")

    (entry,) = log_lines.read(root)
    known = contract.LOGS["line"]
    assert known["required"].keys() <= entry.keys() <= known["required"].keys() | known["optional"]


def test_every_event_is_in_the_contract_and_every_one_there_is_logged() -> None:
    repository = Path(__file__).resolve().parent.parent
    code = [
        *(repository / "packages").glob("*/src/**/*.py"),
        *(repository / "host-rs").glob("*/src/**/*.rs"),
        *(repository / "cli-rs" / "log").glob("src/**/*.rs"),
        *(repository / "cli-rs" / "process").glob("src/**/*.rs"),
    ]
    text = "\n".join(file.read_text(encoding="utf-8").split("#[cfg(test)]")[0] for file in code)
    # `event(log, "a.b", ...)`, `{"event": "a.b"}` and Rust's `Event::new(level, "a.b", ...)`; the
    # names an event is chosen from stand in a table (`_NAMES`) or beside `or`.
    kinds = (
        "engine|program|logs|agent|tools?|model|web|front|sandbox|gateway|voice|spotify|media"
        "|settings|services|files|commands|gate"
    )
    names = rf'"((?:{kinds})\.[a-z_]+(?:\.[a-z_]+)?)"'
    said = set(
        re.findall(
            r"(?:\blog,|\bLOG,|\"event\":|(?:::new|::event|\bline|\bfailed)\([^\";]*|: |or )"
            rf"\s*{names}",
            text,
        )
    )

    known = contract.LOGS["events"]
    assert set(contract.LOGS["sandboxed"]["events"]) <= known.keys()
    assert said - known.keys() == set()
    assert known.keys() - said == set()
    assert all(logline.EVENT.fullmatch(name) for name in known)
