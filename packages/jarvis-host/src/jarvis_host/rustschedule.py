"""Reminders and scheduled requests through the Rust program `jarvis-tools` (ADR 0072).

The program reads and changes the same jobs file under the same lock as `schedule.py`, so a job that
came due is given out once, whichever side asks. Python keeps what each operation is, when the voice
service looks for due jobs, and all of it for when there is no program.
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, Final, cast, override

from jarvis import contract
from jarvis.operations import OperationError, Result, UncertainOutcomeError, current_request
from jarvis.policy import Origin
from jarvis_host.schedule import WAIT_DUE_S, WAIT_S, Due, JobStore, ScheduleOps, job_of

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.schedule import Job, Outcome
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "schedule"  # the program keeps nothing between two calls
WITHIN_S: Final = 2 * WAIT_S  # how long a program that hangs is waited for
WITHIN_DUE_S: Final = 3.0  # and by the voice, which hears nothing meanwhile
LOST: Final[str] = contract.SCHEDULE["unread"]["lost"]


def _until(seconds: float) -> float:
    """Return when that is, by the clock that also runs while the PC sleeps."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) + seconds


class _Jobs:
    """The program's side of one jobs file."""

    def __init__(
        self, program: ToolProgram, path: Path, clock: Callable[[], float] | None = None
    ) -> None:
        super().__init__()
        self._program, self._path, self._clock = program, path, clock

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

        Raises:
            OperationError: it did nothing, and says why.
            UncertainOutcomeError: it had the call and gave no answer that can be read.
        """
        now = None if self._clock is None else self._clock()
        where = {"file": str(self._path), "until": _until(wait), "now": now, **setting}
        try:
            said = self._program.call(name, args, session=SESSION, within=within, setting=where)
        except TimeoutError as exc:
            raise UncertainOutcomeError(LOST) from exc
        if said is None:
            return None
        if isinstance(why := said.get("failed"), str):
            raise OperationError(why)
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
        self, program: ToolProgram, path: Path, clock: Callable[[], float] | None = None
    ) -> None:
        """Use `program`; the jobs are in `path`. Without a `clock` (tests) it reads its own."""
        super().__init__(path, clock or time.time)
        self._jobs = _Jobs(program, path, clock)

    @override
    def give_out(self, since: float | None) -> list[Due]:
        done = self._jobs.ask(
            "schedule_take", {"since": since}, wait=WAIT_DUE_S, within=WITHIN_DUE_S
        )
        if done is None:
            return super().give_out(since)
        try:
            due = [Due(job_of(item["job"]), float(item["late_s"])) for item in done["due"]]
            soonest, stamp = done["soonest"], done["stamp"]
            seen = None if stamp is None else (int(stamp[0]), int(stamp[1]), int(stamp[2]))
        except (LookupError, TypeError, ValueError) as exc:
            raise UncertainOutcomeError(LOST) from exc
        self.looked_at(None if soonest is None else float(soonest), seen)
        return due

    @override
    def begin(self, job: Job) -> bool | None:
        done = self._jobs.ask("schedule_begin", {"job": asdict(job)})
        return super().begin(job) if done is None else cast("bool | None", done.get("begun"))

    @override
    def note(self, job: Job, outcome: Outcome) -> None:
        if self._jobs.ask("schedule_note", {"job": asdict(job), "outcome": outcome}) is None:
            super().note(job, outcome)


class RustScheduleOps(ScheduleOps):
    """The three tools, which the program does."""

    def __init__(
        self,
        program: ToolProgram,
        path: Path,
        *,
        twelve_hour: bool = True,
        clock: Callable[[], float] | None = None,
        voice_running: Callable[[], bool] = lambda: True,
    ) -> None:
        """Use `program`; the rest is as for `ScheduleOps`."""
        wall = clock or time.time
        super().__init__(
            JobStore(path, wall), twelve_hour=twelve_hour, clock=wall, voice_running=voice_running
        )
        self._jobs = _Jobs(program, path, clock)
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
        done = self._done("schedule_cancel", args)
        return super().cancel(args) if done is None else done

    @override
    def add_summary(self, args: dict[str, Any]) -> str:
        return self._summary("schedule_add_summary", args) or super().add_summary(args)

    @override
    def cancel_summary(self, args: dict[str, Any]) -> str:
        return self._summary("schedule_cancel_summary", args) or super().cancel_summary(args)


def _program(tools: ToolsConfig) -> ToolProgram | None:
    """Return the program when `[tools] schedule` chooses it."""
    if tools.schedule != "rust":
        return None
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools))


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
