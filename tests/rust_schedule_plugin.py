"""Runs the tests of reminders with the Rust program at work (ADR 0072).

`JARVIS_TOOLS_PROGRAM=<host-rs target>/release/jarvis-tools uv run pytest -p rust_schedule_plugin
tests/test_schedule.py tests/test_schedule_random.py`. The program does the tools and gives out what
is due, while a test that looks at the store itself does so with Python: so each side goes on from
what the other wrote. A call that the program has no answer for fails the test, where Jarvis would
go on in Python.
"""

import contextlib
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest

from jarvis import contract
from jarvis.operations import OperationError, current_request, request_scope
from jarvis.statefile import StateFile
from jarvis_host import schedule
from jarvis_host.rustschedule import RustJobStore, RustScheduleOps
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis.operations import Result
    from jarvis_host.schedule import Due, Job, JobStore, Outcome

# What each side has a test of its own for.
_IN_PYTHON = {
    "test_a_program_stopped_with_the_lock_holds_nobody_up": "test_schedule_program.py",
    "test_nothing_is_due_before_its_time_and_the_file_is_not_read_each_time": "Python looks",
    # The gate refuses these before a tool runs, and the program once more (its `stories.rs`).
    "test_adding_a_request_beside_outside_words_promises_no_check": "refused by the program",
    "test_a_job_added_from_pc_audio_is_marked_so": "refused by the program",
    # The disk of the plugin does not let it be set aside, either.
    "test_a_damaged_jobs_file_is_told_of_once_the_disk_has_room": "see `store.rs`",
    "test_a_damaged_entry_is_kept_in_a_copy_and_logged_once": "the program logs it itself",
    "test_the_store_goes_by_a_clock_that_nobody_sets_and_that_goes_on_in_sleep": "Python's default",
    "test_between_two_frames_the_file_is_not_even_looked_at": "Python looks, whoever takes",
}


class _Answers(ToolProgram):
    """The program, which must answer every call."""

    calls = 0
    zone: str | None = None

    @override
    def call(self, name: str, args: dict[str, Any], **more: Any) -> dict[str, Any]:
        if (zone := os.environ.get("TZ")) != _Answers.zone:
            self.close()  # it keeps the time zone that it was started with
            _Answers.zone = zone
        said = super().call(name, args, **more)
        assert said, f"{name} was not answered"
        _Answers.calls += 1
        return said


_LINK = _Answers(Path(os.environ["JARVIS_TOOLS_PROGRAM"]))


_WRITE = vars(StateFile)["write"]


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


class _Store(RustJobStore):
    def __init__(
        self,
        path: Path,
        clock: Callable[[], float] | None = None,
        steady: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(_LINK, path, clock, steady)
        self.path, self.clock, self.steady = path, clock, steady

    @override
    def look(self, now: float, steady: float) -> list[Due]:
        with _disk(self.path):
            return super().look(now, steady)

    @override
    def begin(self, job: Job) -> bool | None:
        with _disk(self.path):
            return super().begin(job)

    @override
    def note(self, job: Job, outcome: Outcome) -> None:
        with _disk(self.path):
            super().note(job, outcome)


class _Ops(RustScheduleOps):
    def __init__(self, store: JobStore, **more: Any) -> None:  # ruff: ignore[any-type] - as `ScheduleOps`
        # One that only names the tools has no store.
        path, clock = getattr(store, "path", Path("/nonexistent")), getattr(store, "clock", None)
        more.setdefault("clock", clock)
        more.setdefault("steady", getattr(store, "steady", None))
        super().__init__(_LINK, path, **more)

    @override
    def add(self, args: dict[str, Any]) -> Result:
        """Add it for the owner when the test names no request, which the program would refuse."""
        if current_request() is not None:
            return super().add(args)
        with request_scope(foreign=False):
            return super().add(args)


vars(schedule).update(JobStore=_Store, ScheduleOps=_Ops)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        name = item.originalname if isinstance(item, pytest.Function) else item.name
        if name in _IN_PYTHON:
            item.add_marker(pytest.mark.skip(reason=_IN_PYTHON[name]))


def pytest_sessionfinish() -> None:
    """End the program, and say how many calls it answered."""
    _LINK.close()
    print(f"\nthe program answered {_Answers.calls} calls")
