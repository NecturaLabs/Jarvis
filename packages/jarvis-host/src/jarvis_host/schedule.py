"""Reminders and scheduled requests: set, listed and cancelled by the owner, said when due.

A job is a reminder (words Jarvis says) or a request (words Jarvis acts on, as if the owner had
said them then), once or again and again: every day, on weekdays, at weekends, every week, or
every so many minutes. The jobs live in one private file in the state folder (mode 0600), so the
chat window and `jarvisctl -p` can set them; only the voice service (`jarvisctl run`) says them,
between requests, since Jarvis replies by voice only. A scheduled request goes through the agent
like any other: policy, the refusal of a serious call (ADR 0033), the cap on actions and the audit.

The Rust program `jarvis-tools` does all of it (ADR 0072): it plans a job, reads and changes the
file under its lock, and gives out what is due (`host-rs/schedule`, which also says what the file
keeps of a run). This module keeps what each operation is, when the voice service looks for due
jobs, and what Jarvis says of one. It also keeps what a store knows besides the file
(`JobStore.memory`) and sends it with each call: the program keeps nothing, so it can end at any
time. Without an answer of the program a tool fails, and what is due waits until it answers.
"""

import os
import time
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from jarvis import contract
from jarvis.clock import boot_clock
from jarvis.operations import (
    Operation,
    OperationError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host import announce

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

_LIMITS: Final[dict[str, Any]] = contract.SCHEDULE["limits"]
_SAID: Final[dict[str, str]] = contract.SCHEDULE["said"]
_UNREAD: Final[dict[str, str]] = contract.SCHEDULE["unread"]
_DUE: Final[dict[str, str]] = contract.SCHEDULE["due"]
LATE_S: Final = float(
    _LIMITS["late_s"]
)  # later than this, a request or a repeating one is not done
# A one-off reminder is still said this late.
LATE_REMINDER_S: Final = float(_LIMITS["late_reminder_s"])
# How long the file's lock is waited for: another program may have stopped while it holds it.
WAIT_S: Final[float] = _LIMITS["wait_s"]
WAIT_DUE_S: Final[float] = _LIMITS["wait_due_s"]  # by the voice, which hears nothing meanwhile
PAUSE_DUE_S: Final[float] = _LIMITS["pause_due_s"]  # before the voice tries again after that
POLL_S: Final = float(_LIMITS["poll_s"])  # how often the voice service looks at the jobs file
SESSION: Final = "schedule"  # the program keeps nothing between two calls
ANSWER_S: Final = 1.0  # for the program to write the file and answer
WITHIN_S: Final = 2 * WAIT_S  # how long a program that hangs is waited for
WITHIN_DUE_S: Final = 3.0  # and by the voice, which hears nothing meanwhile
LOST: Final = _UNREAD["lost"]

type Action = Literal["remind", "do"]
type Repeat = Literal["none", "daily", "weekdays", "weekends", "weekly", "every"]
type Outcome = Literal[
    "due", "missed", "started", "completed", "stopped", "declined", "failed", "cancelled"
]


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


def same_job(one: Job, other: Job) -> bool:
    """Whether both are one job, of which each may be another time.

    Their number alone does not say so: a jobs file that was damaged or removed counts from 1 again.
    """
    return one == other or (one.repeat != "none" and replace(one, next=other.next) == other)


def job_of(item: dict[str, Any]) -> Job:
    """Return a job as the program tells of one.

    What is not one raises `LookupError` or `TypeError`.
    """
    return Job(
        id=item["id"],
        action=item["action"],
        text=item["text"],
        repeat=item["repeat"],
        at=item["at"],
        days=tuple(item["days"]),
        every=item["every"],
        next=float(item["next"]),
        foreign=item["foreign"],
        outside=tuple(item["outside"]),
    )


class BusyError(OperationError):
    """Another program holds the jobs file and does not let go of it, or no program answers."""


def _until(seconds: float) -> float:
    """Return when that is, by the clock that also runs while the PC sleeps."""
    return boot_clock() + seconds


class _Jobs:
    """The calls of one jobs file, each with what its store knows."""

    def __init__(
        self,
        program: ToolProgram,
        path: Path,
        store: JobStore,
        clock: Callable[[], float] | None,
        steady: Callable[[], float] | None,
    ) -> None:
        super().__init__()
        self._program, self._path, self._store = program, path, store
        self._clock, self._steady = clock, steady

    def ask(
        self,
        name: str,
        args: dict[str, Any],
        *,
        wait: float = WAIT_S,
        within: float = WITHIN_S,
        **setting: object,
    ) -> dict[str, Any] | None:
        """Return what the program did, or None when it did not take the call.

        It waits for the file's lock for `wait` seconds from when it reads the call, as it may
        have to start first. When it did nothing and says why, that is an `OperationError`, and a
        `BusyError` when another program holds the file.

        Raises:
            UncertainOutcomeError: it had the call and gave no answer that can be read.
        """
        where = {
            "file": str(self._path),
            "wait": wait,
            "until": _until(within - ANSWER_S),
            "now": None if self._clock is None else self._clock(),
            "steady": None if self._steady is None else self._steady(),
            "memory": self._store.memory(),
            **setting,
        }
        was_there = os.path.lexists(self._path)
        try:
            return self._answer(name, args, within, where)
        except UncertainOutcomeError:
            if was_there and not os.path.lexists(self._path):
                # It set a damaged file aside, and nobody else knows that yet.
                self._store.remember({**self._store.memory(), "lost": True})
            raise

    def _answer(
        self, name: str, args: dict[str, Any], within: float, where: dict[str, Any]
    ) -> dict[str, Any] | None:
        try:
            said = self._program.call(name, args, session=SESSION, within=within, setting=where)
        except TimeoutError as exc:
            raise UncertainOutcomeError(LOST) from exc
        if said is None:
            return None
        try:
            self._store.remember(said["memory"])
        except (LookupError, TypeError, ValueError) as exc:
            raise UncertainOutcomeError(LOST) from exc
        if isinstance(why := said.get("failed"), str):
            raise BusyError(why) if said.get("is_busy") else OperationError(why)
        if not isinstance(done := said.get("done"), dict):
            raise UncertainOutcomeError(LOST)
        return cast("dict[str, Any]", done)


def _caller() -> dict[str, Any] | None:
    """Return whose request this is. The program refuses by itself what is not the owner's."""
    request = current_request()
    if request is None:
        return None
    return {
        "foreign": request.foreign,
        "scheduled": request.scheduled,
        "overlap": request.pc_overlap,
        "outside": sorted(request.outside),
    }


class JobStore:
    """The jobs as the voice service asks for them. The program gives them out."""

    def __init__(
        self,
        program: ToolProgram,
        path: Path,
        clock: Callable[[], float] | None = None,
        steady: Callable[[], float] | None = None,
    ) -> None:
        """Use `program`; the jobs are in `path` (with a lock file beside it).

        `clock` is wall time, and `steady` a clock that nobody sets and that goes on while the PC
        sleeps. Without them (they are for tests) the program reads its own.
        """
        super().__init__()
        self._path = path
        self._clock = clock or time.time
        self._steady = steady or boot_clock
        self._jobs = _Jobs(program, path, self, clock, steady)
        self._seen: tuple[int, ...] | None = None
        self._soonest: float | None = None
        self._looked = float("-inf")
        self._busy_until = float("-inf")
        self._unheard = False  # whether an answer that may have had due jobs is missing
        self._hands_off: str | None = None  # why the file as read must never be written over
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
        """Return what this store knows besides the file, for a call of the program."""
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

    @property
    def unread(self) -> str:
        """Why the last look could not tell which jobs there are, or ""."""
        return self._hands_off or ""

    def note(self, job: Job, outcome: Outcome) -> None:
        """Keep `outcome` as how `job`'s latest run went, as of now.

        Not when something is known of another job with its number, or of another time of it: that
        may still have to run.

        Raises:
            OperationError: the program did not take the call.
        """
        if self._jobs.ask("schedule_note", {"job": asdict(job), "outcome": outcome}) is None:
            raise OperationError(LOST)

    def begin(self, job: Job) -> bool | None:
        """Note a taken job as started and return True, or return False if it may not run.

        It may only while its latest result is `due`: it was not cancelled, and nobody began it,
        whoever else holds it. Nor did it come due again since: it is run at its latest time.
        None says that nobody knows whether it ran, so it is told of and never run: an earlier
        service began it and never ended it, or the file was damaged or removed meanwhile. That is
        noted. Another job may have its number then, and what is known of that one stays.
        A file that cannot be read or written now raises. The job is told of then, too, and the
        next write notes it.
        All in one step under the lock, so a cancel lands either before (the job is not run) or
        after (it finds the job started and leaves it: there is nothing left to cancel).

        Raises:
            BusyError: another program holds the file, or the program did not take the call.
                Nothing changed: the job is still to be done.
            UncertainOutcomeError: it may have begun, and is told of all the same.
        """
        self._seen = None  # look again: another time of it may be due, or a note may not be kept
        try:
            done = self._jobs.ask("schedule_begin", {"job": asdict(job)}, wait=WAIT_DUE_S)
        except UncertainOutcomeError:
            self._left.pop(job.id, None)
            self._unnoted.append(job)
            raise
        if done is None:
            raise BusyError(LOST)
        return cast("bool | None", done.get("begun"))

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
            return self.look()
        except (BusyError, UncertainOutcomeError) as exc:
            self._busy_until = steady + PAUSE_DUE_S
            self._unheard = self._unheard or isinstance(exc, UncertainOutcomeError)
            raise

    def look(self) -> list[Due]:
        """Have the program take the jobs whose time came, for `take_due`.

        Raises:
            BusyError: it did not take the call, so nothing was given out.
            UncertainOutcomeError: its answer cannot be read.
        """
        done = self._jobs.ask("schedule_take", {}, wait=WAIT_DUE_S, within=WITHIN_DUE_S)
        if done is None:
            raise BusyError(LOST)
        try:
            due = [Due(job_of(item["job"]), float(item["late_s"])) for item in done["due"]]
            soonest, stamp, looked = done["soonest"], done["stamp"], done["looked"]
            unread = done["unread"]
            seen = None if stamp is None else tuple(int(part) for part in stamp)
            comes = None if soonest is None else float(soonest)
        except (LookupError, TypeError, ValueError) as exc:
            raise UncertainOutcomeError(LOST) from exc
        if looked:
            self._soonest, self._seen = comes, seen
            self._hands_off = None if unread is None else str(unread)
        return due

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
        return _SAID["serious"]
    return ""


class ScheduleOps:
    """`schedule_add`, `schedule_list` and `schedule_cancel` over one jobs file."""

    def __init__(  # ruff: ignore[too-many-parameters] - the program, its file and what tests set
        self,
        program: ToolProgram,
        path: Path,
        *,
        twelve_hour: bool = True,
        clock: Callable[[], float] | None = None,
        steady: Callable[[], float] | None = None,
        voice_running: Callable[[], bool] = lambda: True,
    ) -> None:
        """Keep jobs in `path`; `voice_running` says whether a voice service will say them."""
        super().__init__()
        self._jobs = _Jobs(program, path, JobStore(program, path, clock, steady), clock, steady)
        self._voice_running = voice_running
        self._says: dict[str, Any] = {"twelve_hour": twelve_hour}

    def _done(self, name: str, args: dict[str, Any], **setting: object) -> Result:
        """Return what a tool did.

        Raises:
            OperationError: the program did not take the call.
            UncertainOutcomeError: it may have done it.
        """
        done = self._jobs.ask(name, args, caller=_caller(), **self._says, **setting)
        if done is None:
            raise OperationError(LOST)
        try:
            origin = Origin.MODEL if done["is_models"] else Origin.TOOL_STATUS
            return Result(
                str(done["text"]), origin, ok=not done["is_failed"], spoken=str(done["spoken"])
            )
        except LookupError as exc:
            raise UncertainOutcomeError(LOST) from exc

    def _summary(self, name: str, args: dict[str, Any]) -> str:
        """Return what a call is about in words, or "" when the program does not say."""
        try:
            done = self._jobs.ask(name, args, caller=_caller(), **self._says)
        except OperationError, UncertainOutcomeError:
            return ""
        return "" if done is None else str(done.get("text", ""))

    def add(self, args: dict[str, Any]) -> Result:
        """Add a reminder or a scheduled request and say when it is due."""
        return self._done("schedule_add", args, voice=self._voice_running())

    def list_jobs(self, _args: dict[str, Any]) -> Result:
        """List the reminders and scheduled requests, the soonest first, with how each last ran.

        Raises:
            OperationError: the jobs could not be read, so nobody knows which there are.
        """
        try:
            return self._done("schedule_list", {})
        except UncertainOutcomeError as exc:  # it only reads
            raise OperationError(str(exc)) from exc

    def cancel(self, args: dict[str, Any]) -> Result:
        """Cancel one job by its number, or every job.

        Raises:
            UncertainOutcomeError: it may have been cancelled.
        """
        try:
            return self._done("schedule_cancel", args)
        except UncertainOutcomeError as exc:
            # The summary of the call holds the job's own words.
            raise UncertainOutcomeError(str(exc), origin=Origin.MODEL) from exc

    def add_summary(self, args: dict[str, Any]) -> str:
        """What adding a job does, in words: what is set, and when."""
        if said := self._summary("schedule_add_summary", args):
            return said
        text = " ".join(str(args.get("text", "")).split())
        if args.get("action", "remind") == "remind":
            return _SAID["will_remind"].format(when="", text=text)
        whose = "the" if _serious_add(args) else "your"  # words from outside are not the owner's
        return _SAID["will_do"].format(whose=whose, text=text, when="")

    def cancel_summary(self, args: dict[str, Any]) -> str:
        """What cancelling does, in words: which job, by what it says."""
        which = str(args.get("id", "")).strip().lower()
        return self._summary("schedule_cancel_summary", args) or (
            _SAID["will_cancel_all"]
            if which == "all"
            else _SAID["will_cancel_unknown"].format(id=which)
        )

    def operations(self) -> list[Operation]:
        """Return the schedule operations."""
        return [
            Operation.of(
                "schedule_add",
                self.add,
                spoken_summary=self.add_summary,
                serious=_serious_add,
            ),
            Operation.of(
                "schedule_list",
                self.list_jobs,
            ),
            Operation.of(
                "schedule_cancel",
                self.cancel,
                spoken_summary=self.cancel_summary,
            ),
        ]


def _program(tools: ToolsConfig) -> ToolProgram:
    """Return a program of the reminders' own.

    When a slow disk keeps it from answering in time, it is ended with all that it runs.
    """
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools), SESSION)


def job_store(tools: ToolsConfig, path: Path) -> JobStore:
    """Return the jobs in `path` for the voice service."""
    return JobStore(_program(tools), path)


def schedule_ops(
    tools: ToolsConfig, path: Path, *, twelve_hour: bool, voice_running: Callable[[], bool]
) -> ScheduleOps:
    """Return the three tools over the jobs in `path`."""
    program = _program(tools)
    return ScheduleOps(program, path, twelve_hour=twelve_hour, voice_running=voice_running)
