"""The audit log's lines, digests, expiry and older logs: the same from Python as from Rust.

`contracts/cases/audit.json` holds the events, the logs before and the logs after. The Rust test of
the same file is in `cli-rs/local/src/auditlog.rs`.
"""

import functools
import json
import operator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from jarvis import audit
from jarvis.config import PrivacyConfig

CASES = json.loads(Path("contracts/cases/audit.json").read_text(encoding="utf-8"))
NOW = datetime.fromisoformat(CASES["now"])


def _record(log: audit.AuditLog, event: dict[str, Any]) -> None:
    log.record(event["event"], **{name: value for name, value in event.items() if name != "event"})


@pytest.mark.parametrize("words", ["full", "digest"])
def test_events_are_written_as_the_shared_cases_say(tmp_path: Path, words: str) -> None:
    path = tmp_path / "audit.jsonl"
    privacy = PrivacyConfig.model_validate({"audit_text": words})
    log = audit.AuditLog(path, privacy=privacy, clock=lambda: NOW)
    for case in CASES["events"]:
        _record(log, case["event"])

    written = [json.loads(line) for line in path.read_text(encoding="ascii").splitlines()]
    assert written == [case[words] for case in CASES["events"]]


@pytest.mark.parametrize("case", CASES["times"], ids=operator.itemgetter("line"))
def test_the_time_of_an_event_is_read_as_the_shared_cases_say(
    tmp_path: Path, case: dict[str, Any]
) -> None:
    older = tmp_path / "audit.jsonl.1"
    when = datetime.fromisoformat(case["when"]) if case["when"] else None
    # An event stays until the moment it is a day old. One without a time stays for good.
    for late, stays in ((timedelta(0), True), (timedelta(microseconds=1), when is None)):
        older.write_text(case["line"] + "\n", encoding="utf-8")
        now = (when or NOW) + timedelta(days=1) + late
        log = audit.AuditLog(
            tmp_path / "audit.jsonl",
            privacy=PrivacyConfig(keep_days=1),
            clock=functools.partial(lambda at: at, now),
        )
        log.expire()
        assert older.exists() == stays


@pytest.mark.parametrize("case", CASES["logs"], ids=operator.itemgetter("what"))
def test_logs_expire_and_move_aside_as_the_shared_cases_say(
    tmp_path: Path, case: dict[str, Any]
) -> None:
    for name, lines in case["before"].items():
        (tmp_path / name).write_text(lines, encoding="utf-8")
    log = audit.AuditLog(
        tmp_path / "audit.jsonl",
        case.get("log_bytes", audit.MAX_BYTES),
        privacy=PrivacyConfig(keep_days=case["keep_days"]),
        clock=lambda: NOW,
    )
    if event := case.get("add"):
        _record(log, event)
    else:
        log.expire()

    after = {file.name: file.read_text(encoding="utf-8") for file in tmp_path.iterdir()}
    assert {name: _events(lines) for name, lines in after.items()} == {
        name: _events(lines) for name, lines in case["after"].items()
    }


def _events(lines: str) -> list[object]:
    """The events of a log, and the lines nobody can read as they are."""
    read: list[object] = []
    for line in lines.splitlines():
        try:
            read.append(json.loads(line))
        except ValueError:
            read.append(line)
    return read


@pytest.mark.parametrize("case", CASES["last"], ids=operator.itemgetter("what"))
def test_the_newest_event_is_found_as_the_shared_cases_say(
    tmp_path: Path, case: dict[str, Any]
) -> None:
    for name, lines in case["before"].items():
        (tmp_path / name).write_text(lines, encoding="utf-8")

    assert audit.last_event(tmp_path / "audit.jsonl", **case["wanted"]) == case["found"]
