"""Reminders kept by Python and by the Rust program in one file, at once and after one another.

Runs with a build of the program: `JARVIS_TOOLS_PROGRAM=<host-rs target>/release/jarvis-tools`.
"""

from __future__ import annotations

import collections
import contextlib
import fcntl
import json
import os
import random
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast, override

import pytest

from jarvis.operations import OperationError, UncertainOutcomeError, request_scope
from jarvis_host import toolprogram
from jarvis_host.rustschedule import RustJobStore, RustScheduleOps
from jarvis_host.schedule import PAUSE_DUE_S, JobStore, ScheduleOps
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis_host.schedule import Due, Job, Outcome

PROGRAM: Final = os.environ.get("JARVIS_TOOLS_PROGRAM", "")
SECONDS: Final = float(os.environ.get("JARVIS_CROWD_S", "4"))
STORIES: Final = int(os.environ.get("JARVIS_STORIES", "40"))
CROWD: Final = Path(__file__).parent / "schedule_crowd.py"
pytestmark = pytest.mark.skipif(not PROGRAM, reason="needs a build of the program")


@pytest.fixture
def program() -> Iterator[ToolProgram]:
    link = ToolProgram(Path(PROGRAM))
    yield link
    link.close()


def _crowd(folder: Path, *more: str) -> list[dict[str, Any]]:
    """Let three of each side use one file at once, and return what all of them did."""
    (folder / "began").write_text(str(time.time()), encoding="utf-8")
    sides = [(side, number) for number, side in enumerate(["python", "rust"] * 3)]
    crowd = [
        subprocess.Popen(
            [sys.executable, CROWD, side, folder, str(n), str(SECONDS), PROGRAM, *more]
        )
        for side, n in sides
    ]
    file = folder / "state" / "schedule.json"
    while any(one.poll() is None for one in crowd):
        with contextlib.suppress(FileNotFoundError):
            json.loads(file.read_text(encoding="utf-8"))  # whole at any moment
        time.sleep(0.001)
    assert [one.returncode for one in crowd] == [0] * len(crowd)
    did = [
        {**json.loads(line), "by": side}
        for side, number in sides
        for line in (folder / f"did-{number}").read_text(encoding="utf-8").splitlines()
    ]
    for side in ("python", "rust"):
        begun = [one for one in did if one["by"] == side and one.get("begun") is True]
        assert begun, f"{side} began nothing"
        assert [one for one in did if one["by"] == side and "added" in one]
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


def test_a_crowd_of_both_sides_gives_out_and_begins_each_job_once(tmp_path: Path) -> None:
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


@pytest.mark.parametrize("first", ["python", "rust"])
def test_a_job_the_other_side_took_is_given_to_the_next_service_and_begins_once(
    tmp_path: Path, program: ToolProgram, first: str
) -> None:
    path = tmp_path / "state" / "schedule.json"
    now = 1_800_000_000.0

    def clock() -> float:
        return now

    stores = {
        "python": JobStore(path, clock, clock),
        "rust": RustJobStore(program, path, clock, clock),
    }
    ops = {
        "python": ScheduleOps(stores["python"], clock=clock),
        "rust": RustScheduleOps(program, path, clock=clock, steady=clock),
    }
    second = "rust" if first == "python" else "python"
    ops[second].add({"text": "tea", "in_minutes": 5})
    now += 300
    (due,) = stores[first].take_due()

    now += 1  # the voice service starts again, with the other side
    (again,) = stores[second].take_due()
    listed = [side.list_jobs({}).text for side in ops.values()]

    assert again.job == due.job
    assert listed[0] == listed[1]
    assert "came due and is not known to have run" in listed[0]
    assert stores[second].begin(due.job) is True
    assert stores[first].begin(due.job) is False


