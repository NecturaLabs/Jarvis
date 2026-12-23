"""Reminders and scheduled requests: set, listed and cancelled by the owner, said when due.

A job is a reminder (words Jarvis says) or a request (words Jarvis acts on, as if the owner had
said them then), once or again and again: every day, on weekdays, at weekends, every week, or
every so many minutes. The jobs live in one private file in the state folder (mode 0600), so the
chat window and `jarvisctl -p` can set them; only the voice service (`jarvisctl run`) says them,
between requests, since Jarvis replies by voice only. A scheduled request goes through the agent
like any other: policy, the refusal of a serious call (ADR 0033), the cap on actions and the audit.

A job whose time passed while the voice service was not running, the PC slept or Jarvis was
paused is late: a one-off reminder is still said up to `LATE_REMINDER_S` late, and says when it
was due, and later than that Jarvis says once that it may have been missed; anything else later
than `LATE_S` is not done, but audited as missed, and a repeating job moves on to its next time. A
request is never run hours late: "pause the music at midnight" is wrong at breakfast.

The file also keeps how each job's latest run went (`Ran`): due, missed, started, completed,
stopped, failed or cancelled (declined, for a run from before ADR 0041), and when, so
`schedule_list` can say whether it happened.
"due" is written when a job is taken, before the voice serves it (it may hold it while the owner
dictates); a job taken but not yet run can still be cancelled, and the voice then does not run it
(`begin`). One that was still held when the service ended is given to the next. "started" is
written before a job runs, so a job whose run Jarvis never finished (it was stopped or crashed)
says so; it is never run again for that time, and the next service says once that it may not have
been done. A result is kept while its
job is listed, and for `RESULT_KEEP_S` after that; "due" is kept until the job is begun or
cancelled, since without it the job would not be run.
"""

import contextlib
import fcntl
import logging
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, TypeIs, cast

