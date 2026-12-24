"""Reminders and requests under random clocks, restarts and failing writes: none lost, none twice.

Each seed is one story: a few jobs, and a voice service that looks for due ones every few minutes.
Meanwhile the PC's clock may be ahead or behind for some looks, the service may crash or be off,
and the jobs file may not be read or written. What must hold is judged by the true time.
"""

import contextlib
import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from schedule_jobs import JobStore, schedule_program

from jarvis.operations import OperationError
from jarvis.statefile import StateFile
from jarvis_host.schedule import Due, Job, same_job

if TYPE_CHECKING:
    from pathlib import Path


__all__ = ["schedule_program"]  # it works beside every test here

START = 1_795_168_800.0  # 2026-11-20 10:00 UTC
MINUTE, HOUR, DAY = 60.0, 3600.0, 86400.0
# Some are whole days, and some fit no job's interval, so that another of its times comes back.
WRONG_BY = (
    *(minutes * MINUTE for minutes in (3, 9, 20, 50, 100, 200)),
    *(5 * HOUR, 23 * HOUR, DAY, 400 * DAY),
)
STORIES = 60  # for each parameter below


def _next(job: Job, after: float) -> float:
    """Return the first time of a repeating job after `after`, when it is one of its times."""
    if job.repeat == "every":
        return after + job.every * MINUTE
    hour, minute = map(int, job.at.split(":"))
    day = datetime.fromtimestamp(after).astimezone()
    for ahead in range(1, 8):
        then = day + timedelta(days=ahead)
        if then.weekday() in job.days:
            break
    return datetime(then.year, then.month, then.day, hour, minute).astimezone().timestamp()


@dataclass(frozen=True)
class Look:
    """One look for due jobs: how far the clock was ahead, and whether the look worked."""

    at: float
    ahead: float
    worked: bool
    new: bool  # the first of a service that cannot know what a wrong clock left in the file
    held: frozenset[int]  # the jobs that an earlier look gave and that still wait


@dataclass(frozen=True)
class Held:
    """A job that a look gave."""

    due: Due
    at: float
    right: bool  # by a wrong clock, it is given before its time, which still comes


@dataclass
class Heard:
    """The times of one job that were done or told of."""

    given: list[tuple[float, float]] = field(default_factory=list[tuple[float, float]])
    done: list[float] = field(default_factory=list[float])
    unsure: list[float] = field(default_factory=list[float])
    others: list[float] = field(default_factory=list[float])  # early, or too late when it had come


@dataclass
class Story:
    """A PC with a jobs file, and what its owner hears of the jobs."""

    path: Path
    now: float = START
    ahead: float = 0.0
    was_wrong: bool = False
    broken: bool = False  # whether the file cannot be written now
    looked_at: float | None = None  # how far the clock was ahead at the service's last look
    unnoted: bool = False  # a job was told of, and the file does not say so yet
    held: list[Held] = field(default_factory=list[Held])
    looks: list[Look] = field(default_factory=list[Look])
    heard: dict[int, Heard] = field(default_factory=lambda: defaultdict(Heard))
    faults: list[str] = field(default_factory=list[str])

    def __post_init__(self) -> None:
        self.start()

    def start(self) -> None:
        """Start the voice service again: what it held in memory is gone."""
        self.held, self.new, self.looked_at = [], True, None
        self.store = JobStore(self.path, lambda: self.now + self.ahead, lambda: self.now)

    def look(self, *, private: bool = True) -> None:
        """Take the jobs that are due, as the voice does between two requests."""
        # A change of the file's mode makes the store read it again, so it is changed only then.
        if not private:
            self.path.chmod(0o644)
        worked = private
        due: list[Due] = []
        try:
            due = self.store.take_due()
        except OSError:
            worked = False
        if not private:
            self.path.chmod(0o600)
        self.unnoted = self.unnoted and not worked
        self.was_wrong = self.was_wrong or bool(self.ahead)
        # A look at which the clock was just set does not count. A service's first cannot know it.
        stands = self.looked_at in {None, self.ahead}
        self.looked_at = self.ahead
        held = frozenset(one.due.job.id for one in self.held)
        self.looks.append(Look(self.now, self.ahead, worked, self.new and self.was_wrong, held))
        self.new = self.new and not (worked and stands)
        for item in due:
            heard = self.heard[item.job.id]
            heard.given.append((self.now, item.job.next))
            self.held = [one for one in self.held if not same_job(one.due.job, item.job)]
            right = not self.ahead and item.job.next <= self.now
            self.held.append(Held(item, self.now, right))
            if self.ahead < 0 and stands:  # it is that time again, and its next one too
                heard.done.clear()

    def serve(self, *, crash: str) -> None:
        """Do or tell of each job that is held, and crash at the first when told to."""
        held, self.held = self.held, []
        for one in held:
            if crash == "before":
                self.start()
                return
            try:
                wanted = self.store.begin(one.due.job)
            except OSError, OperationError:
                wanted, self.unnoted = None, True
            if wanted is None:
                job, heard = one.due.job, self.heard[one.due.job.id]
                (heard.unsure if self.now >= job.next else heard.others).append(job.next)
            elif wanted:
                late = Due(one.due.job, one.due.late_s + self.now - one.at).missed
                self.run(one, late=late)
                if crash == "after":
                    self.start()
                    return
                with contextlib.suppress(OSError):  # as the voice does
                    self.store.note(one.due.job, "missed" if late else "completed")

    def run(self, one: Held, *, late: bool) -> None:
        """Do a job, or say that it came too late."""
        job, heard = one.due.job, self.heard[one.due.job.id]
        if one.right and job.next in heard.done:
            self.faults.append(f"{job} was done, and is {'said to be missed' if late else 'done'}")
        if one.right and job.next in heard.unsure and not late:
            self.faults.append(f"{job} was told of, and is done")
        if not late and one.right:
            heard.done.append(job.next)
        elif not late or job.repeat == "none" or self.now >= job.next:
            heard.others.append(job.next)

    def lost(self, job: Job) -> list[float]:
        """Return the times of `job` that came by a right clock, and of which nobody heard."""
        heard = self.heard[job.id]
        times = {*heard.done, *heard.unsure, *heard.others}
        if job.repeat == "none":
            return [] if times else [job.next]
        lost: list[float] = []
        at = job.next
        while at < self.now - HOUR:
            if at not in times and self.is_lost(job, at):
                lost.append(at)
            at = _next(job, at)
        return lost

    def is_lost(self, job: Job, at: float) -> bool:
        """Whether the first look that could give `at` gave neither that time nor a later one.

        The latest time stands for those that passed with it. While an earlier one of the job is
        still held, or given again to be told of, it waits. Around a wrong clock nothing is known.
        """
        for look in reversed([look for look in self.looks if look.at < at]):
            if look.ahead:
                return False
            if look.worked:
                break
        for look in self.looks:
            if look.at < at:
                continue
            if look.ahead or look.new:
                return False
            if not look.worked:
                continue
            given = self.heard[job.id].given
            now = {time for when, time in given if when == look.at}
            before = {time for when, time in given if when < look.at}
            if any(time >= at for time in now):
                return False
            if job.id not in look.held and not now & before:
                return True
        return False