class _Sometimes(ToolProgram):
    """The program, which takes only some of the calls. Python does the others."""

    chance = random.Random(0)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - so that a run can be repeated

    @override
    def call(self, name: str, args: dict[str, Any], **more: Any) -> dict[str, Any] | None:
        return None if self.chance.random() < 0.5 else super().call(name, args, **more)


class _Pair:
    """The same jobs in two files: Python alone keeps one, and the other is the program's."""

    def __init__(self, folder: Path, program: ToolProgram, seed: int) -> None:
        """Keep both in `folder`, and do what `seed` says."""
        super().__init__()
        self.now, self.ahead = 1_795_168_800.0, 0.0  # 2026-11-20 10:00 UTC
        self.chance = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - as above
        self._program = program
        self._files = [folder / side / "schedule.json" for side in ("python", "rust")]
        self._held: list[Job] = []
        self.done: collections.Counter[str] = collections.Counter()
        self.start()

    def _clock(self) -> float:
        return self.now + self.ahead

    def _steady(self) -> float:
        return self.now

    def start(self) -> None:
        """Start the voice service again. The one before it keeps what it held, and is wrong."""
        python, rust = self._files
        clocks = (self._clock, self._steady)
        stores = JobStore(python, *clocks), RustJobStore(self._program, rust, *clocks)
        self._stores: tuple[JobStore, JobStore] = stores
        self._ops: tuple[ScheduleOps, ScheduleOps] = (  # in another process than the voice service
            ScheduleOps(JobStore(python, *clocks), clock=clocks[0]),
            RustScheduleOps(self._program, rust, clock=clocks[0], steady=clocks[1]),
        )

    def _both(self, name: str, do: Callable[[JobStore, ScheduleOps], object]) -> object:
        """Do the same with both, and check that nothing shows which is which."""
        apart = self._stores[0].memory()["apart"]
        came = [_came(do, *side) for side in zip(self._stores, self._ops, strict=True)]
        assert came[0] == came[1], name
        files = [file.read_bytes() if file.exists() else None for file in self._files]
        assert files[0] == files[1], name
        known = [store.memory() for store in self._stores]
        for one in known:
            one["copied"] = one["copied"] is not None  # each has its own file
            one["looked_at"] = sorted(one["looked_at"], key=str)
        assert known[0] == known[1], name
        if name == "look" and apart in {
            None,
            self._clock() - self.now,
        }:  # nobody just set the clock
            assert self._stores[0].unread == self._stores[1].unread
        self.done[f"{name}: {came[0][0]}"] += 1
        return came[0][1]

    def _put(self, text: str | None = None, mode: int = 0o600) -> None:
        for file in self._files:
            if text is not None:
                file.write_text(text, encoding="utf-8")
            if file.exists():
                file.chmod(mode)

    def _hurt(self) -> str:
        """Return the file with something wrong in it."""
        text = self._files[0].read_text(encoding="utf-8")
        if self.chance.random() < 0.3:
            return text[: self.chance.randrange(len(text))]
        kept = json.loads(text)
        entries = kept["jobs"] + [ran["job"] for ran in kept["results"]] + kept["results"]
        odd = ["5", 5, 5.0, None, True, [], {}, "", -1, float("nan"), "daily", "9:00", [0, 9]]
        if entries:
            entry = self.chance.choice(entries)
            entry[self.chance.choice(list(entry))] = self.chance.choice(odd)
        else:
            kept[self.chance.choice(list(kept))] = self.chance.choice(odd)
        return json.dumps(kept)

    def step(self) -> None:
        """Let some time pass, and do one thing."""
        chance = self.chance
        self.now += chance.choice([0.5, 20, 170, 400, 3600, 40_000])
        if chance.random() < 0.1:
            self.ahead = chance.choice([0, 0, 60, -300, 86_400, -86_400, 400 * 86_400])
        if chance.random() < 0.03 and self._files[0].exists():
            self._put(self._hurt())
        self._put(mode=0o644 if chance.random() < 0.05 else 0o600)
        what = chance.choices(
            ["add", "look", "begin", "note", "cancel", "start"], [4, 8, 5, 2, 1, 1]
        )
        match what[0]:
            case "add":
                args = self._asked()
                self._both("add", lambda _store, ops: ops.add(args))
            case "look":
                now, steady = self._clock(), self.now
                due = self._both("look", lambda store, _ops: store.look(now, steady))
                self._held += [one.job for one in cast("list[Due]", due or [])]
            case "begin" if self._held:
                job = self._held.pop(chance.randrange(len(self._held)))
                self._both("begin", lambda store, _ops: store.begin(job))
                self._held += [job] * (chance.random() < 0.3)
            case "note" if self._held:
                job = chance.choice(self._held)
                outcomes: list[Outcome] = ["completed", "failed", "missed"]
                outcome = chance.choice(outcomes)
                self._both("note", lambda store, _ops: store.note(job, outcome))
            case "cancel":
                which = {"id": chance.choice(["all", *map(str, range(1, 9))])}
                self._both("cancel", lambda _store, ops: ops.cancel(which))
            case _:
                self.start()
        self._both("list", lambda _store, ops: ops.list_jobs({}))

    def _asked(self) -> dict[str, Any]:
        chance = self.chance
        args = {"text": f"job {chance.random()}", "action": chance.choice(["do", "remind"])}
        at = f"{chance.randrange(24)}:{chance.randrange(60):02d}"
        kinds: list[dict[str, Any]] = [
            {"in_minutes": chance.randint(1, 300)},
            {"repeat": "every", "every_minutes": chance.choice([5, 7, 60, 1440])},
            {"repeat": chance.choice(["daily", "weekdays", "weekends"]), "at": at},
            {"repeat": "weekly", "at": at, "day": chance.choice(["monday", "friday"])},
        ]
        return args | chance.choice(kinds)