from jarvis import contract
from jarvis.clock import boot_clock
from jarvis.jsonutil import obj, objs
from jarvis.operations import (
    ArgumentError,
    Operation,
    OperationError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin
from jarvis.statefile import NewerStateError, StateFile
from jarvis_host import announce
from jarvis_host.web.ops import spoken_time

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable
    from pathlib import Path

log = logging.getLogger(__name__)

FILE_VERSION = 1
_LIMITS: Final[dict[str, Any]] = contract.SCHEDULE["limits"]
_WRONG: Final[dict[str, str]] = contract.SCHEDULE["wrong"]
_SAID: Final[dict[str, str]] = contract.SCHEDULE["said"]
_UNREAD: Final[dict[str, str]] = contract.SCHEDULE["unread"]
_DUE: Final[dict[str, str]] = contract.SCHEDULE["due"]
_WHEN: Final[dict[str, str]] = contract.SCHEDULE["when"]
MAX_JOBS: Final[int] = _LIMITS["jobs"]
MAX_TEXT: Final[int] = _LIMITS["text"]
MAX_IN_MINUTES: Final[int] = _LIMITS["in_minutes"]  # a week ahead
MAX_IN_SECONDS: Final[int] = _LIMITS["in_seconds"]  # past an hour, minutes say it
# A one-off job due sooner than this is said in seconds.
_IN_SECONDS_UNDER: Final[int] = _LIMITS["seconds_under"]
MIN_EVERY_MINUTES: Final[int] = _LIMITS["every_minutes_min"]
MAX_EVERY_MINUTES: Final[int] = _LIMITS["every_minutes_max"]
LATE_S: Final = float(
    _LIMITS["late_s"]
)  # later than this, a request or a repeating one is not done
# A one-off reminder is still said this late.
LATE_REMINDER_S: Final = float(_LIMITS["late_reminder_s"])
# How long the file's lock is waited for: another program may have stopped while it holds it.
WAIT_S: Final[float] = _LIMITS["wait_s"]
WAIT_DUE_S: Final[float] = _LIMITS["wait_due_s"]  # by the voice, which hears nothing meanwhile
PAUSE_DUE_S: Final[float] = _LIMITS["pause_due_s"]  # before the voice tries again after that
_LOOK_S = 0.01  # between two tries for the lock
POLL_S: Final = float(_LIMITS["poll_s"])  # how often the voice service looks at the jobs file
# A run's result is listed this long after its job is gone.
RESULT_KEEP_S: Final = float(_LIMITS["result_keep_s"])
MAX_RESULTS: Final[int] = _LIMITS["results"]

type Action = Literal["remind", "do"]
type Repeat = Literal["none", "daily", "weekdays", "weekends", "weekly", "every"]
type Outcome = Literal[
    "due", "missed", "started", "completed", "stopped", "declined", "failed", "cancelled"
]
ACTIONS: tuple[Action, ...] = ("remind", "do")
REPEATS: tuple[Repeat, ...] = ("none", "daily", "weekdays", "weekends", "weekly", "every")
OUTCOMES: tuple[Outcome, ...] = (
    "due",
    "missed",
    "started",
    "completed",
    "stopped",
    "declined",  # kept for a run from before ADR 0041, when the owner could say no
    "failed",
    "cancelled",
)
_OUTCOME_WORDS: Final[dict[str, str]] = contract.SCHEDULE["outcomes"]
DAY_NAMES: Final[tuple[str, ...]] = tuple(contract.SCHEDULE["days"])
_DAYS_OF: dict[str, tuple[int, ...]] = {"weekdays": (0, 1, 2, 3, 4), "weekends": (5, 6)}
_CLOCK = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
_WEEK = 7
_HOUR = 60


@dataclass(frozen=True, slots=True)
class Job:
    """One reminder or scheduled request; `next` is when it is due, in seconds since the epoch.

    `at` is the time of day ("07:30") it repeats at, `days` the weekdays (0 is Monday) for
    `weekdays`, `weekends` and `weekly`, and `every` the minutes between two of an `every` job.
    `foreign` says the request that added it was heard in PC audio, and `outside` holds the
    origins of the outside text that request had seen (`operations.Request`): a scheduled
    request runs with both, so what could steer it then still counts when it is due.
    """

    id: int
    action: Action
    text: str
    repeat: Repeat
    at: str
    days: tuple[int, ...]
    every: int
    next: float
    foreign: bool = False
    outside: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Due:
    """A job whose time came: what to do with it, and how late it is."""

    job: Job
    late_s: float

    @property
    def missed(self) -> bool:
        """Whether it came too late to be done."""
        limit = (
            LATE_REMINDER_S if self.job.action == "remind" and self.job.repeat == "none" else LATE_S
        )
        return self.late_s > limit


@dataclass(frozen=True, slots=True)
class Ran:
    """How a job's latest run went, and when it was recorded, in seconds since the epoch."""

    job: Job
    outcome: Outcome
    at: float


_SAYS_LATE_S: Final[int] = _LIMITS["says_late_s"]  # a reminder later than this says how late it is
_ONE_HOUR_S = 3600.0
# A delay shorter than this many minutes is said in minutes.
_IN_MINUTES_UNDER: Final[int] = _LIMITS["minutes_under"]


def reminder_words(due: Due) -> str:
    """Return what Jarvis says for a due reminder: its words, and how late it is when it is late."""
    if due.late_s <= _SAYS_LATE_S:
        return f"{announce.REMINDER_LABEL}{due.job.text}"
    minutes = round(due.late_s / 60)
    if minutes < _IN_MINUTES_UNDER:
        ago = _DUE["minutes"].format(count=minutes)
    else:
        hours = round(due.late_s / _ONE_HOUR_S)
        ago = _DUE["hour" if hours == 1 else "hours"].format(count=hours)
    return _DUE["late"].format(ago=ago, text=due.job.text)


def missed_words(job: Job) -> str:
    """Return what Jarvis says of a scheduled request that came too late to run."""
    return _DUE["missed"].format(text=job.text)


def unsure_words(job: Job) -> str:
    """Return what Jarvis says of a job that is not run, as nobody knows whether it was."""
    return _DUE[f"unsure_{job.action}"].format(text=job.text)


def scheduled_request(job: Job) -> str:
    """Return the words a scheduled request is handed to the agent with."""
    return _DUE["request"].format(text=job.text)


def _local(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch).astimezone()


def _at(day: datetime, clock: str) -> datetime:
    """Return `clock` ("07:30") on `day`'s date, in local time with that date's own offset."""
    hour, minute = (int(part) for part in clock.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=None).astimezone()


def same_job(one: Job, other: Job) -> bool:
    """Whether both are one job, of which each may be another time.

    Their number alone does not say so: a jobs file that was damaged or removed counts from 1 again.
    """
    return one == other or (one.repeat != "none" and replace(one, next=other.next) == other)


def _clock_of(text: str) -> str:
    """Return a time of day as "HH:MM".

    Raises:
        ArgumentError: it is not one.
    """
    found = _CLOCK.fullmatch(text.strip())
    if found is None:
        raise ArgumentError(_WRONG["clock"])
    return f"{int(found.group(1)):02d}:{found.group(2)}"


_EVERY_DAY = tuple(range(_WEEK))
_OWN_DAYS = frozenset({"daily", "weekdays", "weekends", "every"})  # repeats that set their days
_REPEAT_OF: dict[str, Repeat] = {repeat: repeat for repeat in REPEATS}


def _next_on(days: tuple[int, ...], clock: str, after: float) -> float:
    """Return the first `clock` on one of `days` (never empty) later than `after`."""
    start = _local(after)
    moments = (_at(start + timedelta(days=ahead), clock) for ahead in range(_WEEK + 1))
    return next(m.timestamp() for m in moments if m.weekday() in days and m.timestamp() > after)


def following(job: Job, after: float) -> float | None:
    """Return when a job is due next after `after`, or None for a one-off job."""
    if job.repeat == "none":
        return None
    if job.repeat == "every":
        return max(job.next, earliest(job, after))
    return earliest(job, after)


def earliest(job: Job, after: float) -> float:
    """Return the first time of a repeating job after `after`, also when that is before `next`."""
    if job.repeat == "every":
        step = job.every * 60.0
        return job.next + (int((after - job.next) // step) + 1) * step
    return _next_on(job.days, job.at, after)


@dataclass(frozen=True, slots=True)
class _When:
    """The time arguments of `schedule_add`, checked."""

    minutes: int | None
    clock: str
    day: str
    every: int
    seconds: int | None = None


def _when_of(args: dict[str, Any]) -> _When:
    """Return the time arguments of `schedule_add`.

    Raises:
        ArgumentError: `at` is not a time of day, `day` not a day, or more than one of
            `in_seconds`, `in_minutes` and `at` is given.
    """
    minutes = args.get("in_minutes")
    seconds = args.get("in_seconds")
    clock = _clock_of(str(args["at"])) if args.get("at") else ""
    if sum(given is not None for given in (minutes, seconds, clock or None)) > 1:
        raise ArgumentError(_WRONG["one_time"])
    every = int(args.get("every_minutes") or 0)
    day = str(args.get("day", "")).strip().casefold()
    if args.get("repeat") in _OWN_DAYS:
        day = ""  # the repeat sets the days: a `day` beside it ("weekday") says nothing more
    if day and day not in {"today", "tomorrow", *DAY_NAMES}:
        raise ArgumentError(_WRONG["day"])
    return _When(
        None if minutes is None else int(minutes),
        clock,
        day,
        every,
        None if seconds is None else int(seconds),
    )


MAX_ORIGIN: Final[int] = _LIMITS[
    "origin"
]  # characters of one outside origin a job keeps ("web", "file", "memory")


def plan(args: dict[str, Any], now: float, ident: int) -> Job:
    """Return the job the arguments of `schedule_add` describe, due first after `now`.

    Raises:
        ArgumentError: the time is missing, said twice, in the past or does not fit the repeat.
    """
    action: Action = "do" if args.get("action") == "do" else "remind"
    repeat = _REPEAT_OF.get(str(args.get("repeat", "none")), "none")
    text = " ".join(str(args["text"]).split())
    when = _when_of(args)
    if (repeat == "every") != bool(when.every):
        raise ArgumentError(_WRONG["every"])
    if when.seconds is not None:
        if repeat != "none":
            raise ArgumentError(_WRONG["seconds"])
        return Job(ident, action, text, repeat, "", (), 0, now + float(when.seconds))
    if repeat == "every":
        first = now + 60.0 * (when.minutes if when.minutes is not None else when.every)
        if when.clock:
            first = _next_on(_EVERY_DAY, when.clock, now)
        return Job(ident, action, text, repeat, "", (), when.every, first)
    if repeat != "none":
        if not when.clock:
            raise ArgumentError(_WRONG["at"].format(repeat=repeat))
        days = _DAYS_OF.get(repeat, _EVERY_DAY)
        if repeat == "weekly":
            start = _local(now) + timedelta(days=1 if when.day == "tomorrow" else 0)
            days = (DAY_NAMES.index(when.day) if when.day in DAY_NAMES else start.weekday(),)
        first = _next_on(days, when.clock, now)
        return Job(ident, action, text, repeat, when.clock, days, 0, first)
    if when.minutes is not None:
        return Job(ident, action, text, repeat, "", (), 0, now + 60.0 * when.minutes)
    return Job(ident, action, text, repeat, "", (), 0, _once_at(when, now))


def _once_at(when: _When, now: float) -> float:
    """Return the next `when.clock` on `when.day` (today, tomorrow, a weekday), or the soonest.

    Raises:
        ArgumentError: no time was given, or it has passed today.
    """
    if not when.clock:
        raise ArgumentError(_WRONG["when"])
    today = _local(now)
    if when.day == "today":
        moment = _at(today, when.clock).timestamp()
        if moment <= now:
            raise ArgumentError(_WRONG["passed"].format(at=when.clock))
        return moment
    if when.day == "tomorrow":
        return _at(today + timedelta(days=1), when.clock).timestamp()
    days = (DAY_NAMES.index(when.day),) if when.day in DAY_NAMES else _EVERY_DAY
    return _next_on(days, when.clock, now)


def _on_day(moment: datetime, now: float, clock: str) -> str:
    """Return the day and time of `moment` as said from `now`: "tomorrow at 9:00 AM"."""
    days = (moment.date() - _local(now).date()).days
    if days in {0, 1}:
        return _WHEN["today" if days == 0 else "tomorrow"].format(clock=clock)
    return _dated("weekday" if days < _WEEK else "date", moment, clock)


def _dated(what: str, moment: datetime, clock: str) -> str:
    return _WHEN[what].format(
        weekday=f"{moment:%A}", day=moment.day, month=f"{moment:%B}", clock=clock
    )


def _repeating(job: Job, now: float, clock: str) -> str | None:
    """Return how a repeating job's times are said, or None for a one-off job."""
    if job.repeat == "every":
        moment = _local(job.next)
        if job.next < now:
            next_one = _WHEN["overdue"].format(since=_since(moment, now, clock))
        elif moment.date() == _local(now).date():
            next_one = _WHEN["next_at"].format(clock=clock)
        else:
            next_one = _WHEN["next"].format(when=_on_day(moment, now, clock))
        hours, minutes = divmod(job.every, _HOUR)
        if job.every == _HOUR:
            return _WHEN["every_hour"].format(next=next_one)
        if hours and not minutes:
            return _WHEN["every_hours"].format(count=hours, next=next_one)
        return _WHEN["every_minutes"].format(count=job.every, next=next_one)
    if job.repeat == "none":
        return None
    day = DAY_NAMES[job.days[0]].capitalize() if job.repeat == "weekly" else ""
    return _WHEN[job.repeat].format(clock=clock, weekday=day)


def _since(moment: datetime, now: float, clock: str) -> str:
    """Return a past `moment` as said from `now`: "9:00 AM", "yesterday at 9:00 AM"."""
    days = (_local(now).date() - moment.date()).days
    if days == 0:
        return clock
    if days == 1:
        return _WHEN["yesterday"].format(clock=clock)
    return _dated("past", moment, clock)


def spoken_when(job: Job, now: float, *, twelve_hour: bool) -> str:
    """Return when a job is due as it is said: "today at 7:30 AM", "every day at 7:30 AM".

    A job whose time passed with nothing to take it (the voice service was down) is overdue.
    """
    moment = _local(job.next)
    clock = spoken_time(moment, twelve_hour=twelve_hour)
    repeating = _repeating(job, now, clock)
    if repeating is not None:
        return repeating
    if job.next < now:
        return _WHEN["overdue"].format(since=_since(moment, now, clock))
    seconds = round(job.next - now)
    if 0 < seconds < _IN_SECONDS_UNDER:
        return _WHEN["second" if seconds == 1 else "seconds"].format(count=seconds)
    return _on_day(moment, now, clock)


class BusyError(OperationError):
    """Another program holds the jobs file and does not let go of it."""


class JobStore:
    """The jobs file: read and changed under a lock, so every Jarvis process sees one list."""

    def __init__(
        self,
        path: Path,
        clock: Callable[[], float] = time.time,
        steady: Callable[[], float] = boot_clock,
    ) -> None:
        """Keep the jobs in `path` (with a lock file beside it).

        `clock` is wall time, and `steady` a clock that nobody sets and that goes on while the PC
        sleeps (both for tests).
        """
        super().__init__()
        self._path = path
        self._file = StateFile(path, FILE_VERSION, "the saved reminders")
        self._clock = clock
        self._steady = steady
        self._seen: tuple[int, ...] | None = None
        self._soonest: float | None = None
        self._looked = float("-inf")
        self._busy_until = float("-inf")
        self._unheard = False  # whether an answer that may have had due jobs is missing
        self._hands_off: str | None = None  # why the file as read must never be written over
        self._results: list[Ran] = []  # as the file held them at the last read
        self._damaged = 0  # how many entries of the file could not be used, at the last read
        self._copied: tuple[int, ...] | None = None  # the file whose damaged entries have a copy
        self._lost = False  # whether a damaged file was set aside, and the new one does not say so
        # What was told of and not run, though the file could not be told so (`begin`). The next
        # write notes it.
        self._unnoted: list[Job] = []
        self._first = True  # no due jobs were looked for yet
        # What an earlier service began and never ended, until it was told of (`begin`).
        self._left: dict[int, Job] = {}
        # Up to when, by the steady clock, the times of each listed job were dealt with.
        self._looked_at: dict[Job, float] = {}
        self._apart: float | None = None  # the wall clock less the steady one, at the last look

    def memory(self) -> dict[str, Any]:
        """Return what this store knows besides the file, for a program that does its work.

        The program keeps nothing itself, so that it can end at any time and either side goes on.
        """
        return {
            "first": self._first,
            "unheard": self._unheard,
            "apart": self._apart,
            "lost": self._lost,
            "copied": self._copied,
            "left": [asdict(job) for job in self._left.values()],
            "unnoted": [asdict(job) for job in self._unnoted],
            "looked_at": [[asdict(job), steady] for job, steady in self._looked_at.items()],
        }

    def remember(self, memory: dict[str, Any]) -> None:
        """Take over what the program made of `memory`.

        What is not one raises `LookupError`, `TypeError` or `ValueError`, and nothing is changed.
        """
        apart, copied = memory["apart"], memory["copied"]
        left = {job.id: job for job in map(job_of, memory["left"])}
        unnoted = [job_of(job) for job in memory["unnoted"]]
        looked_at = {job_of(job): float(steady) for job, steady in memory["looked_at"]}
        self._apart = None if apart is None else float(apart)
        self._copied = None if copied is None else (int(copied[0]), int(copied[1]))
        self._first, self._unheard = bool(memory["first"]), bool(memory["unheard"])
        self._lost = bool(memory["lost"])
        self._left, self._unnoted, self._looked_at = left, unnoted, looked_at

    @contextlib.contextmanager
    def _locked(self, within: float | None = None) -> Generator[tuple[int, list[Job]]]:
        """Hold the file's lock, and give the next free id and the jobs.

        It is a `BusyError` when another program held it for `within` seconds, else `WAIT_S`.
        """
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = self._path.with_name(self._path.name + ".lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            _lock(fd, WAIT_S if within is None else within)
            free, jobs = self._read()
            if self._lost and self._hands_off is None:
                # A reminder that is due now, so it is said once, whichever process found it.
                words = _DUE["damaged"]
                jobs.append(Job(free, "remind", words, "none", "", (), 0, self._clock()))
                free += 1
                self._write(free, jobs)
                self._lost = False
            yield free, jobs
        finally:
            os.close(fd)

    def _read(self) -> tuple[int, list[Job]]:
        """Return the next free id and the jobs; a missing or damaged file holds none.

        A file of a newer version, or one that could not be read (not private, say), holds none
        either and is kept as it is, so it is never written over; a damaged one is set aside
        (`StateFile`).
        """
        self._hands_off = None
        self._results = []
        self._damaged = 0
        was_there = os.path.lexists(self._path)
        try:
            data = self._file.read_strict()
        except OSError as exc:
            log.warning("the jobs file could not be read: %s", exc)
            self._hands_off = f"{_UNREAD['unreadable']}."
            return 1, []
        except NewerStateError as exc:
            log.warning("the jobs file is from a newer Jarvis: %s", exc)
            self._hands_off = f"{_UNREAD['newer']}."
            return 1, []
        if data is not None and not isinstance(data.get("jobs"), list):
            log.warning("the jobs file holds no list of jobs")
            if self._file.set_aside() is None:
                self._hands_off = f"{_UNREAD['unreadable']}."
                return 1, []
            data = None
        if data is None:
            self._lost = self._lost or (was_there and not os.path.lexists(self._path))
            return 1, []
        jobs = self._entries(data.get("jobs"), job_of)
        self._results = self._entries(data.get("results", []), _ran)
        self._note_told()
        free = data.get("next_id")
        start = free if isinstance(free, int) else 1
        return max([start, *(job.id + 1 for job in jobs)]), jobs

    def _entries[T](self, value: object, read: Callable[[dict[str, Any]], T]) -> list[T]:
        """Return what `read` makes of each entry of a list in the file; count the damaged ones."""
        entries: list[T] = []
        for item in objs(value):
            with contextlib.suppress(KeyError, TypeError, ValueError):
                entries.append(read(item))
        # What is no list is one damaged entry.
        listed = cast("list[object]", value) if isinstance(value, list) else [value]
        self._damaged += len(listed) - len(entries)
        return entries

    def _note_told(self) -> None:
        """Note the jobs that were told of and not run, where the file still says otherwise."""
        latest = self._latest()
        told: list[Job] = []
        for job in self._unnoted:
            ran = latest.get(job.id)
            if ran is not None and ran.job == job and ran.outcome in {"due", "started"}:
                told.append(job)
        self._told(told, "stopped")

    @property
    def unread(self) -> str:
        """Why the last look could not tell which jobs there are, or ""."""
        return self._hands_off or ""

    def _write(self, free: int, jobs: list[Job]) -> None:
        """Save the jobs, unless that would lose the jobs of a file this store could not read.

        Raises:
            OperationError: the file was written by a newer (or unknown) version of Jarvis, or
                could not be read.
        """
        if self._hands_off is not None:
            raise OperationError(self._hands_off)
        file = (self._stamp() or ())[:2]
        if (
            self._damaged
            and file != self._copied  # else the write after it failed
            and (copy := self._file.keep_copy()) is not None
        ):
            self._copied = file
            log.warning(
                "%s of the saved reminders %s damaged and left out; the file was kept as %s",
                "1 entry" if self._damaged == 1 else f"{self._damaged} entries",
                "was" if self._damaged == 1 else "were",
                copy.name,
            )
        data: dict[str, Any] = {
            "next_id": free,
            "jobs": [asdict(job) for job in jobs],
            "results": [_ran_entry(ran) for ran in self._kept_results(jobs)],
        }
        self._file.write(data, ensure_ascii=False, indent=1)
        self._unnoted.clear()
        self._seen = None  # look again at once

    def _kept_results(self, jobs: list[Job]) -> list[Ran]:
        """Return each job's latest result still worth keeping, the newest first.

        That a job came due is always kept: only with it may the job be run (`begin`).
        """
        told = {ran.job.id for ran in self._told_results(jobs, but_due=True)}
        return [
            ran for ran in self._latest().values() if ran.outcome == "due" or ran.job.id in told
        ]

    def _told_results(self, jobs: list[Job], *, but_due: bool = False) -> list[Ran]:
        """Return each job's latest result still worth telling of, the newest first."""
        listed = {job.id for job in jobs}
        now = self._clock()
        told = [
            ran
            for ran in self._latest().values()
            if (ran.job.id in listed or now - ran.at < RESULT_KEEP_S)
            and not (but_due and ran.outcome == "due")
        ]
        return told[:MAX_RESULTS]

    def jobs(self) -> list[Job]:
        """Return every job, the soonest first."""
        with self._locked() as (_free, jobs):
            return sorted(jobs, key=lambda job: job.next)

    def listing(self) -> tuple[list[Job], list[Ran]]:
        """Return every job, the soonest first, and the latest result kept for each job run."""
        with self._locked() as (_free, jobs):
            return sorted(jobs, key=lambda job: job.next), self._told_results(jobs)

    def note(self, job: Job, outcome: Outcome) -> None:
        """Keep `outcome` as how `job`'s latest run went, as of now.

        Not when something is known of another job with its number, or of another time of it: that
        may still have to run. A file written by a newer version of Jarvis is left alone, as
        `_write` says.
        """
        with self._locked() as (free, jobs):
            latest = self._latest().get(job.id)
            if latest is not None and latest.job != job:
                return
            self._told([job], outcome)
            self._write(free, jobs)

    def _told(self, jobs: list[Job], outcome: Outcome) -> None:
        """Add `outcome` as each job's latest result, also when the clock was set back since."""
        now, latest = self._clock(), self._latest()
        new = [
            Ran(job, outcome, max(now, latest[job.id].at) if job.id in latest else now)
            for job in jobs
        ]
        self._results = [*new, *self._results]

    def add(
        self, args: dict[str, Any], *, foreign: bool = False, outside: Iterable[str] = ()
    ) -> Job:
        """Add the job `schedule_add`'s arguments describe and return it.

        `foreign` and `outside` are where the request that adds it came from (`Job`).
        `plan` raises `ArgumentError` when they do not describe a time to come.

        Raises:
            OperationError: there are `MAX_JOBS` already.
        """
        with self._locked() as (free, jobs):
            if len(jobs) >= MAX_JOBS:
                raise OperationError(_SAID["full"].format(count=MAX_JOBS))
            job = replace(
                plan(args, self._clock(), free),
                foreign=foreign,
                outside=_origins(list(outside)),
            )
            self._write(free + 1, [*jobs, job])
            return job

    def cancel(self, ident: int | None) -> list[Job]:
        """Remove the job with `ident`, or every job for None; return what was removed.

        A job taken but not yet run (its latest result `due`: the voice may hold it while the
        owner dictates) is cancelled too, and noted as such, so it is not run (`begin`).
        """
        with self._locked() as (free, jobs):
            gone = [job for job in jobs if ident is None or job.id == ident]
            held = [
                ran.job
                for ran in self._latest().values()
                if ran.outcome == "due" and (ident is None or ran.job.id == ident)
            ]
            cancelled = {job.id for job in gone}
            if gone or held:
                self._told(held, "cancelled")
                self._results = [
                    ran
                    for ran in self._results
                    if ran.outcome == "cancelled" or ran.job.id not in cancelled
                ]
                self._write(free, [job for job in jobs if job not in gone])
            return [*gone, *(job for job in held if job.id not in cancelled)]

    def begin(self, job: Job) -> bool | None:
        """Note a taken job as started and return True, or return False if it may not run.

        It may only while its latest result is `due`: it was not cancelled, and nobody began it,
        whoever else holds it. Nor did it come due again since: it is run at its latest time.
        None says that nobody knows whether it ran, so it is told of and never run: an earlier
        service began it and never ended it, or the file was damaged or removed meanwhile. That is
        noted here. Another job may have its number then, and what is known of that one stays.
        A file that cannot be read or written now raises. The job is told of then, too, and the
        next write notes it.
        All in one step under the lock, so a cancel lands either before (the job is not run) or
        after (it finds the job started and leaves it: there is nothing left to cancel).

        Raises:
            BusyError: another program holds the file. Nothing changed: the job is still to be done.
        """
        self._seen = None  # look again: another time of it may be due, or a note may not be kept
        try:
            begun = self._begin(job, left=self._left.get(job.id) == job)
        except BusyError:
            raise
        except Exception:
            self._left.pop(job.id, None)
            self._unnoted.append(job)
            raise
        self._left.pop(job.id, None)
        return begun

    def _begin(self, job: Job, *, left: bool) -> bool | None:
        with self._locked(WAIT_DUE_S) as (free, jobs):
            latest = self._latest().get(job.id)
            if latest is not None and latest.job != job:
                return False if same_job(latest.job, job) else None
            if latest is not None and latest.outcome == "due":
                self._told([job], "started")
            elif latest is None:
                self._told([job], "missed")
            elif left and latest.outcome == "started":
                latest = None
                self._told([job], "stopped")  # a time that was missed may come again
            else:
                return False
            self._write(free, jobs)
        return True if latest else None

    def _latest(self) -> dict[int, Ran]:
        """Return each job's latest result, as the file held them at the last read."""
        latest: dict[int, Ran] = {}
        for ran in sorted(self._results, key=lambda ran: ran.at, reverse=True):
            latest.setdefault(ran.job.id, ran)
        return latest

    def may_be_due(self) -> bool:
        """Check whether taking due jobs could find work, without taking any."""
        now = self._clock()
        if self._steady() < self._busy_until:
            return False
        if now < self._looked:  # the clock was set back, so times may be too far off
            return True
        if now - self._looked < POLL_S:
            return False
        if self._lost or self._changed() or (self._soonest is not None and now >= self._soonest):
            return True
        steady = self._steady()
        if self._was_set(now - steady):
            return True
        self._looked = now
        if self._hands_off is None:
            for job in self._looked_at:
                if job.id not in self._left:
                    self._looked_at[job] = steady
        return False

    def take_due(self) -> list[Due]:
        """Return the jobs whose time came, moving each on to its next time or removing it.

        The first look also gives what an earlier service took and did not end. What it held is
        still to be done. What it began is only to be told of, as `begin` says, and until then the
        job is not given again.
        A look at which somebody has just set the clock takes nothing: the clock may be wrong for
        that one look, and the time since the look before cannot be laid onto it. The next goes by
        it.
        It reads the file at most every `POLL_S` and only when it changed or the clock was set, so
        it is cheap to call between every two frames of sound.

        While another program holds the file nothing is taken, which is a `BusyError`, and for
        `PAUSE_DUE_S` nothing is due.

        Raises:
            BusyError: another program holds the file.
            UncertainOutcomeError: jobs may have been given out without a word of it. The next look
                gives them again.
        """
        if not self.may_be_due():
            return []
        now, steady = self._clock(), self._steady()
        self._looked = now
        self._seen = None  # until this look is done, so that one that fails is made again
        try:
            return self.look(now, steady)
        except (BusyError, UncertainOutcomeError) as exc:
            self._busy_until = steady + PAUSE_DUE_S
            self._unheard = self._unheard or isinstance(exc, UncertainOutcomeError)
            raise

    def look(self, now: float, steady: float) -> list[Due]:
        """Take the jobs whose time came, for `take_due`, by the two clocks."""
        was_set, self._apart = self._was_set(now - steady), now - steady
        if was_set:
            return []
        with self._locked(WAIT_DUE_S) as (free, jobs):
            latest = self._latest()
            unended: list[Job] = []
            if self._first:
                self._left = {i: ran.job for i, ran in latest.items() if ran.outcome == "started"}
                unended = [ran.job for ran in latest.values() if ran.outcome in {"due", "started"}]
            elif self._unheard:
                unended = [ran.job for ran in latest.values() if ran.outcome == "due"]
            comes = {job: self._comes_at(job, now, steady, latest.get(job.id)) for job in jobs}
            due: list[Job] = []
            kept: dict[Job, float] = {}  # and when each comes next
            for job, at in comes.items():
                if at > now or job.id in self._left:
                    kept[job] = at
                    continue
                due.append(replace(job, next=_latest_of(job, at, now)))
                if (later := following(due[-1], now)) is not None:
                    kept[replace(job, next=later)] = later
            if due:
                # Each is noted as due in the write that takes it, so the next service still gives
                # one that this one did not run, and one held back until the owner stops
                # dictating can still be cancelled.
                self._told(due, "due")
            self._keep(free, jobs, list(kept), taken=bool(due))
            if self._hands_off is None:
                self._first = self._unheard = False
                since = self._looked_at
                self._looked_at = {
                    job: since.get(job, steady) if job.id in self._left else steady for job in kept
                }
            self._soonest = min(
                (at for job, at in kept.items() if job.id not in self._left), default=None
            )
            self._seen = self._stamp()
        again = {job.id for job in due}
        due += [job for job in unended if job.id not in again]
        return [Due(job, now - job.next) for job in sorted(due, key=lambda job: job.next)]

    def _keep(self, free: int, jobs: list[Job], kept: list[Job], *, taken: bool) -> None:
        """Write what a look leaves of `jobs`, if it changed anything or there is more to note.

        A job can be taken and its next time stay the same, after a clock that was ahead.
        """
        to_note = self._hands_off is None and (self._unnoted or self._damaged)
        if taken or kept != jobs or to_note:
            self._write(free, kept)

    def _comes_at(self, job: Job, now: float, steady: float, last: Ran | None) -> float:
        """Return when a listed job is due: a time up to `now` that nobody dealt with, or the next.

        A clock that was ahead may have set its next time too far off. So a time that came since the
        last look that knew the job counts, too. How long ago that was, the PC's steady clock says,
        whatever the other one said then. The file is not changed for it, as the clock of the
        moment may be the wrong one.
        """
        return _next_of(job, now - (steady - self._looked_at.get(job, steady)), last)

    def _was_set(self, apart: float) -> bool:
        """Whether somebody set the wall clock since the last look."""
        return self._apart is not None and abs(apart - self._apart) >= POLL_S

    def _stamp(self) -> tuple[int, ...] | None:
        try:
            info = self._path.stat()
        except OSError:
            return None
        # The last changes with who may read the file, too.
        return info.st_ino, info.st_mtime_ns, info.st_size, info.st_ctime_ns

    def _changed(self) -> bool:
        stamp = self._stamp()
        if stamp == self._seen:
            return False
        self._seen = None
        return True


def _latest_of(job: Job, at: float, now: float) -> float:
    """Return the last time of a job up to `now`, of those from `at` on: it stands for them all."""
    if job.repeat == "every":
        step = job.every * 60.0
        return at + (now - at) // step * step
    while job.repeat != "none" and (later := earliest(job, at)) <= now:
        at = later
    return at


def _next_of(job: Job, after: float, last: Ran | None) -> float:
    """Return a job's first time after `after`: sooner than it says when a clock was ahead.

    `last` is what is known of its number. A time that is done does not come again, but one that was
    missed does, as it may have been missed by that clock. The first time of an `every` job may
    rightly be far off, so its time changes only once it came.
    """
    ran = last if last is not None and same_job(last.job, job) else None
    if job.repeat == "none" or (job.repeat == "every" and ran is None):
        return job.next
    first = earliest(job, after)
    if ran is not None and ran.job.next == first and ran.outcome != "missed":
        first = earliest(job, first)
    return min(first, job.next)


def _lock(fd: int, within: float) -> None:
    """Take the lock on `fd`.

    Raises:
        BusyError: another program held it for `within` seconds.
    """
    until = time.monotonic() + within
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            if time.monotonic() >= until:
                raise BusyError(f"{_UNREAD['busy']}.") from exc
            time.sleep(_LOOK_S)
        else:
            return


def job_of(item: dict[str, Any]) -> Job:
    """Return a job read back from the file. The program reads one in the same way (`job.rs`).

    An entry that is not one raises `KeyError`, `TypeError` or, as here, `ValueError`.

    Raises:
        TypeError: its number is none.
        ValueError: an unknown action or repeat, or a repeat without its days or minutes.
    """
    action, repeat = _text(item["action"]), _text(item["repeat"])
    if action not in ACTIONS or repeat not in REPEATS:
        raise ValueError(action)
    listed = item.get("days")
    days = tuple(
        day
        for day in (cast("list[object]", listed) if isinstance(listed, list) else ())
        if _is_whole(day) and day in range(_WEEK)
    )
    minutes = item.get("every")
    every = minutes if _is_whole(minutes) else 0
    if (repeat == "every" and every < MIN_EVERY_MINUTES) or (
        repeat not in {"none", "every"} and not days
    ):
        raise ValueError(repeat)
    at = _clock_of(_text(item["at"])) if repeat not in {"none", "every"} else ""
    ident = item["id"]
    if not _is_whole(ident):
        raise TypeError(ident)
    return Job(
        ident,
        action,
        _text(item["text"])[:MAX_TEXT],
        repeat,
        at,
        days,
        every,
        _time_of(item["next"]),
        # A file from before jobs kept these reads as the owner's own request, as it ran then.
        foreign=item.get("foreign") is True,
        outside=_origins(item.get("outside")),
    )


def _is_whole(value: object) -> TypeIs[int]:
    """Whether a number of the file is a whole one, of those that the program can hold too."""
    return isinstance(value, int) and not isinstance(value, bool) and -(2**63) <= value < 2**63


def _text(value: object) -> str:
    """Return words read back from the file.

    Raises:
        TypeError: it is something else.
    """
    if not isinstance(value, str):
        raise TypeError(value)
    return value


def _ran(item: dict[str, Any]) -> Ran:
    """Return a run's result read back from the file; one that is not raises as `job_of` does.

    Raises:
        ValueError: an unknown outcome.
    """
    outcome = _text(item["outcome"])
    if outcome not in OUTCOMES:
        raise ValueError(outcome)
    return Ran(job_of(obj(item["job"])), outcome, _time_of(item["at"]))


def _time_of(value: object) -> float:
    """Return a time read back from the file.

    Raises:
        TypeError: it is no number.
        ValueError: it is none that a clock can show.
    """
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise TypeError(value)
    if not abs(value) <= sys.float_info.max:  # nor is it for no number at all
        raise ValueError(value)
    return float(value)


def _ran_entry(ran: Ran) -> dict[str, object]:
    return {"job": asdict(ran.job), "outcome": ran.outcome, "at": ran.at}


def _origins(value: object) -> tuple[str, ...]:
    """Return the outside origins a job's entry holds: short texts, each once, sorted."""
    if not isinstance(value, list):
        return ()
    texts = cast("list[object]", value)
    return tuple(sorted({o for o in texts if isinstance(o, str) and 0 < len(o) <= MAX_ORIGIN}))


def _kind(job: Job) -> str:
    return _SAID["reminder" if job.action == "remind" else "request"]


def _words_of(jobs: Iterable[Job]) -> Origin:
    """Return the origin of the jobs' words, untrusted when outside text could have steered them.

    A job written beside outside text or for PC audio has the model's words, so they reach a later
    request as data, not instructions.
    """
    return Origin.MODEL if any(job.foreign or job.outside for job in jobs) else Origin.TOOL_STATUS


_TEXT = {
    "type": "string",
    "minLength": 1,
    "maxLength": MAX_TEXT,
    "description": "remind: the words to say to the owner then; do: the owner's request, in "
    "their own words",
}


def _serious_add(args: dict[str, Any]) -> str:
    """Say why adding this job is serious: a request to run later, asked for beside outside text.

    Words from a page, a file or PC audio could set a request that acts again and again on its
    own (ADR 0033); a reminder only says words. Outside a request nothing says whose words they
    are, so it is serious too.
    """
    if args.get("action") != "do":
        return ""
    request = current_request()
    if request is None or request.foreign or request.outside:
        return "it sets a request to act later on its own, beside words not the owner's"
    return ""


class ScheduleOps:
    """`schedule_add`, `schedule_list` and `schedule_cancel` over one jobs file."""

    def __init__(
        self,
        store: JobStore,
        *,
        twelve_hour: bool = True,
        clock: Callable[[], float] = time.time,
        voice_running: Callable[[], bool] = lambda: True,
    ) -> None:
        """Keep jobs in `store`; `voice_running` says whether a voice service will say them."""
        super().__init__()
        self._store = store
        self._twelve_hour = twelve_hour
        self._clock = clock
        self._voice_running = voice_running

    def _when(self, job: Job) -> str:
        return spoken_when(job, self._clock(), twelve_hour=self._twelve_hour)

    def add(self, args: dict[str, Any]) -> Result:
        """Add a reminder or a scheduled request and say when it is due.

        Raises:
            OperationError: the arguments describe no time to come (the model is told why, to
                fix them), or there are `MAX_JOBS` already.
        """
        request = current_request()
        try:
            job = (
                self._store.add(args)
                if request is None
                else self._store.add(args, foreign=request.foreign, outside=request.outside)
            )
        except ArgumentError as exc:
            raise OperationError(_SAID["again"].format(why=exc)) from exc
        when = self._when(job)
        spoken = "remind_spoken" if job.action == "remind" else "request_spoken"
        sentence = _SAID[spoken].format(when=when)
        if not self._voice_running():
            sentence += _SAID["no_voice"]
        text = _SAID["added"].format(kind=_kind(job), id=job.id, text=job.text, when=when)
        if job.action != "remind":
            text += _SAID["added_request"]
        return Result(text, Origin.TOOL_STATUS, spoken=sentence)

    def _last_run(self, ran: Ran) -> str:
        words = _OUTCOME_WORDS[ran.outcome]
        if ran.job.action == "remind" and ran.outcome == "completed":
            words = _SAID["was_said"]
        moment = _local(ran.at)
        clock = spoken_time(moment, twelve_hour=self._twelve_hour)
        return _SAID["last_run"].format(when=_on_day(moment, self._clock(), clock), outcome=words)

    def list_jobs(self, _args: dict[str, Any]) -> Result:
        """List the reminders and scheduled requests, the soonest first, with how each last ran.

        A job that is no longer listed (a one-off that ran) is still told for a while after it ran.

        Raises:
            OperationError: the saved jobs could not be read, so nobody knows which there are.
        """
        jobs, results = self._store.listing()
        if why := self._store.unread:
            raise OperationError(why)
        if not jobs and not results:
            return Result(_SAID["none"], Origin.TOOL_STATUS, spoken=_SAID["none_spoken"])
        last = {ran.job.id: ran for ran in results}
        lines = [
            _SAID["job"].format(id=job.id, kind=_kind(job), text=job.text, when=self._when(job))
            + (self._last_run(last[job.id]) if job.id in last else "")
            for job in jobs
        ]
        listed = {job.id for job in jobs}
        gone = [ran for ran in results if ran.job.id not in listed]
        if gone:
            lines.append(_SAID["gone" if jobs else "all_gone"])
            lines.extend(
                _SAID["job_ran"].format(id=ran.job.id, kind=_kind(ran.job), text=ran.job.text)
                + self._last_run(ran)
                for ran in gone
            )
        return Result("\n".join(lines), _words_of([*jobs, *(ran.job for ran in gone)]))

    def cancel(self, args: dict[str, Any]) -> Result:
        """Cancel one job by its number, or every job.

        Raises:
            OperationError: `id` is neither a number nor `all` (the model is told so), or the saved
                jobs could not be read.
        """
        which = str(args["id"]).strip().lower()
        if which != "all" and not (which.isascii() and which.isdigit()):
            raise OperationError(_SAID["id"])
        gone = self._store.cancel(None if which == "all" else int(which))
        if not gone:
            if why := self._store.unread:
                raise OperationError(why)
            what = "nothing" if which == "all" else "unknown"
            text, spoken = _SAID[what], _SAID[f"{what}_spoken"]
            return Result(text.format(id=which), ok=False, spoken=spoken.format(id=which))
        if len(gone) == 1:
            sentence = _SAID["cancelled"].format(kind=_kind(gone[0]), text=gone[0].text)
            origin = _words_of(gone)
        else:
            sentence = _SAID["cancelled_all"].format(count=len(gone))
            origin = Origin.TOOL_STATUS
        return Result(sentence, origin, spoken=sentence)

    def add_summary(self, args: dict[str, Any]) -> str:
        """What adding a job does, in words: what is set, and when."""
        try:
            when = f" {self._when(plan(args, self._clock(), 0))}"
        except ArgumentError, KeyError:
            when = ""
        text = " ".join(str(args.get("text", "")).split())
        if args.get("action", "remind") == "remind":
            return _SAID["will_remind"].format(when=when, text=text)
        whose = "the" if _serious_add(args) else "your"  # words from outside are not the owner's
        return _SAID["will_do"].format(whose=whose, text=text, when=when)

    def cancel_summary(self, args: dict[str, Any]) -> str:
        """What cancelling does, in words: which job, by what it says."""
        which = str(args.get("id", "")).strip().lower()
        if which == "all":
            return _SAID["will_cancel_all"]
        try:
            jobs, results = self._store.listing()
        except OperationError:
            jobs, results = [], []
        held = [ran.job for ran in results if ran.outcome == "due"]  # taken, not yet run
        found = next((job for job in [*jobs, *held] if str(job.id) == which), None)
        if found is None:
            return _SAID["will_cancel_unknown"].format(id=which)
        return _SAID["will_cancel"].format(kind=_kind(found), text=found.text)

    def operations(self) -> list[Operation]:
        """Return the schedule operations."""
        return [
            Operation(
                "schedule_add",
                "Set a reminder (remind: said then) or a request (do: done then). When:"
                " in_seconds or in_minutes, or at HH:MM with day; repeat, every_minutes for every.",
                {
                    "type": "object",
                    "properties": {
                        "text": _TEXT,
                        "action": {"type": "string", "enum": list(ACTIONS)},
                        "in_seconds": {"type": "integer", "minimum": 1, "maximum": MAX_IN_SECONDS},
                        "in_minutes": {"type": "integer", "minimum": 1, "maximum": MAX_IN_MINUTES},
                        "at": {
                            "type": "string",
                            "maxLength": 5,
                            "description": "The time of day on a 24-hour clock as HH:MM, like "
                            "07:30 or 18:05; no 12-hour times and no dates",
                        },
                        "day": {
                            "type": "string",
                            "maxLength": 9,
                            "description": "today, tomorrow or a weekday name like friday; for a "
                            "one-off job or a weekly repeat",
                        },
                        "repeat": {"type": "string", "enum": list(REPEATS)},
                        "every_minutes": {
                            "type": "integer",
                            "minimum": MIN_EVERY_MINUTES,
                            "maximum": MAX_EVERY_MINUTES,
                        },
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
                self.add,
                targets=("text",),  # the time is the owner's words put on a clock
                clamped=frozenset({"every_minutes", "in_minutes", "in_seconds"}),
                spoken_summary=self.add_summary,
                serious=_serious_add,
                contained=True,
            ),
            Operation(
                "schedule_list",
                "List reminders and scheduled requests by number, and how each last ran.",
                {"type": "object", "properties": {}, "additionalProperties": False},
                self.list_jobs,
                side_effect=False,
                contained=True,
            ),
            Operation(
                "schedule_cancel",
                "Cancel a reminder or request: its number, or all.",
                {
                    "type": "object",
                    "properties": {"id": {"type": "string", "minLength": 1, "maxLength": 6}},
                    "required": ["id"],
                    "additionalProperties": False,
                },
                self.cancel,
                targets=(),  # a number the listing gave
                spoken_summary=self.cancel_summary,
                contained=True,
            ),
        ]
