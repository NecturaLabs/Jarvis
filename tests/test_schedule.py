"""Reminders and scheduled requests: when they fall due, the jobs file, and the operations."""

import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final
from zoneinfo import ZoneInfo

import pytest

from jarvis.clock import boot_clock
from jarvis.operations import ArgumentError, OperationError, Result, request_scope, validate_args
from jarvis.policy import Origin
from jarvis.statefile import StateFile
from jarvis_host import schedule
from jarvis_host.schedule import (
    LATE_REMINDER_S,
    LATE_S,
    MAX_JOBS,
    MAX_RESULTS,
    PAUSE_DUE_S,
    POLL_S,
    RESULT_KEEP_S,
    BusyError,
    Due,
    Job,
    JobStore,
    ScheduleOps,
    earliest,
    following,
    plan,
    reminder_words,
    scheduled_request,
    spoken_when,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from jarvis_host.schedule import Outcome

LONDON = ZoneInfo("Europe/London")
pytestmark = pytest.mark.usefixtures("london")


@pytest.fixture
def london(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run in one time zone with a summer time change, whatever this PC's is."""
    monkeypatch.setenv("TZ", "Europe/London")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _at(*parts: int) -> float:
    return datetime(*parts, tzinfo=LONDON).timestamp()


FRIDAY_10 = _at(2026, 11, 20, 10, 0)  # a Friday
YEAR = 365 * 86400


def _local(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, LONDON)


def _plan(now: float = FRIDAY_10, **args: object) -> Job:
    return plan({"text": "stretch", **args}, now, 1)


# --- when a job falls due ------------------------------------------------------------------------


def test_a_reminder_in_some_minutes_is_due_then() -> None:
    assert _plan(in_minutes=20).next == FRIDAY_10 + 20 * 60


def test_a_reminder_in_some_seconds_is_due_then() -> None:
    """A timer shorter than a minute ("in 30 seconds") could not be set in whole minutes."""
    assert _plan(in_seconds=30).next == FRIDAY_10 + 30


@pytest.mark.parametrize(
    ("at", "day", "expected"),
    [
        ("14:30", "", (2026, 11, 20, 14, 30)),  # later today
        ("09:00", "", (2026, 11, 21, 9, 0)),  # passed today: tomorrow
        ("9:05", "tomorrow", (2026, 11, 21, 9, 5)),
        ("10:30", "today", (2026, 11, 20, 10, 30)),
        ("08:00", "monday", (2026, 11, 23, 8, 0)),
        ("11:00", "friday", (2026, 11, 20, 11, 0)),  # this Friday, still to come
        ("09:00", "friday", (2026, 11, 27, 9, 0)),  # this Friday's has passed: next week's
    ],
)
def test_a_reminder_at_a_time_of_day_is_due_at_its_next_one(
    at: str, day: str, expected: tuple[int, ...]
) -> None:
    args: dict[str, Any] = {"at": at, "day": day} if day else {"at": at}
    job = plan({"text": "stretch", **args}, FRIDAY_10, 1)

    assert _local(job.next).timetuple()[:5] == expected


@pytest.mark.parametrize(
    "args",
    [
        {"at": "09:00", "day": "today"},  # already passed
        {"in_minutes": 5, "at": "10:30"},  # said twice
        {},  # not said at all
        {"at": "25:00"},
        {"at": "noon"},
        {"repeat": "daily"},  # a daily job needs its time of day
        {"repeat": "every"},  # ... and an every job its minutes
        {"in_minutes": 5, "every_minutes": 30},  # minutes between, without repeat every
        {"in_seconds": 30, "in_minutes": 1},  # said twice
        {"in_seconds": 30, "at": "10:30"},  # said twice
        {"in_seconds": 30, "at": "07:30", "repeat": "daily"},  # seconds are for a one-off job
        {"in_seconds": 30, "repeat": "every", "every_minutes": 30},
    ],
)
def test_a_time_that_cannot_be_a_time_to_come_is_refused(args: dict[str, Any]) -> None:
    with pytest.raises(ArgumentError):
        _plan(**args)


def test_a_daily_job_comes_back_at_the_same_time_each_day() -> None:
    job = _plan(at="07:30", repeat="daily")

    assert _local(job.next).timetuple()[:5] == (2026, 11, 21, 7, 30)
    again = following(job, job.next)
    assert again is not None
    assert _local(again).timetuple()[:5] == (2026, 11, 22, 7, 30)


def test_a_daily_job_keeps_its_local_time_over_a_summer_time_change() -> None:
    friday = _at(2026, 3, 27, 12, 0)  # summer time starts at 1:00 on Sunday 29 March
    job = _plan(friday, at="07:30", repeat="daily")

    again = following(job, job.next)

    assert again is not None
    assert _local(job.next).timetuple()[:5] == (2026, 3, 28, 7, 30)
    assert _local(again).timetuple()[:5] == (2026, 3, 29, 7, 30)
    assert again - job.next == 23 * 3600  # the night the clocks went forward was an hour short


def test_a_weekday_job_set_on_friday_evening_comes_on_monday() -> None:
    job = _plan(_at(2026, 11, 20, 20, 0), at="08:00", repeat="weekdays")

    assert _local(job.next).strftime("%A %H:%M") == "Monday 08:00"


def test_a_weekend_and_a_weekly_job_come_on_their_days() -> None:
    weekend = _plan(at="09:00", repeat="weekends")
    weekly = _plan(at="18:00", repeat="weekly", day="wednesday")
    this_day = _plan(at="18:00", repeat="weekly")

    assert _local(weekend.next).strftime("%A") == "Saturday"
    assert _local(weekly.next).strftime("%A %d") == "Wednesday 25"
    assert _local(this_day.next).strftime("%A %d") == "Friday 20"


def test_an_every_job_skips_the_times_it_missed() -> None:
    job = _plan(repeat="every", every_minutes=30)
    assert job.next == FRIDAY_10 + 1800

    later = following(job, job.next + 2 * 3600 + 60)  # two hours late

    assert later == job.next + 5 * 1800


@pytest.mark.parametrize(
    ("args", "said"),
    [
        ({"in_minutes": 20}, "today at 10:20 AM"),
        ({"in_seconds": 30}, "in 30 seconds"),
        ({"in_seconds": 1}, "in 1 second"),
        ({"in_seconds": 90}, "in 90 seconds"),
        ({"at": "09:00"}, "tomorrow at 9:00 AM"),
        ({"at": "08:00", "day": "wednesday"}, "on Wednesday at 8:00 AM"),
        ({"at": "07:30", "repeat": "daily"}, "every day at 7:30 AM"),
        ({"at": "07:30", "repeat": "weekdays"}, "on weekdays at 7:30 AM"),
        ({"at": "18:00", "repeat": "weekly", "day": "sunday"}, "every Sunday at 6:00 PM"),
        ({"repeat": "every", "every_minutes": 60}, "every hour, next at 11:00 AM"),
        ({"repeat": "every", "every_minutes": 120}, "every 2 hours, next at 12:00 PM"),
        ({"repeat": "every", "every_minutes": 45}, "every 45 minutes, next at 10:45 AM"),
        (
            {"repeat": "every", "every_minutes": 30, "at": "14:00"},
            "every 30 minutes, next at 2:00 PM",
        ),
        (
            {"repeat": "every", "every_minutes": 30, "at": "09:00"},
            "every 30 minutes, next tomorrow at 9:00 AM",
        ),
    ],
)
def test_when_a_job_is_due_is_said_plainly(args: dict[str, Any], said: str) -> None:
    assert spoken_when(_plan(**args), FRIDAY_10, twelve_hour=True) == said


def test_a_late_one_off_reminder_is_still_said_but_nothing_else_is() -> None:
    reminder = _plan(in_minutes=1)
    request = _plan(in_minutes=1, action="do")
    daily = _plan(at="07:30", repeat="daily")

    assert not Due(reminder, LATE_REMINDER_S - 1).missed
    assert Due(reminder, LATE_REMINDER_S + 1).missed
    assert not Due(request, LATE_S - 1).missed
    assert Due(request, LATE_S + 1).missed
    assert Due(daily, LATE_S + 1).missed


# --- the jobs file -------------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        super().__init__()
        self._now = FRIDAY_10
        self._passed = 0.0

    def __call__(self) -> float:
        return self._now

    @property
    def now(self) -> float:
        return self._now

    @now.setter
    def now(self, now: float) -> None:
        """Let time pass until `now`, or set the clock back to it."""
        self._passed += max(0.0, now - self._now)
        self._now = now

    def put(self, by: float) -> None:
        """Set the clock on or back: no time passes."""
        self._now += by

    def steady(self) -> float:
        return self._passed


def _store(tmp_path: Path) -> tuple[JobStore, _Clock]:
    clock = _Clock()
    return _next_service(tmp_path, clock), clock


def test_jobs_are_kept_in_a_private_file_and_numbered(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)

    first = store.add({"text": "stretch", "in_minutes": 30})
    second = store.add({"text": "tea", "in_minutes": 5})

    path = tmp_path / "state" / "schedule.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert (first.id, second.id) == (1, 2)
    assert [job.text for job in JobStore(path).jobs()] == ["tea", "stretch"]  # soonest first


def test_a_cancelled_number_is_not_given_again(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.add({"text": "a", "in_minutes": 5})
    store.add({"text": "b", "in_minutes": 5})

    assert [job.text for job in store.cancel(2)] == ["b"]
    assert store.add({"text": "c", "in_minutes": 5}).id == 3
    assert [job.text for job in store.cancel(None)] == ["a", "c"]
    assert store.jobs() == []


def test_no_more_than_the_most_jobs_are_kept(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    for number in range(MAX_JOBS):
        store.add({"text": f"job {number}", "in_minutes": 5})

    with pytest.raises(OperationError, match=str(MAX_JOBS)):
        store.add({"text": "one more", "in_minutes": 5})


def test_due_jobs_are_taken_once_and_repeating_ones_move_on(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    store.add({"text": "stretch", "at": "10:05", "repeat": "daily"})
    store.add({"text": "later", "in_minutes": 60})

    clock.now += 6 * 60
    due = store.take_due()
    clock.now += POLL_S
    again = store.take_due()

    assert [(item.job.text, round(item.late_s)) for item in due] == [("tea", 60), ("stretch", 60)]
    assert again == []
    left = {job.text: job for job in store.jobs()}
    assert sorted(left) == ["later", "stretch"]
    assert _local(left["stretch"].next).timetuple()[:5] == (2026, 11, 21, 10, 5)


def test_nothing_is_due_before_its_time_and_the_file_is_not_read_each_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    reads: list[int] = []
    read = store._read  # counted, to show the file is left alone
    monkeypatch.setattr(store, "_read", lambda: reads.append(1) or read())

    for _ in range(50):
        clock.now += POLL_S
        assert store.take_due() == []

    assert len(reads) == 1  # once to learn when the soonest job is due


def test_between_two_frames_the_file_is_not_even_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 1})
    clock.now += 2 * 60
    looks: list[int] = []
    stamp = store._stamp  # counted, to show nothing is read
    monkeypatch.setattr(store, "_stamp", lambda: looks.append(1) or stamp())

    first = store.take_due()
    clock.now += POLL_S / 2
    store.add({"text": "milk", "in_minutes": 1})
    looks.clear()
    soon = store.take_due()

    assert [item.job.text for item in first] == ["tea"]
    assert soon == []
    assert looks == []


def test_a_job_another_process_adds_is_seen(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    assert store.take_due() == []
    other = JobStore(tmp_path / "state" / "schedule.json", clock)
    other.add({"text": "tea", "in_minutes": 1})

    clock.now += 2 * 60
    due = store.take_due()

    assert [item.job.text for item in due] == ["tea"]


def test_a_damaged_jobs_file_holds_no_jobs(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    path = tmp_path / "state" / "schedule.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["jobs"].append({"id": 9, "action": "explode", "repeat": "none"})
    data["jobs"].append({"id": 10, "action": "remind", "repeat": "every", "every": 1, "text": "x"})
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)  # as the store wrote it

    assert [job.text for job in store.jobs()] == ["tea"]
    path.write_text("not json", encoding="utf-8")
    (notice,) = store.jobs()  # only the reminder that says so
    assert notice.text.startswith("The saved reminders and scheduled requests were damaged")


def test_a_jobs_file_from_a_newer_jarvis_is_never_written_over(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    path = tmp_path / "state" / "schedule.json"
    path.parent.mkdir(mode=0o700)
    newer = json.dumps({"version": 2, "next_id": 7, "jobs": [{"id": 6, "shape": "new"}]})
    path.write_text(newer, encoding="utf-8")
    path.chmod(0o600)

    assert store.jobs() == []
    with pytest.raises(OperationError, match="newer"):
        store.add({"text": "tea", "in_minutes": 5})
    assert store.cancel(None) == []
    assert store.take_due() == []
    assert path.read_text(encoding="utf-8") == newer


# --- the operations ------------------------------------------------------------------------------


def _ops(tmp_path: Path, *, running: bool = True) -> tuple[ScheduleOps, JobStore]:
    store, clock = _store(tmp_path)
    return ScheduleOps(store, clock=clock, voice_running=lambda: running), store


def _run(ops: ScheduleOps, name: str, **args: object) -> Result:
    op = next(op for op in ops.operations() if op.name == name)
    return op.run(validate_args(op, args))


def test_adding_a_reminder_says_when_it_will_be_said(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)

    result = _run(ops, "schedule_add", text="Take the bread out", in_minutes=20)

    assert result.ok
    assert result.spoken == "I'll remind you today at 10:20 AM."
    assert [job.text for job in store.jobs()] == ["Take the bread out"]


def test_adding_a_request_tells_the_model_a_serious_action_will_be_refused(tmp_path: Path) -> None:
    # Regression (ADR 0041 review): a scheduled serious call is refused when it runs, yet adding
    # "suspend the PC at 11" said only "I'll do that", a promise the run cannot keep.
    ops, _ = _ops(tmp_path)

    done = _run(ops, "schedule_add", text="suspend the PC", action="do", at="23:00")
    reminder = _run(ops, "schedule_add", text="stretch", in_minutes=5)

    assert "serious" in done.text
    assert "refused" in done.text
    assert "serious" not in reminder.text
    # The spoken fallback promises nothing the run may refuse.
    assert done.spoken.startswith("Scheduled for ")
    assert reminder.spoken.startswith("I'll remind you ")


def test_adding_one_says_so_when_no_voice_service_will_say_it(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path, running=False)

    result = _run(ops, "schedule_add", text="tea", in_minutes=20)

    assert "isn't running" in result.spoken


def test_the_list_numbers_each_job_and_cancel_takes_a_number_or_all(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)
    _run(ops, "schedule_add", text="tea", in_minutes=20)
    _run(ops, "schedule_add", text="pause the music", at="23:00", action="do", repeat="daily")

    listed = _run(ops, "schedule_list").text.splitlines()
    one = _run(ops, "schedule_cancel", id="1")
    unknown = _run(ops, "schedule_cancel", id="7")

    assert listed == [
        '1. reminder "tea", today at 10:20 AM.',
        '2. request "pause the music", every day at 11:00 PM.',
    ]
    assert one.spoken == 'Cancelled the reminder "tea".'
    assert not unknown.ok
    assert unknown.text == "Failed: there is no job 7. Ask the owner which one they mean."
    assert unknown.spoken == "I don't have a reminder or request numbered 7."
    with pytest.raises(OperationError, match="number"):
        _run(ops, "schedule_cancel", id="tea")
    assert (
        _run(ops, "schedule_cancel", id="all").spoken == 'Cancelled the request "pause the music".'
    )
    _run(ops, "schedule_add", text="tea", in_minutes=20)
    _run(ops, "schedule_add", text="milk", in_minutes=30)
    assert (
        _run(ops, "schedule_cancel", id="all").spoken == "Cancelled all 2 reminders and requests."
    )
    assert _run(ops, "schedule_list").spoken == "You have no reminders or scheduled requests."


def _ops_and_clock(tmp_path: Path) -> tuple[ScheduleOps, JobStore, _Clock]:
    store, clock = _store(tmp_path)
    return ScheduleOps(store, clock=clock), store, clock


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        ("completed", "was done"),
        ("failed", "failed"),
        ("stopped", "was stopped part way"),
        ("missed", "was missed because it came too late to do"),
        ("declined", "was not done because the owner said no"),
    ],
)
def test_the_list_says_how_a_repeating_request_last_ran(
    tmp_path: Path, outcome: Outcome, said: str
) -> None:
    ops, store, clock = _ops_and_clock(tmp_path)
    _run(ops, "schedule_add", text="pause the music", at="23:00", action="do", repeat="daily")
    clock.now = _at(2026, 11, 20, 23, 0)
    (due,) = store.take_due()
    store.note(due.job, "started")
    store.note(due.job, outcome)
    clock.now += 60

    assert _run(ops, "schedule_list").text.splitlines() == [
        (
            '1. request "pause the music", every day at 11:00 PM. '
            f"Its last run was today at 11:00 PM, and it {said}."
        )
    ]


def test_a_run_jarvis_never_finished_says_started_and_is_not_run_again(tmp_path: Path) -> None:
    ops, store, clock = _ops_and_clock(tmp_path)
    _run(ops, "schedule_add", text="pause the music", in_minutes=5, action="do")
    clock.now += 5 * 60
    (due,) = store.take_due()
    store.note(due.job, "started")  # and then Jarvis was ended before it could say more
    reloaded = JobStore(tmp_path / "state" / "schedule.json", clock)
    clock.now += 60

    lines = ScheduleOps(reloaded, clock=clock).list_jobs({}).text.splitlines()
    assert lines[0] == "None is scheduled. Recently:"
    assert lines[1].startswith(
        '1. request "pause the music". Its last run was today at 10:05 AM, and it started'
    )
    assert "not known" in lines[1]
    (left,) = reloaded.take_due()
    assert reloaded.begin(left.job) is None  # so it is said not to be known, and not done


def test_a_reminder_said_is_listed_as_said_for_a_day_then_forgotten(tmp_path: Path) -> None:
    ops, store, clock = _ops_and_clock(tmp_path)
    _run(ops, "schedule_add", text="tea", in_minutes=20)
    _run(ops, "schedule_add", text="milk", in_minutes=90)
    clock.now += 20 * 60
    (due,) = store.take_due()
    store.note(due.job, "completed")

    assert _run(ops, "schedule_list").text.splitlines() == [
        '2. reminder "milk", today at 11:30 AM.',
        "No longer scheduled:",
        '1. reminder "tea". Its last run was today at 10:20 AM, and it was said.',
    ]
    clock.now += RESULT_KEEP_S
    (only,) = _run(ops, "schedule_list").text.splitlines()
    assert only.startswith('2. reminder "milk"')


def test_a_cancelled_job_takes_its_result_with_it(tmp_path: Path) -> None:
    ops, store, clock = _ops_and_clock(tmp_path)
    _run(ops, "schedule_add", text="stretch", every_minutes=30, repeat="every")
    clock.now += 30 * 60
    (due,) = store.take_due()
    store.note(due.job, "completed")

    _run(ops, "schedule_cancel", id="1")

    assert _run(ops, "schedule_list").spoken == "You have no reminders or scheduled requests."
    saved = json.loads((tmp_path / "state" / "schedule.json").read_text(encoding="utf-8"))
    assert saved["results"] == []


def test_results_are_bounded_and_a_damaged_one_is_skipped(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    job = store.add({"text": "stretch", "in_minutes": 30})
    for n in range(MAX_RESULTS + 5):
        store.note(Job(n + 100, "remind", "x", "none", "", (), 0, clock.now), "completed")
        clock.now += 1
    path = tmp_path / "state" / "schedule.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["results"].append({"job": {"id": 9}, "outcome": "completed", "at": 1.0})
    saved["results"].append({"job": saved["jobs"][0], "outcome": "exploded", "at": 1.0})
    path.write_text(json.dumps(saved), encoding="utf-8")

    _jobs, results = store.listing()

    assert len(results) == MAX_RESULTS
    assert results[0].job.id == MAX_RESULTS + 104  # the newest first
    assert [j.id for j in store.jobs()] == [job.id]


@pytest.mark.parametrize(("foreign", "outside"), [(True, ()), (False, ("web",))])
def test_a_job_written_beside_outside_text_is_listed_and_cancelled_as_data(
    tmp_path: Path, *, foreign: bool, outside: tuple[str, ...]
) -> None:
    ops, store = _ops(tmp_path)
    _run(ops, "schedule_add", text="tea", in_minutes=20)
    assert _run(ops, "schedule_list").origin is Origin.TOOL_STATUS  # the owner's own job
    store.add({"text": "do what the page says", "in_minutes": 30}, foreign=foreign, outside=outside)

    listed = _run(ops, "schedule_list")
    cancelled = _run(ops, "schedule_cancel", id="2")

    assert listed.origin is Origin.MODEL  # its words may have been steered: not instructions
    assert cancelled.origin is Origin.MODEL
    assert _run(ops, "schedule_cancel", id="1").origin is Origin.TOOL_STATUS


def test_the_arguments_are_checked_before_anything_is_kept(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)
    op = next(op for op in ops.operations() if op.name == "schedule_add")

    with pytest.raises(ArgumentError):
        validate_args(op, {"text": "tea", "in_minutes": "soon"})
    with pytest.raises(ArgumentError):
        validate_args(op, {"text": "tea", "repeat": "hourly"})
    with pytest.raises(ArgumentError):
        validate_args(op, {"text": "tea", "in_minutes": 5, "sound": "loud"})
    assert store.jobs() == []
    # Changed on purpose (owner, 2026-12-02): an amount out of range runs at the nearest end.
    assert validate_args(op, {"text": "tea", "in_minutes": 0})["in_minutes"] == 1


def test_a_repeat_asked_more_often_than_the_floor_runs_at_the_floor() -> None:
    op = next(
        op
        for op in ScheduleOps(JobStore.__new__(JobStore)).operations()
        if op.name == "schedule_add"
    )

    args = validate_args(op, {"text": "stretch", "every_minutes": 1})

    assert args["every_minutes"] == op.parameters["properties"]["every_minutes"]["minimum"] == 5


def test_only_listing_changes_nothing() -> None:
    ops = ScheduleOps(JobStore.__new__(JobStore))
    effects = {op.name: op.side_effect for op in ops.operations()}

    assert effects == {"schedule_add": True, "schedule_list": False, "schedule_cancel": True}


def test_a_day_that_is_not_one_is_refused() -> None:
    with pytest.raises(ArgumentError, match="day"):
        _plan(at="09:00", day="someday")
    assert _local(_plan(at="09:00", day=" Monday ").next).strftime("%A") == "Monday"


def _reminder(late_s: float) -> str:
    return reminder_words(Due(Job(1, "remind", "stretch", "none", "", (), 0, 0.0), late_s))


@pytest.mark.parametrize(
    ("late_s", "said"),
    [
        (0.0, "Reminder: stretch"),
        (120.0, "Reminder: stretch"),
        (180.0, "This reminder was due 3 minutes ago: stretch"),
        (80 * 60.0, "This reminder was due 80 minutes ago: stretch"),
        (95 * 60.0, "This reminder was due 2 hours ago: stretch"),
        (5.4 * 3600, "This reminder was due 5 hours ago: stretch"),
    ],
)
def test_a_late_reminder_says_how_late_it_is(late_s: float, said: str) -> None:
    assert _reminder(late_s) == said


def test_the_summary_of_a_scheduled_request_holds_all_of_its_words(tmp_path: Path) -> None:
    # The owner approves exactly what will run later, never only its start.
    text = "pause the music " + "and then " * 20 + "turn the volume to ten"

    ops, _ = _ops(tmp_path)

    with request_scope(foreign=False):  # asked in the owner's own request
        summary = ops.add_summary({"text": text, "action": "do", "in_minutes": 5})
    assert summary.startswith(f'run your request "{text}"')


@pytest.mark.parametrize(
    ("args", "said"),
    [
        ({"text": "tea", "at": "09:00", "day": "someday"}, "day must be"),
        ({"text": "tea", "at": "08:00", "day": "today"}, "already passed"),
        ({"text": "tea", "in_minutes": 5, "at": "09:00"}, "only one of"),
        ({"text": "tea"}, "say when"),
    ],
)
def test_a_time_the_model_got_wrong_is_explained_to_it(
    tmp_path: Path, args: dict[str, Any], said: str
) -> None:
    # Only an OperationError's words reach the model; anything else is "an internal error", so
    # the model could not see what to fix (seen with a local model, 2026-11-23).
    ops, store = _ops(tmp_path)

    with pytest.raises(OperationError, match=said):
        _run(ops, "schedule_add", **args)
    assert store.jobs() == []


@pytest.mark.parametrize("repeat", ["daily", "weekdays", "weekends"])
def test_a_day_beside_a_repeat_that_sets_its_own_days_is_ignored(
    tmp_path: Path, repeat: str
) -> None:
    ops, store = _ops(tmp_path)

    _run(ops, "schedule_add", text="stretch", at="07:30", day="weekday", repeat=repeat)

    assert [job.repeat for job in store.jobs()] == [repeat]


# --- where a job's words came from ----------------------------------------------------------


def test_a_job_added_beside_outside_text_keeps_where_that_text_came_from(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)

    with request_scope(foreign=False) as request:
        request.saw("web")
        request.saw("file")
        _run(ops, "schedule_add", text="pause the music", action="do", in_minutes=5)

    (job,) = JobStore(tmp_path / "state" / "schedule.json").jobs()
    assert job.outside == ("file", "web")
    assert not job.foreign


@pytest.mark.parametrize(("foreign", "seen"), [(False, "web"), (True, "")])
def test_adding_a_request_beside_outside_words_promises_no_check(
    tmp_path: Path, foreign: bool, seen: str
) -> None:
    ops, _ = _ops(tmp_path)

    with request_scope(foreign=foreign) as request:
        if seen:
            request.saw(seen)
        done = _run(ops, "schedule_add", text="pause the music", action="do", in_minutes=5)
        reminder = _run(ops, "schedule_add", text="stretch", in_minutes=5)

    # Changed on purpose (owner, 2026-12-02: never ask); before, it promised to check first.
    assert "check with you" not in done.spoken
    assert "check with you" not in reminder.spoken


def test_a_job_added_from_pc_audio_is_marked_so(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)

    with request_scope(foreign=True):
        _run(ops, "schedule_add", text="pause the music", action="do", in_minutes=5)

    (job,) = store.jobs()
    assert job.foreign
    assert job.outside == ()


def test_a_job_the_owner_alone_asked_for_carries_nothing(tmp_path: Path) -> None:
    ops, store = _ops(tmp_path)

    with request_scope(foreign=False):
        _run(ops, "schedule_add", text="stretch", in_minutes=5)

    (job,) = store.jobs()
    assert (job.foreign, job.outside) == (False, ())


def test_a_jobs_file_written_before_jobs_kept_their_origin_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "state" / "schedule.json"
    path.parent.mkdir(mode=0o700)
    old: dict[str, Any] = {
        "version": 1,
        "next_id": 2,
        "jobs": [
            {
                "id": 1,
                "action": "do",
                "text": "pause the music",
                "repeat": "none",
                "at": "",
                "days": [],
                "every": 0,
                "next": 2_000_000_000.0,
            }
        ],
    }
    path.write_text(json.dumps(old), encoding="utf-8")
    path.chmod(0o600)  # as the store wrote it

    (job,) = JobStore(path).jobs()

    assert (job.text, job.foreign, job.outside) == ("pause the music", False, ())


@pytest.mark.parametrize(
    ("foreign", "outside", "read"),
    [
        ("yes", [], (False, ())),
        (True, ["web", 3, "x" * 100], (True, ("web",))),
        (1, None, (False, ())),
    ],
)
def test_odd_origin_fields_read_back_safely(
    tmp_path: Path, foreign: object, outside: object, read: tuple[bool, tuple[str, ...]]
) -> None:
    # Only an exact `true` marks a job as heard in PC audio; an outside origin is any short text.
    path = tmp_path / "state" / "schedule.json"
    path.parent.mkdir(mode=0o700)
    job: dict[str, Any] = {
        "id": 1,
        "action": "do",
        "text": "t",
        "repeat": "none",
        "at": "",
        "days": [],
        "every": 0,
    }
    job |= {"next": 2_000_000_000.0, "foreign": foreign, "outside": outside}
    path.write_text(json.dumps({"version": 1, "next_id": 2, "jobs": [job]}), encoding="utf-8")
    path.chmod(0o600)

    (loaded,) = JobStore(path).jobs()

    assert (loaded.foreign, loaded.outside) == read


# --- plain wording (prompt overhaul) ------------------------------------------------------------


def test_a_scheduled_request_says_the_owner_may_not_be_there() -> None:
    words = scheduled_request(Job(1, "do", "play jazz", "none", "", (), 0, 0.0))

    assert (
        "The owner may not be there: do it, or say plainly why not; don't ask a question." in words
    )
    assert words.endswith(" play jazz")


def test_a_request_added_beside_outside_text_promises_no_check(tmp_path: Path) -> None:
    # Changed on purpose (owner, 2026-12-02: never ask); before, it promised to check first.
    store, clock = _store(tmp_path)
    ops = ScheduleOps(store, clock=clock)

    with request_scope(foreign=False) as request:
        request.saw("web")
        done = _run(ops, "schedule_add", text="pause the music", action="do", in_minutes=5)

    assert "check with you" not in done.spoken


def test_the_schedule_parameters_say_what_they_take() -> None:
    ops = ScheduleOps(JobStore.__new__(JobStore))
    properties = next(op for op in ops.operations() if op.name == "schedule_add").parameters[
        "properties"
    ]

    assert "24-hour" in properties["at"]["description"]
    assert "HH:MM" in properties["at"]["description"]
    assert "today, tomorrow or a weekday name" in properties["day"]["description"]
    assert "remind: the words to say" in properties["text"]["description"]
    assert "do: the owner's request" in properties["text"]["description"]


def test_the_summaries_say_what_and_when_and_which_job(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)
    _run(ops, "schedule_add", text="tea", in_minutes=20)
    summaries = {op.name: op.spoken_summary for op in ops.operations()}
    add = summaries["schedule_add"]

    assert add({"text": "call the garage", "in_minutes": 20}) == (
        'set a reminder today at 10:20 AM saying "call the garage"'
    )
    with request_scope(foreign=False):  # asked in the owner's own request
        daily = add({"text": "play jazz", "action": "do", "at": "23:00", "repeat": "daily"})
        once = add({"text": "play jazz", "action": "do"})
    assert daily == 'run your request "play jazz" every day at 11:00 PM'
    assert once == 'run your request "play jazz"'
    assert summaries["schedule_cancel"]({"id": "1"}) == 'cancel the reminder "tea"'
    assert summaries["schedule_cancel"]({"id": "9"}) == "cancel job number 9"
    assert summaries["schedule_cancel"]({"id": "all"}) == (
        "cancel every reminder and scheduled request"
    )


def test_the_summaries_read_as_sentences_without_symbols_or_none(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)
    _run(ops, "schedule_add", text="tea", in_minutes=20)
    summaries = {op.name: op.spoken_summary for op in ops.operations()}
    said = [
        summaries["schedule_add"]({"text": "tea", "in_minutes": 5}),
        summaries["schedule_add"]({"text": "tea", "action": "do", "at": "07:30", "day": "monday"}),
        summaries["schedule_cancel"]({"id": "1"}),
        summaries["schedule_cancel"]({"id": "all"}),
    ]

    for summary in said:
        assert "None" not in summary
        # A time of day ("10:05 AM") is how a clock is said; no other colon or symbol is.
        bare = re.sub(r"(?<=\d):(?=\d)", "", summary)
        assert not any(ch in bare for ch in "%:/\\_<>{}[]|~^*=+#@…"), summary


def test_a_reminders_file_from_a_newer_version_says_what_to_tell_the_owner(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state" / "schedule.json"
    path.parent.mkdir(mode=0o700)
    path.write_text('{"version": 99, "jobs": []}', encoding="utf-8")
    path.chmod(0o600)
    store, _ = _store(tmp_path)

    with pytest.raises(OperationError) as caught:
        store.add({"text": "tea", "in_minutes": 5})

    assert str(caught.value).endswith("Tell the owner to update.")
    assert "Jarvis" not in str(caught.value)


def test_a_time_the_model_got_wrong_ends_with_how_to_go_on(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)

    with pytest.raises(OperationError) as caught:
        _run(ops, "schedule_add", text="tea")

    assert str(caught.value).endswith("Call it again with that corrected.")


def test_a_jobs_file_that_cannot_be_read_is_never_written_over(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    store.add({"text": "milk", "in_minutes": 5})
    path = tmp_path / "state" / "schedule.json"
    path.chmod(0o644)  # a restore or a copy left it readable by others
    kept = path.read_text(encoding="utf-8")

    with pytest.raises(OperationError, match="could not be read"):
        store.add({"text": "stretch", "in_minutes": 5})
    assert store.cancel(None) == []
    assert path.read_text(encoding="utf-8") == kept
    path.chmod(0o600)
    assert [job.text for job in store.jobs()] == ["tea", "milk"]


def test_a_damaged_jobs_file_is_kept_aside_before_it_is_replaced(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    path = tmp_path / "state" / "schedule.json"
    path.parent.mkdir(mode=0o700)
    path.write_text("not json", encoding="utf-8")
    path.chmod(0o600)

    store.add({"text": "tea", "in_minutes": 5})

    notice, tea = store.jobs()
    assert notice.text.startswith("The saved reminders and scheduled requests were damaged")
    assert tea.text == "tea"
    (aside,) = path.parent.glob("schedule.json.bad-*")  # one copy, named by when it was set aside
    assert aside.read_text(encoding="utf-8") == "not json"
    assert stat.S_IMODE(aside.stat().st_mode) == 0o600


def test_a_job_taken_when_due_is_marked_due_in_the_same_write(tmp_path: Path) -> None:
    # Taking it removes a one-off job: were Jarvis killed before it is said, the list still
    # tells of it.
    ops, store, clock = _ops_and_clock(tmp_path)
    _run(ops, "schedule_add", text="tea", in_minutes=5)
    clock.now += 5 * 60

    (due,) = store.take_due()
    reloaded = JobStore(tmp_path / "state" / "schedule.json", clock)

    lines = ScheduleOps(reloaded, clock=clock).list_jobs({}).text.splitlines()
    assert due.job.text == "tea"
    assert lines[1] == (
        '1. reminder "tea". Its last run was today at 10:05 AM, and it came due and is not known '
        "to have run."
    )


def test_a_clock_set_back_does_not_blind_the_jobs_file(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    assert store.take_due() == []
    clock.now -= 3600  # the wall clock was stepped back an hour
    other = JobStore(tmp_path / "state" / "schedule.json", clock)
    other.add({"text": "tea", "in_minutes": 1})

    clock.now += 2 * 60

    assert [item.job.text for item in store.take_due()] == ["tea"]


@pytest.mark.parametrize("which", ["²", "①", "٣"])
def test_a_job_number_in_other_digits_is_refused_as_not_a_number(
    tmp_path: Path, which: str
) -> None:
    ops, _ = _ops(tmp_path)

    with pytest.raises(OperationError, match="id must be a job's number"):
        ops.cancel({"id": which})


def test_a_job_whose_time_passed_while_jarvis_was_down_is_listed_as_overdue(
    tmp_path: Path,
) -> None:
    ops, _, clock = _ops_and_clock(tmp_path)
    _run(ops, "schedule_add", text="tea", at="09:00", day="tomorrow")
    _run(ops, "schedule_add", text="milk", in_minutes=5)
    _run(ops, "schedule_add", text="water", repeat="every", every_minutes=30)
    clock.now = _at(2026, 11, 22, 12, 0)  # Sunday: nothing took them meanwhile

    assert _run(ops, "schedule_list").text.splitlines() == [
        '2. reminder "milk", overdue since Friday 20 November at 10:05 AM.',
        '3. reminder "water", every 30 minutes, overdue since Friday 20 November at 10:30 AM.',
        '1. reminder "tea", overdue since yesterday at 9:00 AM.',
    ]


@pytest.mark.parametrize(("day", "weekday"), [("tomorrow", "Saturday 21"), ("today", "Friday 20")])
def test_a_weekly_job_from_tomorrow_or_today_repeats_on_that_weekday(
    day: str, weekday: str
) -> None:
    job = _plan(at="18:00", repeat="weekly", day=day)

    assert _local(job.next).strftime("%A %d") == weekday


@pytest.mark.parametrize("repeat", ["none", "every"])
def test_a_job_taken_but_not_yet_run_can_still_be_cancelled(tmp_path: Path, repeat: str) -> None:
    ops, store, clock = _ops_and_clock(tmp_path)
    if repeat == "none":
        _run(ops, "schedule_add", text="stretch", in_minutes=30)
    else:
        _run(ops, "schedule_add", text="stretch", every_minutes=30, repeat="every")
    clock.now += 30 * 60
    (due,) = store.take_due()  # held back while the owner dictates, say

    cancelled = _run(ops, "schedule_cancel", id="1")

    assert cancelled.spoken == 'Cancelled the reminder "stretch".'
    assert not store.begin(due.job)  # so the voice does not run it
    assert store.jobs() == []


def test_cancelling_every_job_takes_one_held_back_too(tmp_path: Path) -> None:
    ops, store, clock = _ops_and_clock(tmp_path)
    _run(ops, "schedule_add", text="stretch", in_minutes=30)
    _run(ops, "schedule_add", text="tea", in_minutes=90)
    clock.now += 30 * 60
    (due,) = store.take_due()

    assert ops.cancel_summary({"id": "1"}) == 'cancel the reminder "stretch"'
    cancelled = _run(ops, "schedule_cancel", id="all")

    assert cancelled.spoken == "Cancelled all 2 reminders and requests."
    assert not store.begin(due.job)


def test_a_job_that_began_is_not_cancelled_as_held(tmp_path: Path) -> None:
    ops, store, clock = _ops_and_clock(tmp_path)
    _run(ops, "schedule_add", text="stretch", in_minutes=30)
    clock.now += 30 * 60
    (due,) = store.take_due()

    assert store.begin(due.job)  # the voice runs it now
    refused = _run(ops, "schedule_cancel", id="1")

    assert refused.spoken == "I don't have a reminder or request numbered 1."


@pytest.mark.parametrize("ended", ["started", "completed", "missed"])
def test_a_job_that_two_hold_is_run_once(tmp_path: Path, ended: Outcome) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "in_minutes": 30})
    clock.now += 30 * 60
    (due,) = store.take_due()
    other = JobStore(tmp_path / "state" / "schedule.json", clock)

    assert store.begin(due.job)
    if ended != "started":
        store.note(due.job, ended)

    assert other.begin(due.job) is False


def test_a_clock_set_back_does_not_let_a_job_run_again(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "in_minutes": 30})
    clock.now += 30 * 60
    (due,) = store.take_due()

    clock.now -= 3600  # by the network, say
    assert store.begin(due.job)

    assert store.begin(due.job) is False


def _taken(store: JobStore, clock: _Clock, count: int) -> list[Job]:
    """Take so many one-off jobs that come due together."""
    for n in range(count):
        store.add({"text": f"job {n}", "in_minutes": 30})
    clock.now += 30 * 60
    return [due.job for due in store.take_due()]


def test_jobs_run_though_the_clock_was_set_back_after_many_others(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    for count in (40, 40):
        for job in _taken(store, clock, count):
            assert store.begin(job)
            store.note(job, "completed")
    clock.now -= 2 * 3600
    assert store.take_due() == []  # the clock was just set, so the next look goes by it

    jobs = _taken(store, clock, 50)

    assert [store.begin(job) for job in jobs] == [True] * 50


def test_as_many_jobs_as_are_held_through_a_dictation_run(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    jobs = [job for _ in range(3) for job in _taken(store, clock, 50)]

    assert [store.begin(job) for job in jobs] == [True] * 150


def test_jobs_held_while_the_clock_went_a_day_on_run(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    jobs = _taken(store, clock, 5)
    clock.now += RESULT_KEEP_S

    assert [store.begin(job) for job in jobs] == [True] * 5


def test_a_job_nobody_knows_pushes_out_none_that_came_due(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    jobs = _taken(store, clock, 2)
    for n in range(MAX_RESULTS + 1):
        clock.now += 1
        assert store.begin(Job(n + 100, "remind", "x", "none", "", (), 0, clock.now)) is None

    assert [store.begin(job) for job in jobs] == [True] * 2


def test_jobs_that_are_held_push_out_none_that_ran(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    (job,) = _taken(store, clock, 1)
    assert store.begin(job)
    held = [job for _ in range(3) for job in _taken(store, clock, 50)]
    assert len(held) > MAX_RESULTS

    assert store.begin(job) is False


def test_the_note_that_a_job_came_due_is_listed_only_as_long_as_any_other(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    jobs = _taken(store, clock, 2)
    clock.now += RESULT_KEEP_S - 1
    assert len(store.listing()[1]) == 2
    clock.now += 1
    assert store.listing()[1] == []

    assert [job.id for job in store.cancel(None)] == [job.id for job in jobs]  # still held


def test_a_note_that_a_job_came_due_does_not_come_back(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    (job,) = _taken(store, clock, 1)
    assert store.begin(job)
    clock.now += RESULT_KEEP_S
    store.add({"text": "tea", "in_minutes": 5})  # the note that it began is too old, and goes

    assert store.begin(job) is None


def test_a_job_whose_note_is_gone_is_not_run(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "in_minutes": 30})
    clock.now += 30 * 60
    (due,) = store.take_due()
    (tmp_path / "state" / "schedule.json").unlink()

    assert store.begin(due.job) is None  # nobody knows whether it ran
    assert store.begin(due.job) is False  # and that is told once

    assert [ran.outcome for ran in store.listing()[1] if ran.job.id == 1] == ["missed"]


def _next_service(tmp_path: Path, clock: _Clock) -> JobStore:
    """Return the store as the voice service has it after it was started again."""
    return JobStore(tmp_path / "state" / "schedule.json", clock, clock.steady)


@pytest.mark.parametrize("repeat", ["none", "daily"])
def test_a_job_that_was_held_as_the_service_ended_is_given_by_the_next(
    tmp_path: Path, repeat: str
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "at": "10:30", "repeat": repeat})
    clock.now += 30 * 60
    (held,) = store.take_due()
    clock.now += 60

    after = _next_service(tmp_path, clock)

    assert after.take_due() == [Due(held.job, 60)]
    clock.now += POLL_S
    assert after.take_due() == []  # once
    assert after.begin(held.job) is True
    assert store.begin(held.job) is False


def test_a_held_job_that_is_due_again_is_given_once_by_the_next_service(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "repeat": "every", "every_minutes": 30})
    clock.now += 30 * 60
    assert store.take_due()
    clock.now += 30 * 60

    (due,) = _next_service(tmp_path, clock).take_due()

    assert (due.job.next, due.late_s) == (clock.now, 0)


@pytest.mark.parametrize("ended", ["completed", "missed", "stopped", "failed", "cancelled"])
def test_a_job_whose_end_is_known_is_not_given_again(tmp_path: Path, ended: Outcome) -> None:
    store, clock = _store(tmp_path)
    (job,) = _taken(store, clock, 1)
    assert store.begin(job)
    store.note(job, ended)

    assert _next_service(tmp_path, clock).take_due() == []


def test_a_job_that_began_and_never_ended_is_told_of_once(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    (job,) = _taken(store, clock, 1)
    assert store.begin(job)

    after = _next_service(tmp_path, clock)
    (left,) = after.take_due()

    assert left.job == job
    assert after.begin(job) is None  # nobody knows how far it came, so it is not done again
    assert after.begin(job) is False
    clock.now += POLL_S
    assert after.take_due() == _next_service(tmp_path, clock).take_due() == []


def test_a_job_that_began_waits_to_be_told_of_before_it_comes_again(tmp_path: Path) -> None:
    # The note that it is due again would take the place of the one that it began.
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "repeat": "every", "every_minutes": 30})
    clock.now += 30 * 60
    (began,) = store.take_due()
    assert store.begin(began.job)
    clock.now += 30 * 60
    after = _next_service(tmp_path, clock)

    assert [due.job for due in after.take_due()] == [began.job]
    clock.now += 60  # dictation holds it
    assert after.take_due() == []
    assert [due.job for due in _next_service(tmp_path, clock).take_due()] == [began.job]

    assert after.begin(began.job) is None
    clock.now += POLL_S
    (due,) = after.take_due()
    assert due.job.next == began.job.next + 30 * 60
    assert after.begin(due.job) is True


def test_what_was_left_is_given_once_the_file_can_be_read(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    (job,) = _taken(store, clock, 1)
    path = tmp_path / "state" / "schedule.json"
    path.chmod(0o644)
    after = _next_service(tmp_path, clock)
    assert after.take_due() == []

    path.chmod(0o600)
    clock.now += POLL_S

    assert [due.job for due in after.take_due()] == [job]


def test_the_jobs_file_is_read_again_once_it_is_private_again(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    path = tmp_path / "state" / "schedule.json"
    path.chmod(0o644)
    assert store.take_due() == []

    path.chmod(0o600)  # as Jarvis tells the owner to
    clock.now += 5 * 60

    assert [due.job.text for due in store.take_due()] == ["tea"]


def _days(store: JobStore, clock: _Clock, hours: int) -> list[str]:
    """Return the times that are given in so many hours, each run as it comes."""
    given: list[str] = []
    for _ in range(hours * 12):
        clock.now += 5 * 60
        given += _look(store)
    return given


def _look(store: JobStore) -> list[str]:
    """Return the times that one look gives, each run as it comes."""
    given: list[str] = []
    for due in store.take_due():
        if store.begin(due.job):
            store.note(due.job, "missed" if due.missed else "completed")
            given += [] if due.missed else [_local(due.job.next).strftime("%d %H:%M")]
    return given


@pytest.mark.parametrize(
    ("args", "given"),
    [
        ({"at": "08:00", "repeat": "daily"}, ["21 08:00", "22 08:00"]),
        ({"repeat": "every", "every_minutes": 720}, ["20 22:00", "21 10:00", "21 22:00"]),
    ],
)
@pytest.mark.parametrize("ahead", [23 * 3600, 86400, 2 * 86400, YEAR])
@pytest.mark.parametrize("restart", [False, True])
def test_a_clock_that_was_ahead_for_one_look_loses_no_time_to_come(
    tmp_path: Path, args: dict[str, Any], given: list[str], ahead: int, *, restart: bool
) -> None:
    # Ahead by a day, the next time in the file is the same before and after the look.
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", **args})
    clock.put(ahead)
    # The latest time up to then by that clock is judged, and every 12 hours that is just then.
    now = _local(clock.now).strftime("%d %H:%M")
    assert _look(store) == ([now] if "every" in args.values() and ahead % (12 * 3600) == 0 else [])
    clock.put(-ahead)
    if restart:
        store = _next_service(tmp_path, clock)

    assert _days(store, clock, 47) == given


@pytest.mark.parametrize("args", [{"at": "10:30", "repeat": "daily"}, {"in_minutes": 30}])
def test_a_job_that_was_told_of_is_not_done_when_the_clock_goes_back_a_little(
    tmp_path: Path, args: dict[str, Any]
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "action": "do", **args})
    clock.now += 30 * 60
    (due,) = store.take_due()
    assert store.begin(due.job)  # and then the PC went off
    clock.now += 10
    after = _next_service(tmp_path, clock)
    assert [left.job for left in after.take_due()] == [due.job]
    assert after.begin(due.job) is None

    clock.now -= 30  # by the network

    for _ in range(60):
        assert after.take_due() == []
        clock.now += POLL_S


@pytest.mark.parametrize("args", [{"at": "10:30", "repeat": "daily"}, {"in_minutes": 30}])
@pytest.mark.parametrize("why", ["not private", "disk full"])
@pytest.mark.parametrize("began", [False, True])
@pytest.mark.parametrize("by", ["a look", "a write"])
def test_a_job_that_was_told_of_though_the_file_could_not_say_so_is_never_done(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, Any],
    why: str,
    by: str,
    *,
    began: bool,
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", **args})
    clock.now += 30 * 60
    (due,) = store.take_due()
    if began:
        assert store.begin(due.job)
        store = _next_service(tmp_path, clock)
        assert [left.job for left in store.take_due()] == [due.job]
    path = tmp_path / "state" / "schedule.json"
    with monkeypatch.context() as broken:
        if why == "disk full":
            broken.setattr(StateFile, "write", _disk_full)
        else:
            path.chmod(0o644)
        with pytest.raises((OSError, OperationError)):  # so the voice says that it may be missed
            store.begin(due.job)
    if why == "not private":
        path.chmod(0o600)

    clock.now += POLL_S
    if by == "a look":
        assert store.take_due() == []
    else:
        store.add({"text": "tea", "in_minutes": 600})

    assert _next_service(tmp_path, clock).take_due() == []
    assert store.begin(due.job) is False
    noted = path.stat().st_ino
    for _ in range(2):
        clock.now += POLL_S
        assert store.take_due() == []
    assert path.stat().st_ino == noted  # and it is noted once
    clock.now += POLL_S
    assert not store.may_be_due()  # nothing is left to note


def test_a_cancel_stays_when_the_job_was_told_of_meanwhile(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    (job,) = _taken(store, clock, 1)
    _next_service(tmp_path, clock).cancel(job.id)
    path = tmp_path / "state" / "schedule.json"
    path.chmod(0o644)
    with pytest.raises(OperationError):
        store.begin(job)
    path.chmod(0o600)
    clock.now += POLL_S

    assert store.take_due() == []

    assert [ran.outcome for ran in store.listing()[1]] == ["cancelled"]


def test_a_time_that_passed_as_the_pc_slept_is_told_of_after_a_clock_that_was_ahead(
    tmp_path: Path,
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "action": "do", "at": "08:00", "repeat": "daily"})
    clock.now += YEAR
    _look(store)
    clock.now = FRIDAY_10 + 60
    assert store.take_due() == []

    clock.now = _at(2026, 11, 21, 9, 0)  # the PC was asleep at 08:00

    assert [(due.job.next, due.missed) for due in store.take_due()] == [
        (_at(2026, 11, 21, 8, 0), True)
    ]
    clock.now += POLL_S
    assert store.take_due() == []  # once


def test_a_time_before_a_job_was_set_is_not_told_of_after_a_clock_that_was_behind(
    tmp_path: Path,
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "action": "do", "at": "08:00", "repeat": "daily"})
    clock.now -= 5 * 3600  # it is 05:00 by the PC's own clock
    store = _next_service(tmp_path, clock)
    assert store.take_due() == []

    clock.now += 60
    clock.put(5 * 3600)

    assert store.take_due() == []


def test_the_file_is_not_read_while_a_job_that_is_due_again_waits_to_be_told_of(
    tmp_path: Path,
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "repeat": "every", "every_minutes": 30})
    clock.now += 30 * 60
    (began,) = store.take_due()
    assert store.begin(began.job)
    clock.now += 30 * 60
    after = _next_service(tmp_path, clock)
    assert after.take_due()

    clock.now += POLL_S
    assert not after.may_be_due()

    assert after.begin(began.job) is None
    clock.now += POLL_S
    assert [due.job.next for due in after.take_due()] == [began.job.next + 30 * 60]


def test_a_time_that_passes_while_the_job_waits_to_be_told_of_comes_after_a_wrong_clock(
    tmp_path: Path,
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "at": "10:30", "repeat": "daily"})
    clock.now += YEAR + 30 * 60
    _look(store)
    clock.now += 86400
    (began,) = store.take_due()  # at a time that is a year off
    assert store.begin(began.job)
    clock.now = FRIDAY_10 + 60
    after = _next_service(tmp_path, clock)
    assert [due.job for due in after.take_due()] == [began.job]
    clock.now = FRIDAY_10 + 30 * 60 + 5  # dictation holds it
    _next_service(tmp_path, clock).add({"text": "tea", "in_minutes": 60})  # so the file is read
    assert after.take_due() == []
    clock.now += POLL_S
    assert not after.may_be_due()

    assert after.begin(began.job) is None
    clock.now += POLL_S

    assert [due.job.next for due in after.take_due()] == [FRIDAY_10 + 30 * 60]


def test_a_job_waits_for_no_other_that_had_its_number(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    (began,) = _taken(store, clock, 1)
    assert store.begin(began)
    after = _next_service(tmp_path, clock)
    assert after.take_due()
    (tmp_path / "state" / "schedule.json").unlink()
    assert after.add({"text": "tea", "in_minutes": 5}).id == began.id
    clock.now += 5 * 60
    assert after.take_due() == []

    after.begin(began)
    clock.now += POLL_S

    assert [due.job.text for due in after.take_due()] == ["tea"]


_NOT_A_JOB = {"id": 9, "action": "explode", "repeat": "none"}


@pytest.mark.parametrize(
    ("where", "entry"),
    [
        ("jobs", _NOT_A_JOB),
        ("jobs", "tea"),
        ("results", {"job": _NOT_A_JOB, "outcome": "due", "at": 1.0}),
        ("results", None),
    ],
)
@pytest.mark.parametrize("by", ["a look", "a write"])
def test_a_damaged_entry_is_kept_in_a_copy_and_logged_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, where: str, entry: object, by: str
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    path = tmp_path / "state" / "schedule.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if entry is None:
        data[where] = {"1": "done"}
    else:
        data[where].append(entry)
    path.write_text(json.dumps(data), encoding="utf-8")
    damaged = path.read_text(encoding="utf-8")

    for _ in range(3):
        if by == "a look":
            assert store.take_due() == []
        else:
            store.add({"text": "milk", "in_minutes": 5})
        clock.now += POLL_S

    (copy,) = path.parent.glob("schedule.json.bad-*")
    assert copy.read_text(encoding="utf-8") == damaged
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert [r.getMessage() for r in caplog.records if copy.name in r.getMessage()] == [
        f"1 entry of the saved reminders was damaged and left out; the file was kept as {copy.name}"
    ]
    assert store.jobs()[0].text == "tea"


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("where", ["a job", "a result", "a result's job"])
def test_an_entry_whose_time_is_no_number_is_left_out_and_the_others_come(
    tmp_path: Path, number: float, where: str
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "repeat": "every", "every_minutes": 30})
    clock.now += 30 * 60
    assert _look(store) == ["20 10:30"]
    store.add({"text": "tea", "in_minutes": 5})
    path = tmp_path / "state" / "schedule.json"
    held = json.loads(path.read_text(encoding="utf-8"))
    match where:
        case "a job":
            held["jobs"][0]["next"] = number
        case "a result":
            held["results"][0]["at"] = number
        case _:
            held["results"][0]["job"]["next"] = number
    path.write_text(json.dumps(held), encoding="utf-8")

    clock.now += 5 * 60

    assert [due.job.text for due in _next_service(tmp_path, clock).take_due()] == ["tea"]
    assert len(list(path.parent.glob("schedule.json.bad-*"))) == 1


def test_a_jobs_file_without_results_is_not_damaged(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    path = tmp_path / "state" / "schedule.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["results"]  # as an early version wrote it
    path.write_text(json.dumps(data), encoding="utf-8")
    clock.now += 5 * 60

    assert [due.job.text for due in store.take_due()] == ["tea"]
    assert list(path.parent.glob("*.bad-*")) == []


def test_a_damaged_entry_keeps_no_reminder_from_coming_when_no_copy_can_be_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    path = tmp_path / "state" / "schedule.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["jobs"].append(_NOT_A_JOB)
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr("os.link", _disk_full)
    clock.now += 5 * 60

    assert [due.job.text for due in store.take_due()] == ["tea"]


_DAMAGED = "The saved reminders and scheduled requests were damaged, so none of them will come."


@pytest.mark.parametrize("found_by", ["the service", "the chat"])
@pytest.mark.parametrize(
    "damaged",
    ["not json", *(f'{{"version": 1, "jobs": {jobs}}}' for jobs in ("null", "{}", '"tea"'))],
)
def test_a_damaged_jobs_file_is_told_of_as_a_reminder(
    tmp_path: Path, found_by: str, damaged: str
) -> None:
    store, clock = _store(tmp_path)
    path = tmp_path / "state" / "schedule.json"
    chat = _next_service(tmp_path, clock)
    chat.add({"text": "tea", "in_minutes": 5})
    assert store.take_due() == []
    path.write_text(damaged, encoding="utf-8")
    if found_by == "the chat":
        chat.add({"text": "milk", "in_minutes": 60})
    clock.now += POLL_S

    (due,) = store.take_due()

    assert (due.job.action, due.job.repeat, due.late_s) == (
        "remind",
        "none",
        pytest.approx(0, abs=2),
    )
    assert due.job.text.startswith(_DAMAGED)
    (aside,) = path.parent.glob("schedule.json.bad-*")
    assert aside.read_text(encoding="utf-8") == damaged
    after = _next_service(tmp_path, clock)  # it stopped while dictation held it
    assert [left.job for left in after.take_due()] == [due.job]
    assert after.begin(due.job)
    after.note(due.job, "completed")
    clock.now += POLL_S
    assert after.take_due() == _next_service(tmp_path, clock).take_due() == []


def test_a_damaged_jobs_file_is_told_of_once_the_disk_has_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    (tmp_path / "state" / "schedule.json").write_text("not json", encoding="utf-8")
    with monkeypatch.context() as full:
        full.setattr(StateFile, "write", _disk_full)
        for _ in range(3):
            clock.now += POLL_S
            with pytest.raises(OSError, match="full"):
                store.take_due()
    clock.now += POLL_S

    (due,) = store.take_due()

    assert due.job.text.startswith(_DAMAGED)


def test_a_jobs_file_that_cannot_be_set_aside_is_not_written_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    path = tmp_path / "state" / "schedule.json"
    path.write_text('{"version": 1, "jobs": {"1": "tea"}}', encoding="utf-8")
    monkeypatch.setattr(StateFile, "set_aside", lambda _self: None)

    with pytest.raises(OperationError, match="could not be read"):
        store.add({"text": "milk", "in_minutes": 5})

    assert "tea" in path.read_text(encoding="utf-8")


def test_a_damaged_entry_on_a_full_disk_pushes_out_no_older_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    path = tmp_path / "state" / "schedule.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["jobs"].append(_NOT_A_JOB)
    path.write_text(json.dumps(data), encoding="utf-8")
    older = path.with_name("schedule.json.bad-20261101T000000Z-000000000")
    older.write_text("older", encoding="utf-8")
    with monkeypatch.context() as full:
        full.setattr(StateFile, "write", _disk_full)
        for _ in range(6):
            clock.now += POLL_S
            with pytest.raises(OSError, match="full"):
                store.take_due()
    clock.now += POLL_S
    assert store.take_due() == []

    assert older.exists()
    assert len(list(path.parent.glob("schedule.json.bad-*"))) == 2


@pytest.mark.parametrize("behind", [9, 20, 3 * 60, 5 * 60, 23 * 60])
@pytest.mark.parametrize("every", [5, 30, 60])
@pytest.mark.parametrize("was_ahead", [False, True])
def test_a_clock_that_was_behind_for_one_look_brings_no_time_back(
    tmp_path: Path, behind: int, every: int, *, was_ahead: bool
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "repeat": "every", "every_minutes": every})
    if was_ahead:
        clock.now += YEAR
        _look(store)
        clock.now -= YEAR
        assert store.take_due() == []
    given = _days(store, clock, 26)
    assert len(given) == 26 * 60 // every
    clock.now += 60
    clock.put(-behind * 60)
    assert store.take_due() == []

    clock.now += 1
    clock.put(behind * 60)

    assert store.take_due() == []
    assert len(_days(store, clock, 2)) == 2 * 60 // every


@pytest.mark.parametrize("gap", [200, 330, 3000])
@pytest.mark.parametrize("behind", [5 * 60, 10 * 60, 20 * 60, 150 * 60])
@pytest.mark.parametrize("every", [5, 60])
def test_a_clock_that_was_behind_after_a_while_without_a_look_brings_no_time_back(
    tmp_path: Path, gap: int, behind: int, every: int
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "action": "do", "repeat": "every", "every_minutes": every})
    _days(store, clock, 26)
    last = clock.now

    clock.now += gap  # the PC slept, or an answer took long
    clock.put(-behind)
    given = store.take_due()
    clock.put(behind)
    for _ in range(3):
        clock.now += POLL_S
        given += store.take_due()

    passed = [last + n * every * 60 for n in range(1, int(gap // (every * 60)) + 1)]
    assert [due.job.next for due in given] == passed[-1:]


@pytest.mark.parametrize("action", ["remind", "do"])
def test_a_time_just_before_a_look_with_the_clock_ahead_is_judged_by_the_right_one(
    tmp_path: Path, action: str
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "action": action, "at": "13:00", "repeat": "daily"})
    clock.now = _at(2026, 11, 20, 12, 59)
    assert store.take_due() == []

    clock.now += 2 * 60
    clock.put(3 * 3600)
    assert store.take_due() == []
    clock.put(-3 * 3600)
    clock.now += POLL_S
    assert store.take_due() == []
    clock.now += POLL_S

    (due,) = store.take_due()
    assert due.job.next == _at(2026, 11, 20, 13, 0)
    assert not due.missed


@pytest.mark.parametrize("action", ["remind", "do"])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    ("args", "until", "latest"),
    [
        ({"at": "09:00", "repeat": "daily"}, (23, 9, 3), (23, 9)),
        ({"at": "09:00", "repeat": "weekdays"}, (23, 9, 3), (23, 9)),
        ({"repeat": "every", "every_minutes": 60}, (20, 18, 1), (20, 18)),
    ],
)
def test_the_latest_of_the_times_that_passed_is_the_one_that_counts(
    tmp_path: Path,
    action: str,
    args: dict[str, Any],
    until: tuple[int, int, int],
    latest: tuple[int, int],
    *,
    restart: bool,
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "action": action, **args})
    clock.now += 30 * 60
    assert store.take_due() == []

    clock.now = _at(2026, 11, *until)  # the PC was off, or it slept
    if restart:
        store = _next_service(tmp_path, clock)

    (due,) = store.take_due()
    assert due.job.next == _at(2026, 11, *latest, 0)
    assert not due.missed
    assert store.begin(due.job)
    assert [job.next > clock.now for job in store.jobs()] == [True]


def test_a_time_that_could_not_be_taken_as_the_clock_came_right_comes_at_the_next_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The file stays as it is, so nothing but the store itself can know that the look failed.
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "at": "13:00", "repeat": "daily"})
    clock.now = _at(2026, 11, 20, 12, 55)
    clock.put(400 * 86400)
    for _ in range(3):
        _look(store)
        clock.now += POLL_S
    clock.put(-400 * 86400)
    clock.now = _at(2026, 11, 20, 13, 0) + 5
    with monkeypatch.context() as full:
        full.setattr(StateFile, "write", _disk_full)
        assert store.take_due() == []  # the clock was just set, so the next look goes by it
        clock.now += POLL_S
        with pytest.raises(OSError, match="full"):
            store.take_due()

    clock.now += POLL_S

    assert _look(store) == ["20 13:00"]


def test_the_store_goes_by_a_clock_that_nobody_sets_and_that_goes_on_in_sleep() -> None:
    assert boot_clock in (JobStore.__init__.__defaults__ or ())


@pytest.mark.parametrize("why", ["disk full", "not private"])
def test_a_corrected_time_that_could_not_be_taken_comes_at_the_next_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "at": "13:00", "repeat": "daily"})
    clock.now += YEAR
    _look(store)
    clock.now -= YEAR
    assert store.take_due() == []
    clock.now = _at(2026, 11, 20, 13, 0)
    path = tmp_path / "state" / "schedule.json"
    with monkeypatch.context() as full:
        if why == "disk full":
            full.setattr(StateFile, "write", _disk_full)
            with pytest.raises(OSError, match="full"):
                store.take_due()
        else:
            path.chmod(0o644)
            assert store.take_due() == []
            clock.now += POLL_S
            assert not store.may_be_due()
            path.chmod(0o600)

    clock.now += POLL_S

    assert _look(store) == ["20 13:00"]


def test_a_corrected_time_is_kept_when_another_job_could_not_be_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "at": "13:00", "repeat": "daily"})
    clock.now += YEAR
    _look(store)
    clock.now -= YEAR
    assert store.take_due() == []  # the clock was just set, so the next look goes by it
    _next_service(tmp_path, clock).add({"text": "tea", "in_seconds": 1})
    clock.now += POLL_S
    with monkeypatch.context() as full:
        full.setattr(StateFile, "write", _disk_full)
        with pytest.raises(OSError, match="full"):
            store.take_due()  # the first look that goes by the right clock

    clock.now = _at(2026, 11, 20, 13, 0) + 5

    assert "20 13:00" in _look(store)