def _jobs(story: Story, rng: random.Random) -> list[Job]:
    kinds: list[dict[str, Any]] = [
        {"in_minutes": rng.randint(5, 300)},
        {"at": f"{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}", "repeat": "daily"},
        {"repeat": "every", "every_minutes": rng.choice([5, 7, 30, 60, 180])},
    ]
    return [
        story.store.add({"text": f"job {n}", "action": rng.choice(["do", "remind"]), **kind})
        for n, kind in enumerate(rng.sample(kinds, rng.randint(1, 3)))
    ]


@pytest.mark.parametrize("clock", ["right", "wrong"])
@pytest.mark.parametrize("faults", [False, True], ids=["no fault", "faults"])
@pytest.mark.timeout(120)  # hundreds of jobs, which a busy computer needs over 30 s for
def test_no_job_is_lost_without_a_word_or_done_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: str, *, faults: bool
) -> None:
    write = StateFile.write
    story: Story

    def written(self: StateFile, data: dict[str, Any], **dumps: bool | int) -> None:
        if story.broken:
            raise OSError(28, "the disk is full")
        write(self, data, **dumps)

    monkeypatch.setattr(StateFile, "write", written)
    for seed in range(STORIES):
        rng = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage]
        story = Story(tmp_path / f"{seed}.json")
        jobs = _jobs(story, rng)
        wrong_for = dictated = 0
        for step in range(260):
            calm = step > 220  # so that all that is held is served by the end
            story.now += rng.uniform(20, 480)
            wrong_for -= 1
            if wrong_for <= 0:
                story.ahead = 0.0
                if clock == "wrong" and not calm and rng.random() < 0.1:
                    story.now += rng.choice([0, rng.uniform(0, HOUR)])  # often as the PC wakes
                    story.ahead = rng.choice(WRONG_BY) * rng.choice([-1, 1])
                    wrong_for = rng.choice([1, 1, 2, 3])
            if clock == "right" and not calm and rng.random() < 0.02:
                story.now += rng.uniform(0, DAY)  # the service was off, or the PC asleep
                if rng.random() < 0.5 and not story.unnoted:
                    story.start()
            broken = faults and not calm
            story.broken = broken and rng.random() < 0.1
            story.look(private=not (broken and rng.random() < 0.05))
            story.broken = broken and rng.random() < 0.1
            dictated = 0 if calm or dictated == 2 or rng.random() < 0.8 else dictated + 1
            if not dictated:
                crash = rng.choice(["before", "after", *[""] * 20])
                story.serve(crash="" if calm or story.unnoted or story.broken else crash)
        assert (seed, story.faults) == (seed, [])
        assert (seed, [story.lost(job) for job in jobs]) == (seed, [[] for _ in jobs])
