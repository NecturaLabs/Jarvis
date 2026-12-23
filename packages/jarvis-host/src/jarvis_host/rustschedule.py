"""Reminders and scheduled requests through the Rust program `jarvis-tools` (ADR 0072).

The program reads and changes the same jobs file under the same lock as `schedule.py`, so a job that
came due is given out once, whichever side asks. Python keeps what each operation is, when the voice
service looks for due jobs, and all of it for when there is no program. It also keeps what a store
knows besides the file (`JobStore.memory`) and sends it with each call: the program keeps nothing,
so it can end at any time, and what one side decided the other never decides again.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, Final, cast, override

from jarvis import contract
from jarvis.clock import boot_clock
from jarvis.operations import OperationError, Result, UncertainOutcomeError, current_request
from jarvis.policy import Origin
from jarvis_host.schedule import (
    WAIT_DUE_S,
    WAIT_S,
    BusyError,
    Due,
    JobStore,
    ScheduleOps,
    job_of,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.schedule import Job, Outcome
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "schedule"  # the program keeps nothing between two calls
ANSWER_S: Final = 1.0  # for the program to write the file and answer
WITHIN_S: Final = 2 * WAIT_S  # how long a program that hangs is waited for
WITHIN_DUE_S: Final = 3.0  # and by the voice, which hears nothing meanwhile
LOST: Final[str] = contract.SCHEDULE["unread"]["lost"]


def _until(seconds: float) -> float:
    """Return when that is, by the clock that also runs while the PC sleeps."""
    return boot_clock() + seconds


class _Jobs:
    """The program's side of one jobs file, for the store that goes on without it."""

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


class RustJobStore(JobStore):
    """The jobs as the voice service asks for them. The program gives them out."""

    def __init__(
        self,
        program: ToolProgram,
        path: Path,
        clock: Callable[[], float] | None = None,
        steady: Callable[[], float] | None = None,
    ) -> None:
        """Use `program`; the jobs are in `path`. Without clocks (tests) it reads its own."""
        super().__init__(path, clock or time.time, steady or boot_clock)
        self._jobs = _Jobs(program, path, self, clock, steady)

    @override
    def look(self, now: float, steady: float) -> list[Due]:
        if self._unheard:  # the last answer was lost, and the program may fail each time
            return super().look(now, steady)
        done = self._jobs.ask("schedule_take", {}, wait=WAIT_DUE_S, within=WITHIN_DUE_S)
        if done is None:
            return super().look(now, steady)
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

    @override
    def begin(self, job: Job) -> bool | None:
        self._seen = None  # look again, as `JobStore.begin` says
        try:
            done = self._jobs.ask("schedule_begin", {"job": asdict(job)}, wait=WAIT_DUE_S)
        except UncertainOutcomeError:
            # It may have begun, and is told of all the same. The next write notes that.
            self._left.pop(job.id, None)
            self._unnoted.append(job)
            raise
        return super().begin(job) if done is None else cast("bool | None", done.get("begun"))

    @override
    def note(self, job: Job, outcome: Outcome) -> None:
        if self._jobs.ask("schedule_note", {"job": asdict(job), "outcome": outcome}) is None:
            super().note(job, outcome)


class RustScheduleOps(ScheduleOps):
    """The three tools, which the program does."""

    def __init__(  # ruff: ignore[too-many-parameters] - as `ScheduleOps`, and the program
        self,
        program: ToolProgram,
        path: Path,
        *,
        twelve_hour: bool = True,
        clock: Callable[[], float] | None = None,
        steady: Callable[[], float] | None = None,
        voice_running: Callable[[], bool] = lambda: True,
    ) -> None:
        """Use `program`; the rest is as for `ScheduleOps`."""
        wall = clock or time.time
        store = JobStore(path, wall, steady or boot_clock)
        super().__init__(store, twelve_hour=twelve_hour, clock=wall, voice_running=voice_running)
        self._jobs = _Jobs(program, path, store, clock, steady)
        self._says: dict[str, Any] = {"twelve_hour": twelve_hour}

    def _done(self, name: str, args: dict[str, Any], **setting: object) -> Result | None:
        """Return what a tool did, or None when Python must do it.

        Raises:
            UncertainOutcomeError: it may have done it.
        """
        done = self._jobs.ask(name, args, caller=_caller(), **self._says, **setting)
        if done is None:
            return None
        try:
            origin = Origin.MODEL if done["is_models"] else Origin.TOOL_STATUS
            return Result(
                str(done["text"]), origin, ok=not done["is_failed"], spoken=str(done["spoken"])
            )
        except LookupError as exc:
            raise UncertainOutcomeError(LOST) from exc

    def _summary(self, name: str, args: dict[str, Any]) -> str | None:
        """Return what a call is about in words, or None when Python must find them."""
        try:
            done = self._jobs.ask(name, args, caller=_caller(), **self._says)
        except OperationError, UncertainOutcomeError:
            return None
        return None if done is None else str(done.get("text", "")) or None

    @override
    def add(self, args: dict[str, Any]) -> Result:
        done = self._done("schedule_add", args, voice=self._voice_running())
        return super().add(args) if done is None else done

    @override
    def list_jobs(self, _args: dict[str, Any]) -> Result:
        try:
            done = self._done("schedule_list", {})
        except UncertainOutcomeError:
            done = None  # it only reads, so it is read again
        return super().list_jobs(_args) if done is None else done

    @override
    def cancel(self, args: dict[str, Any]) -> Result:
        try:
            done = self._done("schedule_cancel", args)
        except UncertainOutcomeError as exc:
            # The summary of the call holds the job's own words.
            raise UncertainOutcomeError(str(exc), origin=Origin.MODEL) from exc
        return super().cancel(args) if done is None else done

    @override
    def add_summary(self, args: dict[str, Any]) -> str:
        return self._summary("schedule_add_summary", args) or super().add_summary(args)

    @override
    def cancel_summary(self, args: dict[str, Any]) -> str:
        return self._summary("schedule_cancel_summary", args) or super().cancel_summary(args)


def _program(tools: ToolsConfig) -> ToolProgram | None:
    """Return the program when `[tools] schedule` chooses it: one of its own.

    When a slow disk keeps it from answering in time, it is ended with all that it runs.
    """
    if tools.schedule != "rust":
        return None
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools), SESSION)


def job_store(tools: ToolsConfig, path: Path) -> JobStore:
    """Return the jobs in `path` for the voice service, as `[tools] schedule` says."""
    program = _program(tools)
    return JobStore(path) if program is None else RustJobStore(program, path)


def schedule_ops(
    tools: ToolsConfig, path: Path, *, twelve_hour: bool, voice_running: Callable[[], bool]
) -> ScheduleOps:
    """Return the three tools over the jobs in `path`, as `[tools] schedule` says."""
    program = _program(tools)
    if program is None:
        return ScheduleOps(JobStore(path), twelve_hour=twelve_hour, voice_running=voice_running)
    return RustScheduleOps(program, path, twelve_hour=twelve_hour, voice_running=voice_running)