def _came(
    do: Callable[[JobStore, ScheduleOps], object], store: JobStore, ops: ScheduleOps
) -> tuple[str, object, str]:
    """Return what came of it, or why nothing did."""
    try:
        with request_scope(foreign=False):
            return "done", do(store, ops), ""
    except OperationError as exc:
        return "failed", None, str(exc)


@pytest.mark.parametrize("is_mixed", [False, True], ids=["one side", "now this side, now that"])
def test_both_sides_do_the_same_whatever_happens(tmp_path: Path, *, is_mixed: bool) -> None:
    link = (_Sometimes if is_mixed else ToolProgram)(Path(PROGRAM))
    done: collections.Counter[str] = collections.Counter()
    try:
        for seed in range(STORIES):
            pair = _Pair(tmp_path / str(seed), link, seed)
            for step in range(80):
                try:
                    pair.step()
                except AssertionError as exc:
                    exc.add_note(f"in step {step} of story {seed}")
                    raise
            done += pair.done
    finally:
        link.close()
    assert {f"{name}: failed" for name in ("add", "begin", "cancel", "list", "note")} <= set(done)
    assert min(done.values()) > 5, done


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

    rust, python = RustJobStore(program, path, clock, clock), JobStore(path, clock, clock)
    python.add({"text": "tea", "in_minutes": 5})
    other = python.add({"text": "milk", "in_minutes": 60})
    assert python.take_due() == []  # its first look, which would give what the other side holds
    busy = threading.Event()

    def note() -> None:
        with contextlib.suppress(UncertainOutcomeError):
            while not busy.is_set():
                rust.note(other, "failed")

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
        python.take_due()
    assert time.monotonic() - began < 2
    with pytest.raises(UncertainOutcomeError):
        rust.take_due()
    assert time.monotonic() - began < 7
    noting.join()
    while _is_held(path):  # until the program that hangs was ended
        time.sleep(0.05)
    now += PAUSE_DUE_S
    taken = rust.take_due()

    assert [due.job.text for due in taken] == ["tea"]
    assert python.take_due() == []
