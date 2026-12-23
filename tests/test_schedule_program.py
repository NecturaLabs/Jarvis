"""Reminders that several processes keep in one file, at once and after one another.

Runs with a build of the program: `JARVIS_TOOLS_PROGRAM=<host-rs target>/release/jarvis-tools`.
"""

from __future__ import annotations

import collections
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import pytest
from schedule_jobs import JobStore, ScheduleOps, schedule_program

from jarvis.operations import OperationError, UncertainOutcomeError
from jarvis_host import schedule, toolprogram
from jarvis_host.schedule import PAUSE_DUE_S
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Iterator


__all__ = ["schedule_program"]  # it works beside every test here

PROGRAM: Final = os.environ.get("JARVIS_TOOLS_PROGRAM", "")
CROWDED: Final = 6
SECONDS: Final = float(os.environ.get("JARVIS_CROWD_S", "4"))
CROWD: Final = Path(__file__).parent / "schedule_crowd.py"
pytestmark = pytest.mark.skipif(not PROGRAM, reason="needs a build of the program")


@pytest.fixture
def program() -> Iterator[ToolProgram]:
    link = ToolProgram(Path(PROGRAM))
    yield link
    link.close()


def _crowd(folder: Path, *more: str) -> list[dict[str, Any]]:
    """Let six use one file at once, and return what all of them did."""
    (folder / "began").write_text(str(time.time()), encoding="utf-8")
    crowd = [
        subprocess.Popen([sys.executable, CROWD, folder, str(one), str(SECONDS), PROGRAM, *more])
        for one in range(CROWDED)
    ]
    file = folder / "state" / "schedule.json"
    while any(one.poll() is None for one in crowd):
        with contextlib.suppress(FileNotFoundError):
            json.loads(file.read_text(encoding="utf-8"))  # whole at any moment
        time.sleep(0.001)
    assert [one.returncode for one in crowd] == [0] * len(crowd)
    did = [
        {**json.loads(line), "by": number}
        for number in range(CROWDED)
        for line in (folder / f"did-{number}").read_text(encoding="utf-8").splitlines()
    ]
    for number in range(CROWDED):
        begun = [one for one in did if one["by"] == number and one.get("begun") is True]
        assert begun, f"{number} began nothing"
        assert [one for one in did if one["by"] == number and "added" in one]
    return did


def _number(did: dict[str, Any]) -> int:
    """Return the number of the job that was set."""
    return int(did["added"].split(":")[0].split()[-1])


def _none_is_lost(folder: Path, did: list[dict[str, Any]]) -> None:
    """Check that every job that was set is kept, was given out or was cancelled."""
    kept = json.loads((folder / "state" / "schedule.json").read_text(encoding="utf-8"))
    known = {job["id"] for job in kept["jobs"]}
    known |= {one["given"][0] for one in did if "given" in one}
    known |= {one["cancels"] for one in did if "cancels" in one}
    known |= {ran["job"]["id"] for ran in kept["results"]}
    added = [_number(one) for one in did if "added" in one]
    assert len(added) == len(set(added)), "a number was given twice"
    missing = set(added) - known
    assert [one for one in did if "added" in one and _number(one) in missing] == []


def test_a_crowd_gives_out_and_begins_each_job_once(tmp_path: Path) -> None:
    did = _crowd(tmp_path)

    given = collections.Counter(
        tuple(one["given"]) for one in did if "given" in one and not one["again"]
    )
    assert given
    assert [job for job, times in given.items() if times > 1] == []
    begun = collections.Counter(tuple(one["begin"]) for one in did if one.get("begun"))
    assert [job for job, times in begun.items() if times > 1] == []
    refused = [one for one in did if one.get("begun") is False]
    assert len(refused) > len(begun)  # more than one held each
    assert [one["lost"] for one in did if "lost" in one] == []
    _none_is_lost(tmp_path, did)


def test_a_program_killed_at_any_moment_leaves_the_file_whole_and_no_job_begins_twice(
    tmp_path: Path,
) -> None:
    did = _crowd(tmp_path, "kill")

    assert [one for one in did if "lost" in one]
    begun = collections.Counter(tuple(one["begin"]) for one in did if one.get("begun"))
    assert [job for job, times in begun.items() if times > 1] == []
    _none_is_lost(tmp_path, did)


def test_a_job_that_was_taken_is_given_to_the_next_service_and_begins_once(tmp_path: Path) -> None:
    path = tmp_path / "state" / "schedule.json"
    now = 1_800_000_000.0

    def clock() -> float:
        return now

    first, second = (JobStore(path, clock, clock) for _ in range(2))
    first.add({"text": "tea", "in_minutes": 5})
    now += 300
    (due,) = first.take_due()

    now += 1  # the voice service starts again
    (again,) = second.take_due()

    assert again.job == due.job
    listed = ScheduleOps(second).list_jobs({}).text
    assert "came due and is not known to have run" in listed
    assert second.begin(due.job) is True
    assert first.begin(due.job) is False


def _is_held(path: Path) -> bool:
    with (path.with_name(f"{path.name}.lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def test_a_program_that_stops_with_the_lock_does_not_stop_the_voice(
    tmp_path: Path, program: ToolProgram, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(toolprogram, "LAST_S", 0.5)
    path = tmp_path / "state" / "schedule.json"
    now = 1_800_000_000.0

    def clock() -> float:
        return now

    voice, second = schedule.JobStore(program, path, clock, clock), JobStore(path, clock, clock)
    second.add({"text": "tea", "in_minutes": 5})
    other = second.add({"text": "milk", "in_minutes": 60})
    assert second.take_due() == []  # its first look, which would give what the other holds
    busy = threading.Event()

    def note() -> None:
        with contextlib.suppress(UncertainOutcomeError):
            while not busy.is_set():
                voice.note(other, "failed")

    noting = threading.Thread(target=note)
    noting.start()
    while not program.pid:
        time.sleep(0.01)
    pid = program.pid
    while True:  # until it is stopped while it holds the lock
        os.kill(pid, signal.SIGSTOP)
        time.sleep(0.01)
        if _is_held(path):
            break
        os.kill(pid, signal.SIGCONT)
        time.sleep(0.001)
    busy.set()

    now += 300
    began = time.monotonic()
    with pytest.raises(OperationError, match="in use by another program"):
        second.take_due()
    assert time.monotonic() - began < 2
    with pytest.raises(UncertainOutcomeError):
        voice.take_due()
    assert time.monotonic() - began < 7
    noting.join()
    while _is_held(path):  # until the program that hangs was ended
        time.sleep(0.05)
    now += PAUSE_DUE_S
    taken = voice.take_due()

    assert [due.job.text for due in taken] == ["tea"]
    assert second.take_due() == []
