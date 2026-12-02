"""What the chat window shows of the audit log: new events as they are written, one line each."""

import json
import pathlib
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from jarvis.activity import (
    NO_REASON_WORDS,
    AuditTail,
    clock_time,
    describe,
    research_topic,
    spoken_working,
    when_said,
    working_label,
    working_line,
)
from jarvis.agent import NoReason
from jarvis.audit import AuditLog
from jarvis.memory import NOTED

if TYPE_CHECKING:
    import os
    from collections.abc import Callable, Iterator
    from pathlib import Path


@pytest.fixture
def audit_tail() -> Iterator[Callable[[Path], AuditTail]]:
    """Make tails that are closed when the test ends, so none leaves its file open."""
    made: list[AuditTail] = []

    def make(path: Path) -> AuditTail:
        tail = AuditTail(path)
        made.append(tail)
        return tail

    yield make
    for tail in made:
        tail.close()


def _write(path: Path, *entries: dict[str, object]) -> None:
    with path.open("a", encoding="ascii") as file:
        file.writelines(json.dumps(entry) + "\n" for entry in entries)


def test_the_tail_starts_at_the_end_and_reads_only_new_events(
    tmp_path: Path, audit_tail: Callable[[Path], AuditTail]
) -> None:
    path = tmp_path / "audit.jsonl"
    _write(path, {"event": "old"})
    tail = audit_tail(path)

    assert tail.read() == []
    _write(path, {"event": "new"})
    assert tail.read() == [{"event": "new"}]
    assert tail.read() == []


def test_the_tail_waits_for_a_file_that_does_not_exist_yet(
    tmp_path: Path, audit_tail: Callable[[Path], AuditTail]
) -> None:
    path = tmp_path / "audit.jsonl"
    tail = audit_tail(path)

    assert tail.read() == []
    _write(path, {"event": "first"})
    assert tail.read() == [{"event": "first"}]


def test_a_half_written_line_waits_for_its_end(
    tmp_path: Path, audit_tail: Callable[[Path], AuditTail]
) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text("")
    tail = audit_tail(path)
    with path.open("a") as file:
        file.write('{"event": "re')

    assert tail.read() == []
    with path.open("a") as file:
        file.write('ply"}\n')
    assert tail.read() == [{"event": "reply"}]


def test_lines_that_are_not_event_objects_are_skipped(
    tmp_path: Path, audit_tail: Callable[[Path], AuditTail]
) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text("")
    tail = audit_tail(path)
    with path.open("ab") as file:
        file.write(b'not json\n[1, 2]\n\xff\xfe\n{"event": "kept"}\n')

    assert tail.read() == [{"event": "kept"}]


def test_nothing_is_lost_when_the_log_is_rotated_between_reads(
    tmp_path: Path, audit_tail: Callable[[Path], AuditTail]
) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, max_bytes=300)
    log.record("start")
    tail = audit_tail(path)
    rotated = path.with_name(path.name + ".1")
    written: list[int] = []
    while not rotated.exists():
        written.append(len(written))
        log.record("step", n=written[-1])
    written += [len(written), len(written) + 1]
    for number in written[-2:]:
        log.record("step", n=number)

    seen = [entry["n"] for entry in tail.read()]

    assert seen == written


