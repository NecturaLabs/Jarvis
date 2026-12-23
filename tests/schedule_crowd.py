"""One of many that use one file of reminders at once, through Python or through the Rust program.

`python schedule_crowd.py <side> <folder> <seed> <seconds> <program> [kill]` sets, cancels, lists
and takes jobs, and begins those that anyone was given, for a clock that runs fast. It writes what
it did, a JSON line each, to `<folder>/did-<seed>`. `test_schedule_program.py` starts them and
compares what they say. With `kill` it also kills its own program now and then, at any moment.
"""

import contextlib
import json
import os
import random
import signal
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis.operations import OperationError, UncertainOutcomeError
from jarvis_host import toolprogram
from jarvis_host.rustschedule import RustJobStore, RustScheduleOps
from jarvis_host.schedule import JobStore, ScheduleOps, job_of
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable

FAST: Final = 300.0  # seconds of the jobs' clock in a real one
BEGAN: Final = 1_800_000_000.0
REPEATS: Final = 0.3  # of the jobs that are set
LONGER_S: Final = 60.0
CANCELS: Final = 0.5  # of the times that it could


class Crowd:
    """One member of the crowd."""

    def __init__(self, side: str, folder: Path, seed: int, program: Path) -> None:
        """Use the file in `folder` through `side`."""
        super().__init__()
        self._folder = folder
        self._chance = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - so that a run can be repeated
        self._did = (folder / f"did-{seed}").open("a", encoding="utf-8")
        self._began = float((folder / "began").read_text(encoding="utf-8"))
        path = folder / "state" / "schedule.json"
        self._ops: ScheduleOps
        self._store: JobStore
        self.link = ToolProgram(program) if side == "rust" else None
        if self.link is None:
            self._store = JobStore(path, self._clock, self._clock)
            self._ops = ScheduleOps(self._store, clock=self._clock)
        else:
            self._store = RustJobStore(self.link, path, self._clock, self._clock)
            self._ops = RustScheduleOps(self.link, path, clock=self._clock, steady=self._clock)
        self.added = self.begun = 0
        self._read = 0  # how much of what was given to anyone it has seen

    def _clock(self) -> float:
        return BEGAN + (time.time() - self._began) * FAST

    def _tell(self, **did: object) -> None:
        self._did.write(json.dumps(did) + "\n")
        self._did.flush()

    def ask_again(self) -> None:
        """Take what was given out when the answer was lost, if one was."""
        while self._store.memory()["unheard"]:
            with contextlib.suppress(OperationError, UncertainOutcomeError):
                self._take()

    def step(self) -> None:
        """Do one thing. What came of it is told, also when nobody knows."""
        steps: dict[str, tuple[Callable[[], None], int]] = {
            "add": (self._add, 2),
            "take": (self._take, 2),
            "begin": (self._begin, 3),
            "cancel": (self._cancel, 1),
            "list": (self._list, 1),
        }
        often = [often for _step, often in steps.values()]
        (name,) = self._chance.choices(list(steps), often)
        try:
            steps[name][0]()
        except UncertainOutcomeError:
            self._tell(lost=name)
        except OperationError as exc:
            self._tell(refused=str(exc))

    def _add(self) -> None:
        args: dict[str, Any] = {"text": f"{os.getpid()} {self._chance.random()}"}
        if self._chance.random() < REPEATS:
            args |= {"repeat": "every", "every_minutes": 5}
        else:
            args["in_seconds"] = self._chance.randint(1, 900)
        self._tell(added=self._ops.add(args).text)
        self.added += 1

    def _take(self) -> None:
        known, now = self._store.memory(), self._clock()
        try:
            given = self._store.look(now, now)
        except UncertainOutcomeError:
            self._store.remember({**known, "unheard": True})  # as `take_due` does
            raise
        with (self._folder / "given").open("a", encoding="utf-8") as shared:
            for due in given:
                shared.write(json.dumps(asdict(due.job)) + "\n")
                # Its first look also gives what others hold, as after a new start.
                again = known["first"] or known["unheard"]
                self._tell(given=[due.job.id, due.job.next], again=again)

    def _begin(self) -> None:
        """Begin what anyone was given, as if a second one held it as well."""
        with (
            contextlib.suppress(FileNotFoundError),
            (self._folder / "given").open(encoding="utf-8") as shared,
        ):
            shared.seek(self._read)
            lines = shared.read()
            whole = lines.rfind("\n") + 1
            self._read += len(lines[:whole].encode())
            for line in lines[:whole].splitlines():
                job = job_of(json.loads(line))
                begun = self._store.begin(job)
                self._tell(begin=[job.id, job.next], begun=begun)
                self.begun += begun is True

    def _cancel(self) -> None:
        jobs = self._store.jobs()
        if jobs and self._chance.random() < CANCELS:
            job = self._chance.choice(jobs)
            self._tell(cancels=job.id)  # first, as the answer may be lost
            self._tell(cancelled=job.id, ok=self._ops.cancel({"id": str(job.id)}).ok)

    def _list(self) -> None:
        self._tell(listed=len(self._ops.list_jobs({}).text.splitlines()))


def _main(side: str, folder: str, seed: str, seconds: str, program: str, *more: str) -> None:
    crowd = Crowd(side, Path(folder), int(seed), Path(program))
    until = time.monotonic() + float(seconds)
    if "kill" in more and crowd.link is not None:
        link = crowd.link
        vars(toolprogram).update(CRASHES=10**9)  # it is started again however often it is killed

        def kill() -> None:
            chance = random.Random(int(seed) + 1000)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - as above
            while time.monotonic() < until:
                time.sleep(chance.uniform(0.0, 0.3))
                if pid := link.pid:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)

        threading.Thread(target=kill, daemon=True).start()
    # On a busy PC one may need longer until it had a turn.
    while (now := time.monotonic()) < until or (
        now < until + LONGER_S and not (crowd.added and crowd.begun)
    ):
        crowd.step()
    time.sleep(0.5)  # nobody is killed any more
    crowd.ask_again()
    if crowd.link is not None:
        crowd.link.close()


if __name__ == "__main__":
    _main(*sys.argv[1:])
