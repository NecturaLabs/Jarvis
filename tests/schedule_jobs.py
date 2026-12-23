"""The reminders as the program keeps them, for tests: a store and the tools over one jobs file.

A test that uses one needs the program and is skipped without
(`JARVIS_TOOLS_PROGRAM=<host-rs target>/release/jarvis-tools`). What the voice service never does
with a store, the tests do here: they add and cancel a job by its tool, and read the file as the
program left it.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

import pytest

from jarvis import contract
from jarvis.operations import OperationError, current_request, request_scope
from jarvis.statefile import StateFile
from jarvis_host import schedule
from jarvis_host.schedule import job_of
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator

    from jarvis.operations import Result
    from jarvis_host.schedule import Due, Job, Outcome

type Answer = Callable[[str, dict[str, Any]], dict[str, Any] | None]
PROGRAM: Final = os.environ.get("JARVIS_TOOLS_PROGRAM", "")
MAX_JOBS: Final[int] = contract.SCHEDULE["limits"]["jobs"]
MAX_RESULTS: Final[int] = contract.SCHEDULE["limits"]["results"]
RESULT_KEEP_S: Final = float(contract.SCHEDULE["limits"]["result_keep_s"])
_TOLD: Final = re.compile(r"^(\d+)\. ", re.MULTILINE)  # the number of each job in the list
_WRITE = vars(StateFile)["write"]


@dataclass(frozen=True)
class Ran:
    """How a job's latest run went, and when it was recorded."""

    job: Job
    outcome: Outcome
    at: float


class _Answers(ToolProgram):
    """The program, which must answer every call."""

    zone: str | None = None
    heard: Answer | None = None  # what is heard of the next call, instead of its answer

    @override
    def call(self, name: str, args: dict[str, Any], **more: Any) -> dict[str, Any] | None:
        if (zone := os.environ.get("TZ")) != self.zone:
            self.close()  # it keeps the time zone that it was started with
            self.zone = zone
        said = super().call(name, args, **more)
        assert said, f"{name} was not answered"
        if (heard := self.heard) is not None:
            self.heard = None
            return heard(name, args)
        return said


_LINK = _Answers(Path(PROGRAM or "/nonexistent"))


@pytest.fixture(scope="module", autouse=True)  # ruff: ignore[pytest-fixture-autouse] - each test of the module asks it
def schedule_program() -> Iterator[None]:
    """End the program after the tests of a module."""
    yield
    _LINK.close()


@contextlib.contextmanager
def _disk(path: Path) -> Generator[None]:
    """Let the program write nothing while the test lets Python write nothing.

    Then nothing new can be made in the folder. The error is the one that the test gives Python.

    Raises:
        OperationError: the program did nothing, for another reason.
        OSError: it could not write.
    """
    if not _writes_nothing():
        yield
        return
    path.parent.chmod(0o500)
    try:
        yield
    except OperationError as exc:
        if contract.SCHEDULE["unread"]["unwritten"] not in str(exc):
            raise
        raise OSError(28, "the disk is full") from exc
    finally:
        path.parent.chmod(0o700)


def _writes_nothing() -> bool:
    if vars(StateFile)["write"] is _WRITE:
        return False
    try:
        with tempfile.TemporaryDirectory() as folder:
            StateFile(Path(folder) / "try", 1, "a try").write({})
    except OSError:
        return True
    return False