def test_lines_written_just_before_a_rotation_are_read_from_the_old_log(
    tmp_path: Path, audit_tail: Callable[[Path], AuditTail], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.record("step", n=0)
    tail = audit_tail(path)
    stat = pathlib.Path.stat
    rotated: list[bool] = []

    def write_and_rotate_first(self: Path, **kwargs: bool) -> os.stat_result:
        # After the tail drained the log and before it asks whether the log was replaced, another
        # process writes one more line to it and rotates it.
        if self == path and not rotated:
            rotated.append(True)
            log.record("step", n=1)
            path.replace(path.with_name("audit.jsonl.1"))
            log.record("step", n=2)
        return stat(self, **kwargs)

    monkeypatch.setattr(pathlib.Path, "stat", write_and_rotate_first)

    seen = [entry["n"] for entry in tail.read()]

    assert seen == [1, 2]


def test_a_truncated_log_is_read_again_from_its_start(
    tmp_path: Path, audit_tail: Callable[[Path], AuditTail]
) -> None:
    path = tmp_path / "audit.jsonl"
    _write(path, {"event": "a"}, {"event": "b"})
    tail = audit_tail(path)
    path.write_text("")
    _write(path, {"event": "c"})

    assert tail.read() == [{"event": "c"}]


def _line(entry: dict[str, object]) -> str:
    shown = describe({"ts": "2026-11-21T10:00:00+00:00", **entry})
    assert shown is not None
    return shown.text


@pytest.mark.parametrize(
    ("entry", "kind", "words"),
    [
        ({"event": "request", "text": "pause", "origin": "owner_speech"}, "you", "pause"),
        ({"event": "request", "text": "pause", "origin": "pc_audio"}, "pc", "PC audio"),
        ({"event": "request", "text": "pause", "via": "chat"}, "you", "pause"),
        ({"event": "reply", "text": "Paused it.", "seconds": 0.3}, "jarvis", "Paused it."),
        ({"event": "tool_call", "op": "spotify_pause", "verdict": "allow"}, "step", "Pause"),
        ({"event": "tool_call", "op": "spotify_queue", "verdict": "confirm"}, "ask", "yes"),
        ({"event": "tool_call", "op": "x", "verdict": "deny", "reason": "off"}, "warn", "off"),
        ({"event": "confirmation", "approved": True}, "result", "yes"),
        ({"event": "confirmation", "approved": False}, "warn", "no"),
        ({"event": "confirmation", "approved": False, "reason": "slept"}, "warn", "PC slept"),
        ({"event": "confirmation", "approved": False, "reason": "no_answer"}, "warn", "in time"),
        ({"event": "confirmation", "approved": False, "reason": "closed"}, "warn", "closed"),
        ({"event": "tool_call", "op": "x", "verdict": "strong"}, "ask", "confirm key"),
        ({"event": "tool_call", "op": "x", "verdict": "strong", "refused": "no"}, "warn", "key"),
        ({"event": "confirmation", "approved": True, "method": "key"}, "result", "pressed"),
        ({"event": "confirmation", "approved": False, "method": "key"}, "warn", "no key press"),
        ({"event": "confirm_key", "outcome": "pressed"}, "detail", "pressed"),
        ({"event": "confirm_key", "outcome": "nothing waiting"}, "warn", "nothing was waiting"),
        ({"event": "confirm_key", "outcome": "too soon"}, "warn", "too soon"),
        ({"event": "confirm_key", "outcome": "held off"}, "warn", "held off"),
        ({"event": "tool_result", "ok": False, "text": "Nothing is playing."}, "warn", "not done"),
        (
            {"event": "tool_result", "ok": False, "acted": True, "text": "Exit 1"},
            "warn",
            "not clean",
        ),
        ({"event": "tool_failed", "op": "spotify_play", "error": "no device"}, "warn", "device"),
        ({"event": "tool_uncertain", "op": "spotify_queue"}, "warn", "not sure"),
        ({"event": "model_error", "error": "refused"}, "error", "refused"),
        ({"event": "model_call", "seconds": 3.2}, "detail", "3.2"),
        ({"event": "shortcut", "op": "spotify_pause"}, "step", "without the model"),
    ],
)
def test_each_event_reads_as_one_entry(entry: dict[str, object], kind: str, words: str) -> None:
    shown = describe({"ts": "2026-11-21T10:00:00+00:00", **entry})

    assert shown is not None
    assert shown.kind == kind
    assert words in f"{shown.text} {shown.note}"


@pytest.mark.parametrize(
    ("event", "nested"),
    [
        ("request", False),
        ("tool_call", False),
        ("reply", False),
        ("shortcut", False),
        ("model_error", False),
        ("tool_result", True),
        ("confirmation", True),
        ("tool_failed", True),
        ("model_call", True),
    ],
)
def test_results_belong_to_the_step_above(event: str, nested: bool) -> None:
    shown = describe({"ts": "2026-11-21T10:00:00+00:00", "event": event, "op": "spotify_pause"})

    assert shown is not None
    assert shown.nested is nested


def test_only_a_request_opens_a_turn_and_only_details_hide() -> None:
    entries: dict[str, dict[str, object]] = {
        "request": {"event": "request", "text": "pause"},
        "pc": {"event": "request", "text": "pause", "origin": "pc_audio"},
        "reply": {"event": "reply", "text": "ok"},
        "model_call": {"event": "model_call", "seconds": 1},
    }
    shown = {name: describe(entry) for name, entry in entries.items()}

    assert {name for name, s in shown.items() if s and s.starts_turn} == {"request", "pc"}
    assert {name for name, s in shown.items() if s and s.detail} == {"model_call"}


def test_an_unknown_event_still_shows_its_name() -> None:
    assert "brand_new" in _line({"event": "brand_new"})


def test_outside_text_cannot_draw_on_the_terminal() -> None:
    text = _line({"event": "reply", "text": "Glass\x1b[2J Harbor\x07\r\nNight [b]Circuit[/b]"})

    assert "\x1b" not in text
    assert "\x07" not in text
    assert "\r" not in text
    assert "Glass [2J Harbor\nNight [b]Circuit[/b]" in text


def test_a_step_stays_one_line() -> None:
    text = _line({"event": "tool_failed", "op": "web_read", "error": "bad\npage"})

    assert "\n" not in text


def test_a_reply_is_kept_whole_but_a_step_is_cut() -> None:
    reply = "la " * 2000

    assert _line({"event": "reply", "text": reply}).startswith(reply.strip())
    assert len(_line({"event": "tool_failed", "op": "x", "error": "la " * 2000})) < 700


def test_a_raised_thinking_effort_is_shown_with_the_effort() -> None:
    shown = describe({"event": "thinking_raised", "effort": "high", "tokens": 768})

    assert shown is not None
    assert shown.text == "thinking harder: high effort for the rest of the request"
    assert shown.level == "everything"


def test_a_call_shows_the_gist_of_its_arguments_quietly() -> None:
    shown = describe(
        {"event": "tool_call", "op": "web_search", "args": {"query": "moonveil"}, "verdict": "run"}
    )

    assert shown is not None
    assert (shown.text, shown.note) == ("Web search", '"moonveil"')


@pytest.mark.parametrize(
    ("entry", "level"),
    [
        ({"event": "request", "text": "hi"}, "replies"),
        ({"event": "reply", "text": "hi"}, "replies"),
        ({"event": "model_error", "error": "down"}, "replies"),
        ({"event": "tool_denied", "op": "x", "reason": "no"}, "replies"),
        ({"event": "memory_summarized", "turns": 3}, "replies"),
        ({"event": "request_too_long", "tokens": 90000}, "replies"),
        ({"event": "tool_call", "op": "web_search", "verdict": "run"}, "steps"),
        ({"event": "tool_result", "op": "web_search", "ok": True, "text": "r"}, "steps"),
        ({"event": "tool_failed", "op": "web_read", "error": "x"}, "steps"),
        ({"event": "model_call", "seconds": 1}, "everything"),
    ],
)
def test_each_event_shows_from_its_verbosity_level(entry: dict[str, object], level: str) -> None:
    shown = describe(entry)

    assert shown is not None
    assert shown.level == level


@pytest.mark.parametrize(
    ("entry", "label"),
    [
        ({"event": "tool_call", "op": "web_search"}, "Searching the web"),
        ({"event": "tool_call", "op": "spotify_play"}, "Talking to Spotify"),
        ({"event": "tool_call", "op": "brand_new_op"}, "Running Brand new op"),
        ({"event": "tool_call", "op": "time_now"}, "Checking the time"),
        ({"event": "tool_call", "op": "think_harder"}, "Thinking harder"),
        ({"event": "model_call"}, "Thinking"),
        ({"event": "request", "text": "hi"}, None),
    ],
)
def test_the_working_line_follows_what_jarvis_does(
    entry: dict[str, object], label: str | None
) -> None:
    assert working_label(entry) == label


@pytest.mark.parametrize(
    ("label", "line"),
    [
        (None, "Still thinking."),
        ("Thinking", "Still thinking."),
        ("Thinking harder", "Still thinking."),
        ("Writing", "Still thinking."),
        ("Searching the web", "Searching the web."),
        ("Reading a page", "Researching it."),
        ("Reading a Reddit thread", "Researching it."),
        ("Talking to Spotify", "Talking to Spotify."),
        ("Running Brand new op", "Working on it."),
    ],
)
def test_the_working_line_is_said_as_a_short_line_of_speech(label: str | None, line: str) -> None:
    assert spoken_working(label) == line


@pytest.mark.parametrize(
    ("step", "last", "parts"),
    [
        (9, "Created game.js.", ("step 9", "Created game.js")),
        (1, "", ("step 1", "")),
        (0, "", ("", "")),
        (0, "Created game.js.", ("", "Created game.js")),
        (2, "Created\x1b[31m a\nfile.", ("step 2", "Created [31m a file")),
        (3, "x" * 100, ("step 3", f"{'x' * 59}…")),
    ],
)
def test_the_working_line_says_the_step_and_the_last_action(
    step: int, last: str, parts: tuple[str, str]
) -> None:
    assert working_line(step, last) == parts


def test_the_time_is_shown_in_local_time() -> None:
    shown = describe({"ts": "not a time", "event": "reply", "text": "hi"})

    assert shown is not None
    assert not shown.time


def test_an_entry_without_an_event_name_is_skipped() -> None:
    assert describe({"ts": "2026-11-21T10:00:00+00:00"}) is None


@pytest.mark.parametrize(
    ("command", "text"),
    [
        ("pause", "Paused: the microphone is let go (jarvis pause)"),
        ("resume", "Listening again (jarvis resume)"),
        ("hush", "Hushed (jarvis hush)"),
    ],
)
def test_a_control_command_shows_as_a_note(command: str, text: str) -> None:
    shown = describe({"ts": "2026-11-21T10:00:00+00:00", "event": "control", "command": command})

    assert shown is not None
    assert (shown.kind, shown.text) == ("note", text)


def test_a_confirm_key_press_from_a_program_jarvis_started_is_a_warning() -> None:
    shown = describe(
        {
            "ts": "2026-11-22T10:00:00+00:00",
            "event": "control_refused",
            "command": "confirm",
            "reason": "started by Jarvis",
        }
    )

    assert shown is not None
    assert (shown.kind, shown.text) == (
        "warn",
        "refused the confirm key from a program Jarvis started",
    )


def test_a_setting_applied_to_the_running_service_shows_as_a_note() -> None:
    shown = describe(
        {
            "ts": "2026-11-22T10:00:00+00:00",
            "event": "control",
            "command": "apply",
            "setting": "boundaries.bypass_consent",
            "applied": True,
        }
    )

    assert shown is not None
    assert (shown.kind, shown.text) == ("note", "A changed setting was applied without a restart")


def test_an_apply_the_service_could_not_take_is_a_warning() -> None:
    shown = describe(
        {
            "ts": "2026-11-22T10:00:00+00:00",
            "event": "control",
            "command": "apply",
            "setting": "boundaries.bypass_consent",
            "applied": False,
            "error": "ConfigError",
        }
    )

    assert shown is not None
    assert (shown.kind, shown.text) == (
        "warn",
        "Applying a changed setting failed; the service restarts to take it",
    )


def test_a_setting_the_service_takes_only_at_start_shows_as_a_note() -> None:
    shown = describe(
        {
            "ts": "2026-11-22T10:00:00+00:00",
            "event": "control",
            "command": "apply",
            "applied": False,
        }
    )

    assert shown is not None
    assert (shown.kind, shown.text) == (
        "note",
        "A changed setting is taken at start; the service restarts to take it",
    )


def test_an_apply_from_a_program_jarvis_started_is_a_warning_that_names_the_setting_change() -> (
    None
):
    shown = describe(
        {
            "ts": "2026-11-22T10:00:00+00:00",
            "event": "control_refused",
            "command": "apply",
            "reason": "started by Jarvis",
        }
    )

    assert shown is not None
    assert (shown.kind, shown.text) == (
        "warn",
        "refused a changed setting from a program Jarvis started",
    )


def test_a_refused_control_connection_is_a_warning() -> None:
    shown = describe({"ts": "2026-11-21T10:00:00+00:00", "event": "control_refused"})

    assert shown is not None
    assert shown.kind == "warn"


def test_a_wake_word_ignored_during_dictation_shows_as_a_note() -> None:
    shown = describe(
        {"ts": "2026-11-22T10:00:00+00:00", "event": "wake_ignored", "reason": "dictating"}
    )

    assert shown is not None
    assert (shown.kind, shown.text) == ("note", "Ignored the wake word: you were dictating")


def test_a_request_dropped_when_dictation_started_shows_as_a_note() -> None:
    shown = describe(
        {
            "ts": "2026-11-22T10:00:00+00:00",
            "event": "wake_ignored",
            "reason": "dictation started mid-request",
        }
    )

    assert shown is not None
    assert (shown.kind, shown.text) == ("note", "Dropped a request: you started dictating")


@pytest.mark.parametrize(
    ("entry", "text"),
    [
        ({"event": "consent_changed", "bypass_consent": True}, "Questions turned off"),
        ({"event": "consent_changed", "bypass_consent": False}, "Questions turned on"),
        ({"event": "service_started", "bypass_consent": True}, "acting without asking"),
        (
            {"event": "setting_changed", "setting": "chat.thinking", "was": "none", "to": "high"},
            "Setting chat.thinking: none → high",
        ),
        (
            {"event": "setting_changed", "setting": "audio.listen_to_pc", "was": False, "to": True},
            "Setting audio.listen_to_pc: off → on",
        ),
        (
            {"event": "tool_class_changed", "op": "web_search", "was": "safe", "to": "deny"},
            "Tool web_search: on → off",
        ),
    ],
)
def test_consent_changes_and_the_services_start_show_as_notes(
    entry: dict[str, object], text: str
) -> None:
    shown = describe({"ts": "2026-11-22T10:00:00+00:00", **entry})

    assert shown is not None
    assert shown.kind == "note"
    assert text in shown.text


def test_every_no_reason_has_words_in_the_window() -> None:
    asked = {NoReason.EARLIER_NO, NoReason.NO_KEY}  # shown as "not asked", or by the key lines
    assert set(NO_REASON_WORDS) == {reason.value for reason in NoReason} - asked


@pytest.mark.parametrize(
    ("entry", "kind", "text"),
    [
        ({"event": "schedule_due", "id": 3, "action": "remind"}, "note", "Reminder 3 came due"),
        (
            {"event": "schedule_due", "id": 4, "action": "do"},
            "note",
            "Scheduled request 4 came due",
        ),
        (
            {"event": "schedule_missed", "id": 5, "action": "do", "late_s": 3900},
            "warn",
            "Missed scheduled request 5: 1 h 5 min late",
        ),
        (
            {"event": "schedule_missed", "id": 6, "action": "remind", "late_s": 660},
            "warn",
            "Missed reminder 6: 11 min late",
        ),
    ],
)
def test_due_and_missed_jobs_show_in_the_window(
    entry: dict[str, object], kind: str, text: str
) -> None:
    shown = describe({"ts": "2026-11-23T10:00:00+00:00", **entry})

    assert shown is not None
    assert (shown.kind, shown.text) == (kind, text)


def test_a_calls_gist_is_its_target_when_it_has_one() -> None:
    args = {"content": {"sha256": "ab", "chars": 9}, "mode": "append", "path": "/srv/x/game.js"}
    shown = describe({"event": "tool_call", "op": "write_file", "args": args, "verdict": "run"})

    assert shown is not None
    assert shown.note == '"/srv/x/game.js"'


def test_a_request_begun_by_a_note_is_a_note_in_the_log_and_not_something_the_owner_said() -> None:
    entry = {
        "event": "request",
        "via": "chat",
        "source": "note",
        "note": "timed_out",
        "text": f"{NOTED} No answer to your question after 5 minutes.",
    }
    shown = describe({"ts": "2026-11-21T10:00:00+00:00", **entry})

    assert shown is not None
    assert (shown.kind, shown.text) == ("note", "No answer to your question after 5 minutes.")


def test_a_typed_request_carries_no_note_and_a_spoken_one_says_so() -> None:
    typed = describe({"ts": "2026-11-21T10:00:00+00:00", "event": "request", "via": "chat"})
    spoken = describe({"ts": "2026-11-21T10:00:00+00:00", "event": "request", "text": "hi"})

    assert typed is not None
    assert spoken is not None
    assert not typed.note  # typed is the default: not said
    assert spoken.note == "by voice"


@pytest.mark.parametrize(
    ("said", "twelve_hour", "shown"),
    [
        (datetime(2026, 12, 1, 16, 16, tzinfo=UTC), True, "Today at 4:16 PM"),
        (datetime(2026, 12, 1, 16, 16, tzinfo=UTC), False, "Today at 16:16"),
        (datetime(2026, 11, 30, 21, 56, tzinfo=UTC), True, "Yesterday at 9:56 PM"),
        (datetime(2026, 11, 28, 9, 5, tzinfo=UTC), True, "Nov 28 at 9:05 AM"),
        (datetime(2026, 11, 28, 9, 5, tzinfo=UTC), False, "Nov 28 at 9:05"),
        (datetime(2025, 11, 28, 21, 56, tzinfo=UTC), False, "Nov 28, 2025 at 21:56"),
    ],
)
def test_a_request_is_dated_as_discord_dates_a_message(
    said: datetime, twelve_hour: bool, shown: str
) -> None:
    now = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)

    assert when_said(said, now, UTC, twelve_hour=twelve_hour) == shown