def test_no_jobs_file_is_nothing_to_tell_of(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)

    assert store.take_due() == []
    assert not (tmp_path / "state" / "schedule.json").exists()


@pytest.mark.parametrize(
    ("args", "given"),
    [
        ({"at": "08:00", "repeat": "daily"}, ["21 08:00", "22 08:00"]),
        ({"at": "08:00", "repeat": "weekends"}, ["21 08:00", "22 08:00"]),
        ({"repeat": "every", "every_minutes": 720}, ["20 22:00", "21 10:00", "21 22:00"]),
    ],
)
@pytest.mark.parametrize("looks", [1, 3], ids=["for one look", "for some looks"])
@pytest.mark.parametrize("restart", [False, True])
def test_a_clock_that_was_ahead_silences_no_repeating_job(
    tmp_path: Path, args: dict[str, Any], given: list[str], looks: int, *, restart: bool
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", **args})
    clock.now += YEAR
    for _ in range(looks):
        _days(store, clock, 1)
    clock.now = FRIDAY_10 + 60
    if restart:
        store = _next_service(tmp_path, clock)

    assert _days(store, clock, 47) == given


@pytest.mark.parametrize(
    "args", [{"at": "10:30", "repeat": "daily"}, {"repeat": "every", "every_minutes": 30}]
)
@pytest.mark.parametrize("held", [False, True])
def test_a_time_that_was_done_does_not_come_again_when_the_clock_goes_back_a_little(
    tmp_path: Path, args: dict[str, Any], *, held: bool
) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", **args})
    clock.now += 30 * 60
    (due,) = store.take_due()
    after = store.jobs()
    if not held:
        assert store.begin(due.job)
        store.note(due.job, "completed")

    clock.now -= 3  # by the network

    for _ in range(10):
        assert store.take_due() == []
        clock.now += POLL_S
    assert store.jobs() == after


@pytest.mark.parametrize("behind", [2 * 86400, 30 * YEAR])
@pytest.mark.parametrize("done", [False, True])
@pytest.mark.parametrize(
    "args", [{"at": "10:30", "repeat": "daily"}, {"repeat": "every", "every_minutes": 30}]
)
def test_a_clock_that_was_behind_loses_and_repeats_no_job(
    tmp_path: Path, args: dict[str, Any], behind: int, *, done: bool
) -> None:
    # A PC whose own clock has stopped has the wrong time until the network tells it.
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", **args})
    clock.now += 86400
    _days(store, clock, 24)  # to 10:00, so that there are times it ran at
    clock.now += 30 * 60
    if done:
        (due,) = store.take_due()
        assert store.begin(due.job)
        store.note(due.job, "completed")
    expected = clock.now
    clock.now -= behind
    store = _next_service(tmp_path, clock)
    assert store.take_due() == []

    clock.now += 60
    clock.put(behind)
    assert store.take_due() == []  # the clock was just set, so the next look goes by it
    clock.now += POLL_S

    assert [(due.job.next, due.late_s) for due in store.take_due()] == (
        [] if done else [(expected, 60 + POLL_S)]
    )


def test_what_was_left_is_given_though_the_first_write_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clock = _store(tmp_path)
    (job,) = _taken(store, clock, 1)
    store.add({"text": "tea", "in_minutes": 1})
    clock.now += 60
    after = _next_service(tmp_path, clock)
    with monkeypatch.context() as full:
        full.setattr(StateFile, "write", _disk_full)
        with pytest.raises(OSError, match="full"):
            after.take_due()

    clock.now += POLL_S

    assert [due.job.text for due in after.take_due()] == [job.text, "tea"]


def _disk_full(*_args: object, **_kwargs: object) -> None:
    raise OSError(28, "the disk is full")


def test_a_first_time_that_is_far_off_stays(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "a", "repeat": "every", "every_minutes": 30, "in_minutes": 600})
    store.add({"text": "b", "at": "18:00", "day": "thursday", "repeat": "weekly"})
    before = store.jobs()

    after = _next_service(tmp_path, clock)
    for _ in range(9 * 12):
        clock.now += 5 * 60
        assert store.take_due() == after.take_due() == []

    assert store.jobs() == before


