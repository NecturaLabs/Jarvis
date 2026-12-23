"""The audit log: private, one ASCII JSON line per event, bounded, never why a turn fails."""

import ast
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import pathlib
import stat
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from jarvis import audit
from jarvis.audit import AuditLog
from jarvis.config import PrivacyConfig

if TYPE_CHECKING:
    import pytest


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="ascii").splitlines()]


def test_each_event_is_one_json_line_with_a_timestamp(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "state" / "audit.jsonl")

    log.record("request", text="pause", origin="owner_speech")
    log.record("reply", text="Paused it.")

    first, second = _lines(tmp_path / "state" / "audit.jsonl")
    assert (first["event"], first["text"], first["origin"]) == ("request", "pause", "owner_speech")
    assert second["event"] == "reply"
    assert isinstance(first["ts"], str)


def test_the_log_and_its_folder_are_private(tmp_path: Path) -> None:
    path = tmp_path / "state" / "audit.jsonl"

    AuditLog(path).record("request", text="pause")

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_an_existing_readable_log_is_made_private(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text("", encoding="ascii")
    path.chmod(0o644)

    AuditLog(path).record("request", text="pause")

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_text_that_cannot_be_encoded_is_still_recorded(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"

    AuditLog(path).record("tool_result", text="half an emoji \ud800", args={"query": "\udfff"})

    (entry,) = _lines(path)
    assert entry["text"] == "half an emoji \ud800"


def test_line_separators_in_outside_text_do_not_split_a_record(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"

    AuditLog(path).record("tool_result", text="one\u2028two\u2029three\u0085four")

    assert len(path.read_text(encoding="ascii").splitlines()) == 1


def test_a_log_that_cannot_be_written_does_not_fail_the_caller(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = tmp_path / "audit.jsonl"
    blocked.mkdir()

    with caplog.at_level(logging.ERROR, logger="jarvis.audit"):
        AuditLog(blocked).record("tool_call", op="spotify_pause")

    assert "spotify_pause" in caplog.text


def test_a_log_locked_too_long_is_not_waited_for_and_the_event_goes_to_the_service_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text("", encoding="ascii")
    holder = os.open(path, os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        with caplog.at_level(logging.ERROR, logger="jarvis.audit"):
            AuditLog(path, lock_wait_s=0.05).record("tool_call", op="spotify_pause")
        assert time.monotonic() - started < 5.0
    finally:
        os.close(holder)

    assert "spotify_pause" in caplog.text
    assert not path.read_text(encoding="ascii")


def test_a_value_json_cannot_hold_is_recorded_as_text(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"

    AuditLog(path).record("tool_call", args={1: {2, 3}})

    (entry,) = _lines(path)
    assert entry["event"] == "tool_call"


def test_a_full_log_is_rotated_once_and_keeps_writing(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, max_bytes=400, generations=1)

    for number in range(20):
        log.record("request", text=f"request number {number}")

    older = path.with_name("audit.jsonl.1")
    assert older.exists()
    assert stat.S_IMODE(older.stat().st_mode) == 0o600
    assert path.stat().st_size <= 400
    assert _lines(path)[-1]["text"] == "request number 19"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["audit.jsonl", "audit.jsonl.1"]


def test_without_a_path_events_stay_in_memory() -> None:
    log = AuditLog(None)

    log.record("request", text="pause")

    assert [e["event"] for e in log.events] == ["request"]


def test_tags_go_on_every_event_and_cannot_be_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, tags={"via": "chat"})

    log.record("request", text="pause")
    log.record("reply", text="Paused.", via="voice")

    entries = [json.loads(line) for line in path.read_text().splitlines()]
    assert [entry["via"] for entry in entries] == ["chat", "chat"]


def test_a_full_log_keeps_five_older_generations(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, max_bytes=200)

    for number in range(60):
        log.record("request", text=f"request number {number:02}")

    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["audit.jsonl", *(f"audit.jsonl.{n}" for n in range(1, 6))]
    numbers = [
        int(str(entry["text"]).rsplit(" ", 1)[1])
        for generation in (5, 4, 3, 2, 1)
        for entry in _lines(path.with_name(f"audit.jsonl.{generation}"))
    ] + [int(str(entry["text"]).rsplit(" ", 1)[1]) for entry in _lines(path)]
    assert numbers == list(range(numbers[0], 60))  # oldest first, nothing lost between them
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in tmp_path.iterdir())


def test_an_event_written_by_another_process_during_rotation_does_not_lose_this_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "audit.jsonl"
    rotating = AuditLog(path, max_bytes=300, generations=3)
    other = AuditLog(path, max_bytes=300, generations=3)  # another Jarvis process, own lock
    rotating.record("request", text="x" * 150)
    replace = pathlib.Path.replace

    def replace_then_other_writes(source: Path, target: Path) -> Path:
        moved = replace(source, target)
        if source == path:  # the full log moved aside, before the new one is opened
            other.record("reply", text="from the other process")
        return moved

    monkeypatch.setattr(pathlib.Path, "replace", replace_then_other_writes)

    rotating.record("tool_call", text="the call that rotated")

    assert [entry["event"] for entry in _lines(path.with_name("audit.jsonl.1"))] == ["request"]
    assert sorted(str(entry["event"]) for entry in _lines(path)) == ["reply", "tool_call"]


def test_writers_in_several_processes_lose_nothing_and_rotate_each_full_log_once(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.jsonl"
    writers = [AuditLog(path, max_bytes=2000, generations=40) for _ in range(4)]

    def write(number: int) -> None:
        for count in range(150):
            writers[number].record("request", text=f"{number}-{count:03}")

    threads = [threading.Thread(target=write, args=(number,)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    files = [path, *(path.with_name(f"audit.jsonl.{n}") for n in range(1, 41))]
    texts = [str(entry["text"]) for file in files if file.exists() for entry in _lines(file)]
    assert sorted(texts) == sorted(f"{n}-{c:03}" for n in range(4) for c in range(150))
    assert all(file.stat().st_size <= 2000 for file in files if file.exists())


def test_a_log_filled_by_others_while_one_writer_rotated_is_rotated_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under load, other writers could fill the new log before the rotating writer reopened it;
    its line then went in without a size check, past `max_bytes`."""

    def clock() -> datetime:
        return datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)

    path = tmp_path / "audit.jsonl"
    limit = 400
    rotating = AuditLog(path, max_bytes=limit, generations=5, clock=clock)
    other = AuditLog(path, max_bytes=limit, generations=5, clock=clock)
    rotating.record("request", text="first")
    line = path.stat().st_size  # every line here is as long: same clock, event and text lengths
    firsts = 1
    while path.stat().st_size + line <= limit:
        rotating.record("request", text="first")
        firsts += 1
    real = rotating._rotate  # the step the race falls in
    others = limit // line

    def rotate_then_others_fill(target: Path) -> None:
        monkeypatch.setattr(rotating, "_rotate", real)  # once: the race, then as ever
        real(target)
        for _ in range(others):  # the new log is full before this writer reopens it
            other.record("request", text="other")

    monkeypatch.setattr(rotating, "_rotate", rotate_then_others_fill)
    rotating.record("request", text="lated")

    files = [path, *(path.with_name(f"audit.jsonl.{n}") for n in range(1, 6))]
    assert all(file.stat().st_size <= limit for file in files if file.exists())
    texts = [str(entry["text"]) for file in files if file.exists() for entry in _lines(file)]
    assert sorted(texts) == sorted(["first"] * firsts + ["other"] * others + ["lated"])


def test_a_watcher_gets_the_events_recorded_while_it_watches_and_no_others() -> None:
    log = AuditLog(None)
    seen: list[str] = []

    def watch(entry: dict[str, object]) -> None:
        seen.append(str(entry["event"]))
        if entry["event"] == "bad":
            raise RuntimeError("a front end failed")

    log.record("before")
    with log.watching(watch):
        log.record("during")
        log.record("bad")  # a failing watcher costs no event
        log.record("after_bad")
    log.record("after")

    assert seen == ["during", "bad", "after_bad"]
    assert [e["event"] for e in log.events] == ["before", "during", "bad", "after_bad", "after"]


def test_a_token_is_masked_in_the_file_and_for_a_watcher(tmp_path: Path) -> None:
    token = "sk-proj-" + "Zx9" * 12
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    seen: list[dict[str, object]] = []

    with log.watching(seen.append):
        log.record("tool_result", text=f"key={token}", args={"lines": [token]}, ok=True)

    assert token not in path.read_text(encoding="ascii")
    assert token not in json.dumps(seen)
    (entry,) = _lines(path)
    assert entry["ok"] is True
    assert "[redacted]" in str(entry["text"])


# --- what the log keeps: how long, and as words or as digests ---------------------------------


class _Moving:
    """A clock the test moves."""

    def __init__(self) -> None:
        super().__init__()
        self.now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **span: float) -> None:
        self.now += timedelta(**span)


def _keep(days: int, words: Literal["full", "digest"] = "full") -> PrivacyConfig:
    return PrivacyConfig(keep_days=days, audit_text=words)


def _texts(path: Path) -> list[object]:
    return [row.get("text") for row in _lines(path)]


def _files(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def test_the_events_carry_the_clocks_time(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"

    AuditLog(path, clock=_Moving()).record("request", text="one")

    assert _lines(path)[0]["ts"] == "2026-11-01T12:00:00+00:00"


def _spread_over_ten_day_steps(path: Path, clock: _Moving) -> None:
    """Write `d0`, `d10`, `d20` and `d30`, each its own generation (the cap is one byte)."""
    log = AuditLog(path, max_bytes=1, clock=clock)
    for day in (0, 10, 20, 30):
        log.record("request", text=f"d{day}")
        clock.advance(days=10)
    clock.advance(days=-10)  # it is day 30 now


def test_expiring_deletes_the_generations_older_than_the_days_kept(tmp_path: Path) -> None:
    clock = _Moving()
    path = tmp_path / "audit.jsonl"
    _spread_over_ten_day_steps(path, clock)
    clock.advance(days=15)  # day 45: the day 15 events and older are past 30 days

    AuditLog(path, privacy=_keep(30), clock=clock).expire()

    assert _files(tmp_path) == ["audit.jsonl", "audit.jsonl.1"]
    assert _texts(path) == ["d30"]
    assert _texts(tmp_path / "audit.jsonl.1") == ["d20"]


def test_an_event_goes_once_it_is_older_than_the_days_kept_to_the_second(tmp_path: Path) -> None:
    clock = _Moving()
    path = tmp_path / "audit.jsonl"
    writer = AuditLog(path, clock=clock)
    writer.record("request", text="edge")
    clock.advance(seconds=1)
    writer.record("request", text="after")
    clock.advance(days=7)  # "edge" is 7 days and 1 second old, "after" exactly 7 days

    AuditLog(path, privacy=_keep(7), clock=clock).expire()

    assert _texts(tmp_path / "audit.jsonl.1") == ["after"]
    assert not path.exists()


def test_a_generation_keeps_its_newer_events_and_loses_the_older(tmp_path: Path) -> None:
    clock = _Moving()
    path = tmp_path / "audit.jsonl"
    writer = AuditLog(path, clock=clock)
    writer.record("request", text="old")
    clock.advance(days=20)
    writer.record("request", text="newer")
    clock.advance(days=20)  # "old" is 40 days old, "newer" 20
    path.write_text(path.read_text(encoding="ascii") + "not json\n", encoding="ascii")

    AuditLog(path, privacy=_keep(30), clock=clock).expire()

    moved = tmp_path / "audit.jsonl.1"
    assert [row.get("text") for row in _lines_skipping_damage(moved)] == ["newer"]
    assert "not json" in moved.read_text(encoding="ascii")  # an event without a time stays
    assert stat.S_IMODE(moved.stat().st_mode) == 0o600


def _lines_skipping_damage(path: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for line in path.read_text(encoding="ascii").splitlines():
        with contextlib.suppress(ValueError):
            rows.append(json.loads(line))
    return rows


def test_a_current_log_with_an_old_first_event_is_moved_aside_not_rewritten(
    tmp_path: Path,
) -> None:
    # A window following the log reads a rewritten file from its start again; a log moved aside
    # and started anew is what it already knows how to follow.
    clock = _Moving()
    path = tmp_path / "audit.jsonl"
    AuditLog(path, clock=clock).record("request", text="old")
    clock.advance(days=40)
    AuditLog(path, clock=clock).record("request", text="new")

    AuditLog(path, privacy=_keep(30), clock=clock).expire()

    assert not path.exists()  # the next event starts a new log
    assert _texts(tmp_path / "audit.jsonl.1") == ["new"]


def test_a_current_log_whose_first_event_is_fresh_is_left_alone(tmp_path: Path) -> None:
    clock = _Moving()
    path = tmp_path / "audit.jsonl"
    AuditLog(path, clock=clock).record("request", text="fresh")
    before = path.stat()
    clock.advance(days=29)

    AuditLog(path, privacy=_keep(30), clock=clock).expire()

    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert _files(tmp_path) == ["audit.jsonl"]


def test_a_rotation_deletes_the_old_events_too(tmp_path: Path) -> None:
    clock = _Moving()
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, max_bytes=1, privacy=_keep(30), clock=clock)
    log.record("request", text="a")
    log.record("request", text="b")  # rotates "a"
    clock.advance(days=31)

    log.record("request", text="c")  # rotates "b" and finds both older than 30 days

    assert _files(tmp_path) == ["audit.jsonl"]
    assert _texts(path) == ["c"]


def test_zero_days_keeps_every_event_for_ever(tmp_path: Path) -> None:
    clock = _Moving()
    path = tmp_path / "audit.jsonl"
    AuditLog(path, clock=clock).record("request", text="ancient")
    clock.advance(days=3650)

    AuditLog(path, privacy=_keep(0), clock=clock).expire()

    assert _texts(path) == ["ancient"]


def test_expiring_makes_no_log_when_there_is_none(tmp_path: Path) -> None:
    AuditLog(tmp_path / "state" / "audit.jsonl", privacy=_keep(30), clock=_Moving()).expire()

    assert not (tmp_path / "state").exists()


def test_expiring_a_log_that_cannot_be_opened_is_logged_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "audit.jsonl"
    (tmp_path / "elsewhere").write_text("", encoding="ascii")
    path.symlink_to(tmp_path / "elsewhere")  # a link is never opened

    with caplog.at_level(logging.WARNING):
        AuditLog(path, privacy=_keep(30), clock=_Moving()).expire()

    assert "old audit events could not be deleted" in caplog.text


def test_words_are_kept_in_full_unless_asked_otherwise(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl", privacy=_keep(30))

    log.record("request", text="play the album", origin="owner_speech")

    assert _lines(tmp_path / "audit.jsonl")[0]["text"] == "play the album"


def test_digest_keeps_the_length_and_sha256_of_words_and_nothing_else_of_them(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, privacy=_keep(30, "digest"), tags={"via": "chat"})
    words = "play the album called Harbor Lights"

    log.record("request", text=words, origin="owner_speech", seconds=1.5)
    log.record("spoken_before_tool_call", text="One moment", heard="stop it")

    first, second = _lines(path)
    assert "text" not in first
    assert first["text_sha256"] == hashlib.sha256(words.encode()).hexdigest()
    assert first["chars"] == len(words)
    assert (first["event"], first["origin"], first["seconds"], first["via"]) == (
        "request",
        "owner_speech",
        1.5,
        "chat",
    )
    assert second["heard_sha256"] == hashlib.sha256(b"stop it").hexdigest()
    assert second["heard_chars"] == len("stop it")
    assert words not in path.read_text(encoding="ascii")
    assert "One moment" not in path.read_text(encoding="ascii")


def test_digest_keeps_the_strings_in_a_calls_arguments_as_digests(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    digest = {"sha256": "ab" * 32, "chars": 12}  # an argument the operation already hashes
    log = AuditLog(path, privacy=_keep(30, "digest"))

    log.record(
        "tool_call",
        op="web_search",
        args={"query": "weather", "count": 3, "terms": ["a", "b"], "content": digest},
        verdict="allow",
    )

    row = _lines(path)[0]
    args = cast("dict[str, Any]", row["args"])
    assert args["query"] == {"sha256": hashlib.sha256(b"weather").hexdigest(), "chars": 7}
    assert args["count"] == 3
    assert args["terms"] == [
        {"sha256": hashlib.sha256(b"a").hexdigest(), "chars": 1},
        {"sha256": hashlib.sha256(b"b").hexdigest(), "chars": 1},
    ]
    assert args["content"] == digest
    assert (row["op"], row["verdict"]) == ("web_search", "allow")


def test_a_watcher_still_gets_the_words_in_digest_mode(tmp_path: Path) -> None:
    seen: list[dict[str, object]] = []
    log = AuditLog(tmp_path / "audit.jsonl", privacy=_keep(30, "digest"))

    with log.watching(seen.append):
        log.record("request", text="pause")

    assert seen[0]["text"] == "pause"
    assert "pause" not in (tmp_path / "audit.jsonl").read_text(encoding="ascii")


def test_a_secret_is_masked_before_it_is_digested() -> None:
    log = AuditLog(None, privacy=_keep(30, "digest"))

    log.record("request", text="key sk-proj-" + "a1" * 20)

    assert log.events[0]["chars"] != len("key sk-proj-" + "a1" * 20)
    assert (
        log.events[0]["text_sha256"]
        != hashlib.sha256(("key sk-proj-" + "a1" * 20).encode()).hexdigest()
    )


# --- digest mode cannot silently leak ---------------------------------------------------------

SOURCE = pathlib.Path(__file__).resolve().parent.parent / "packages"
# The writers that build an `AuditLog` without `privacy`, by (file, function), and the files whose
# events they write: none of those events carries words, so digest mode and the days kept lose
# nothing here (the days kept still apply to them when Jarvis starts).
NO_PRIVACY = {
    ("update.py", "_logged"): ("update.py",),
    ("ramguard.py", "refusal"): ("ramguard.py",),
    ("run.py", "_back_when_idle"): ("strataguard.py",),
    ("profiles.py", "audit_files"): ("profiles.py",),
    ("memories.py", "forget"): ("webchat/memories.py",),  # the forgotten numbers, never the words
    ("memories.py", "forget_notes"): ("webchat/memories.py",),  # the numbers, never the words
    ("rustgate.py", "_known"): ("rustgate.py",),  # a made-up call that is only asked about
}


def _enclosing_calls(path: pathlib.Path, name: str) -> list[tuple[ast.Call, str]]:
    """Return the calls of `name` in a source file, each with the function it is in."""
    found: list[tuple[ast.Call, str]] = []

    def walk(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            inside = child.name if isinstance(child, ast.FunctionDef) else function
            if isinstance(child, ast.Call):
                called = child.func
                if (isinstance(called, ast.Name) and called.id == name) or (
                    isinstance(called, ast.Attribute) and called.attr == name
                ):
                    found.append((child, function))
            walk(child, inside)

    walk(ast.parse(path.read_text(encoding="utf-8")), "")
    return found


def test_every_audit_log_writer_either_gets_the_privacy_setting_or_writes_no_words() -> None:
    bare: set[tuple[str, str]] = set()
    for path in sorted(SOURCE.rglob("*.py")):
        if path.name in {"audit.py", "privacy.py"}:
            continue
        for call, function in _enclosing_calls(path, "AuditLog"):
            if "privacy" not in {keyword.arg for keyword in call.keywords}:
                bare.add((path.name, function))

    assert bare == set(NO_PRIVACY), (
        "an AuditLog without `privacy` must be listed, and listed ones must still be bare"
    )


def test_the_writers_without_the_privacy_setting_record_no_words() -> None:
    words = {*audit.TEXT_FIELDS, audit.ARGS_FIELD}
    for files in set(NO_PRIVACY.values()):
        for name in files:
            for call, function in _enclosing_calls(next(SOURCE.rglob(name)), "record"):
                keywords = {keyword.arg for keyword in call.keywords}
                assert None not in keywords, (name, function, "record(**fields) could hide words")
                assert not keywords & words, (name, function, keywords & words)


def test_a_full_log_that_cannot_be_moved_is_written_on_and_costs_no_older_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text("x" * 299 + "\n", encoding="ascii")
    older = {tmp_path / f"audit.jsonl.{n}": f"{n}\n" for n in (1, 2, 4, 5)}
    for file, text in older.items():
        file.write_text(text, encoding="ascii")
    move = Path.replace

    def held(source: Path, target: Path) -> Path:
        if source == path:
            raise PermissionError(source)
        return move(source, target)

    monkeypatch.setattr(Path, "replace", held)
    log = AuditLog(path, max_bytes=300)
    for n in range(3):
        log.record("request", n=n)

    assert [json.loads(line)["n"] for line in path.read_text().splitlines()[1:]] == [0, 1, 2]
    assert {file: file.read_text() for file in tmp_path.glob("*.jsonl.*")} == older