class JobStore(schedule.JobStore):
    """The store of the voice service, with what the tests do and look at besides."""

    def __init__(
        self,
        path: Path,
        clock: Callable[[], float] | None = None,
        steady: Callable[[], float] | None = None,
    ) -> None:
        """Keep the jobs in `path`, by the clocks of the test."""
        if not PROGRAM:
            pytest.skip("needs the program (JARVIS_TOOLS_PROGRAM)")
        super().__init__(_LINK, path, clock, steady)
        self.path, self.clock, self.steady = path, clock, steady

    def lose(self, answer: Answer) -> JobStore:
        """Have the program do the next call, of which only what `answer` says is heard."""
        _LINK.heard = answer
        return self

    @override
    def look(self) -> list[Due]:
        with _disk(self.path):
            return super().look()

    @override
    def begin(self, job: Job) -> bool | None:
        with _disk(self.path):
            return super().begin(job)

    @override
    def note(self, job: Job, outcome: Outcome) -> None:
        with _disk(self.path):
            super().note(job, outcome)

    def _tool(self, name: str, args: dict[str, Any], **caller: object) -> dict[str, Any]:
        whose = {"foreign": False, "scheduled": False, "overlap": False, "outside": [], **caller}
        with _disk(self.path):
            done = self._jobs.ask(name, args, caller=whose, twelve_hour=True, voice=True)
        assert done is not None
        return done

    def _kept(self) -> dict[str, Any]:
        """Return the file as the program left it, or what an empty one holds."""
        return (
            json.loads(self.path.read_text("utf-8"))
            if self.path.exists()
            else {"jobs": [], "results": []}
        )

    def add(
        self, args: dict[str, Any], *, foreign: bool = False, outside: Iterable[str] = ()
    ) -> Job:
        """Add a job for the owner, or for a request that was heard or had read what is named."""
        self._tool("schedule_add", args, foreign=foreign, outside=sorted(outside))
        return max(_entries(self._kept()["jobs"], _job), key=lambda job: job.id)

    def jobs(self) -> list[Job]:
        """Return every job, the soonest first."""
        return self.listing()[0]

    def listing(self) -> tuple[list[Job], list[Ran]]:
        """Return every job, the soonest first, and each result that is told of.

        Both are empty when it is not known which there are.
        """
        try:
            told = {int(found) for found in _TOLD.findall(self._tool("schedule_list", {})["text"])}
        except OperationError:
            return [], []
        kept = self._kept()
        jobs = sorted(_entries(kept["jobs"], _job), key=lambda job: job.next)
        return jobs, [ran for ran in _entries(kept.get("results", []), _ran) if ran.job.id in told]

    def cancel(self, ident: int | None) -> list[Job]:
        """Cancel one job, or all of them, and return those that are gone."""
        before = self._waiting()
        with contextlib.suppress(OperationError):  # it is not known which there are
            self._tool("schedule_cancel", {"id": "all" if ident is None else str(ident)})
        left = self._waiting()
        return [job for number, job in before.items() if number not in left]

    def _waiting(self) -> dict[int, Job]:
        """Return the jobs that are listed, and those that were given out and did not begin."""
        kept = self._kept()
        due = [ran.job for ran in _entries(kept.get("results", []), _ran) if ran.outcome == "due"]
        return {job.id: job for job in [*_entries(kept["jobs"], _job), *due]}


def _entries[T](items: list[Any], read: Callable[[dict[str, Any]], T]) -> list[T]:
    """Return what `read` makes of each entry of the file, without the damaged ones."""
    entries: list[T] = []
    for item in items:
        with contextlib.suppress(LookupError, TypeError):
            entries.append(read(item))
    return entries


def _job(item: dict[str, Any]) -> Job:
    return job_of({"foreign": False, "outside": [], **item})


def _ran(item: dict[str, Any]) -> Ran:
    _ = contract.SCHEDULE["outcomes"][item["outcome"]]
    return Ran(_job(item["job"]), item["outcome"], item["at"])


def planned(args: dict[str, Any], now: float) -> Job:
    """Return the job that these arguments describe at `now`."""
    with tempfile.TemporaryDirectory() as folder:
        return JobStore(Path(folder) / "schedule.json", lambda: now).add(args)


def spoken_when(args: dict[str, Any], now: float) -> str:
    """Say when the job that these arguments describe is due, as the tool does."""
    with tempfile.TemporaryDirectory() as folder:
        store = JobStore(Path(folder) / "schedule.json", lambda: now)
        said = ScheduleOps(store).add(args).spoken
    start, end = contract.SCHEDULE["said"]["remind_spoken"].split("{when}")
    return said.removeprefix(start).removesuffix(end)


class ScheduleOps(schedule.ScheduleOps):
    """The tools over the file of a store."""

    def __init__(self, store: JobStore | None, **more: Any) -> None:  # ruff: ignore[any-type] - as `ScheduleOps`
        """Use the file of `store`, or none for a test that only looks at what the tools are."""
        if store is None:
            super().__init__(_LINK, Path("/nonexistent"), **more)
            return
        more = {"clock": store.clock, "steady": store.steady, **more}
        super().__init__(_LINK, store.path, **more)

    @override
    def add(self, args: dict[str, Any]) -> Result:
        """Add it for the owner when the test names no request, which the program would refuse."""
        if current_request() is not None:
            return super().add(args)
        with request_scope(foreign=False):
            return super().add(args)