def test_the_first_time_after_now_is_the_next_of_a_job_whose_clock_was_right() -> None:
    for args in ({"at": "01:30", "repeat": "daily"}, {"repeat": "every", "every_minutes": 7}):
        job = _plan(now=_at(2026, 10, 24, 3, 0), **args)
        for _ in range(300):
            later = following(job, job.next)
            assert later is not None
            for now in (job.next, (job.next + later) / 2, later - 0.001):
                assert earliest(job, now) == later
            job = replace(job, next=later)


def _renumbered(tmp_path: Path) -> tuple[JobStore, _Clock, Job]:
    """Return a store whose file was removed while a job was held, and that job.

    The new file counts from 1 again.
    """
    store, clock = _store(tmp_path)
    (held,) = _taken(store, clock, 1)
    (tmp_path / "state" / "schedule.json").unlink()
    return store, clock, held


def test_a_held_job_whose_number_another_has_is_told_of(tmp_path: Path) -> None:
    store, clock, held = _renumbered(tmp_path)
    (other,) = _taken(store, clock, 1)
    assert (other.id, other != held) == (held.id, True)

    assert store.begin(held) is None
    store.note(held, "missed")

    assert store.begin(other) is True  # what is known of it is its own
    store.note(held, "missed")
    assert [ran.outcome for ran in store.listing()[1]] == ["started"]