def test_the_time_of_a_request_is_set_as_the_clock_after_a_reply_is() -> None:
    moment = datetime(2026, 12, 1, 19, 37, tzinfo=UTC)

    assert clock_time(moment, twelve_hour=True) == "7:37 PM"
    assert clock_time(moment, twelve_hour=False) == "19:37"
    assert when_said(moment, moment, UTC, twelve_hour=True).endswith(
        clock_time(moment, twelve_hour=True)
    )


def test_today_is_worked_out_in_the_zone_of_now_across_a_clock_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        said = datetime(2026, 3, 8, 5, 30, tzinfo=UTC)  # 00:30, before the clocks went forward
        now = datetime(2026, 3, 9, 4, 30, tzinfo=UTC)  # 00:30 the next day, on summer time

        assert when_said(said, now, twelve_hour=False) == "Yesterday at 0:30"
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize(
    ("label", "line"),
    [
        ("Searching the web", "Searching the web for icy tower scoring."),
        ("Searching Reddit", "Searching Reddit for icy tower scoring."),
        ("Reading a page", "Researching icy tower scoring."),
        ("Reading a Reddit thread", "Researching icy tower scoring."),
        ("Thinking", "Still thinking."),
        ("Talking to Spotify", "Talking to Spotify."),
    ],
)
def test_a_research_line_says_what_is_being_researched(label: str, line: str) -> None:
    # The owner (2026-12-02): say what it is researching, not that it reads a page.
    assert spoken_working(label, "icy tower scoring") == line


def test_the_topic_said_is_the_start_of_the_search_in_a_few_words() -> None:
    entry: dict[str, object] = {
        "event": "tool_call",
        "op": "web_search",
        "args": {"query": "how do you score points in Icy Tower game play description jump floors"},
    }
    assert research_topic(entry) == "how do you score points in Icy Tower"
    assert not research_topic({"event": "tool_call", "op": "web_read", "args": {"result": 2}})
    assert not research_topic({"event": "tool_call", "op": "weather", "args": {"query": "x"}})


def test_the_voices_moves_are_shown_on_the_working_line_never_as_rows() -> None:
    entry: dict[str, object] = {
        "event": "voice_state",
        "state": "capture",
        "ts": "2026-11-21T10:00:00+00:00",
    }

    assert describe(entry) is None