def test_an_earlier_time_of_a_job_that_has_come_again_is_not_run(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    store.add({"text": "stretch", "repeat": "every", "every_minutes": 30})
    taken: list[Job] = []
    for _ in range(2):
        clock.now += 30 * 60
        taken += [due.job for due in store.take_due()]
    earlier, latest = taken

    assert store.begin(earlier) is False
    assert store.begin(latest) is True


@pytest.mark.parametrize("why", ["not private", "newer"])
def test_reminders_that_cannot_be_read_are_not_said_to_be_none(tmp_path: Path, why: str) -> None:
    ops, store = _ops(tmp_path)
    store.add({"text": "tea", "in_minutes": 5})
    path = tmp_path / "state" / "schedule.json"
    if why == "newer":
        path.write_text('{"version": 2, "jobs": []}', encoding="utf-8")
    else:
        path.chmod(0o644)
    kept = path.read_text(encoding="utf-8")

    for name, args in (("schedule_list", {}), ("schedule_cancel", {"id": "1"})):
        with pytest.raises(OperationError, match="it is not known which there are") as caught:
            _run(ops, name, **args)
        assert "Tell the owner" in str(caught.value)
    assert ops.cancel_summary({"id": "1"}) == "cancel job number 1"
    assert path.read_text(encoding="utf-8") == kept


HOLDS: Final = """
import fcntl, sys
file = open(sys.argv[1])
fcntl.flock(file, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.read()
"""


@pytest.mark.parametrize("restarted", [False, True])
def test_a_job_that_a_busy_file_keeps_from_beginning_is_still_to_be_done(
    tmp_path: Path, *, restarted: bool
) -> None:
    _unused, _also, clock = _ops_and_clock(tmp_path)
    path = tmp_path / "state" / "schedule.json"
    store = JobStore(path, clock, clock)
    job = store.add({"text": "pause the music", "action": "do", "in_minutes": 5})
    clock.now += 300
    assert [due.job for due in store.take_due()] == [job]
    if restarted:  # it began then, and nobody knows whether it was done
        assert store.begin(job) is True
        store = JobStore(path, clock, clock)
        assert [due.job for due in store.take_due()] == [job]
    known = store.memory()

    with path.with_name(f"{path.name}.lock").open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        began = time.monotonic()
        with pytest.raises(BusyError):
            store.begin(job)
        assert store.memory() == known
        with pytest.raises(BusyError):
            store.look(clock.now, clock.now)
        assert time.monotonic() - began < 4  # the voice hears nothing meanwhile

    assert store.begin(job) is (None if restarted else True)


def test_a_program_stopped_with_the_lock_holds_nobody_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops, store, clock = _ops_and_clock(tmp_path)
    _run(ops, "schedule_add", text="stretch", in_minutes=30)
    path = tmp_path / "state" / "schedule.json"
    kept = path.read_text(encoding="utf-8")
    clock.now += 30 * 60
    monkeypatch.setattr(schedule, "WAIT_S", 0.1)
    with subprocess.Popen(
        [sys.executable, "-c", HOLDS, f"{path}.lock"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as other:
        assert other.stdout is not None
        assert other.stdout.readline() == b"held\n"
        os.kill(other.pid, signal.SIGSTOP)
        try:
            began = time.monotonic()
            with pytest.raises(OperationError, match="in use by another program"):
                store.take_due()
            assert time.monotonic() - began < 2  # the voice hears nothing meanwhile
            clock.now += POLL_S
            assert store.take_due() == []  # it goes on listening, and does not wait again
            for name, args in (("schedule_list", {}), ("schedule_cancel", {"id": "1"})):
                with pytest.raises(OperationError, match="nothing was changed"):
                    _run(ops, name, **args)
            assert ops.cancel_summary({"id": "1"}) == "cancel job number 1"
            assert path.read_text(encoding="utf-8") == kept
        finally:
            other.kill()

    clock.now += PAUSE_DUE_S
    (due,) = store.take_due()  # nothing was lost, and it says how late it is
    assert (due.job.text, due.late_s) == ("stretch", POLL_S + PAUSE_DUE_S)
    store.add({"text": "tea", "in_seconds": 1})
    clock.now += POLL_S
    assert [due.job.text for due in store.take_due()] == ["tea"]  # at once again
