"""One story about reminders, done step by step with Python (`contracts/cases/schedule.json`)."""

import json
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Any

from jarvis.operations import OperationError, request_scope
from jarvis_host.schedule import JobStore, ScheduleOps

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis_host.schedule import Job


class _Story:
    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path
        self._now = self._steady = 0.0
        self._voice = True
        self._given: dict[int, list[Job]] = defaultdict(list)
        self._start()

    def _start(self) -> None:
        """Start the voice service: what the one before it knew besides the file is gone."""
        self._store = JobStore(self._path, lambda: self._now, lambda: self._steady)
        self._ops = ScheduleOps(
            self._store, clock=lambda: self._now, voice_running=lambda: self._voice
        )

    def step(self, step: dict[str, Any]) -> dict[str, Any]:
        self._now, self._voice = _epoch(step["at"]), step.get("voice", True)
        self._steady = self._now - step.get("ahead", 0)
        if "file" in step:
            self._path.parent.mkdir(mode=0o700, exist_ok=True)
            self._path.write_text(step["file"], encoding="utf-8")
        if "file" in step or "mode" in step:
            self._path.chmod(int(step.get("mode", "600"), 8))
        before = self._bytes()
        by = step.get("by", {})
        with request_scope(foreign=by.get("foreign", False)) as request:
            request.outside.update(by.get("outside", ()))
            try:
                answer = self._do(step)
            except OperationError as exc:
                answer = {"failed": str(exc)}
            except OSError:  # Python says so to the voice only, in words of its own
                answer = {"failed": None}
        after = self._bytes()
        return {**answer, "kept": None if before == after else _kept(after)}

    def _bytes(self) -> bytes:
        return self._path.read_bytes() if self._path.exists() else b""

    def _job(self, step: dict[str, Any]) -> Job:
        """Return a job as it was last given out, or as the time before."""
        return self._given[step["job"]][-2 if step.get("earlier") else -1]

    def _do(self, step: dict[str, Any]) -> dict[str, Any]:
        match step["do"]:
            case "add summary":
                return {"done": self._ops.add_summary(step["args"])}
            case "cancel summary":
                return {"done": self._ops.cancel_summary({"id": step["id"]})}
            case "add":
                result = self._ops.add(step["args"])
            case "list":
                result = self._ops.list_jobs({})
            case "cancel":
                result = self._ops.cancel({"id": step["id"]})
            case _:
                return {"done": self._serve(step)}
        said = asdict(result)
        words = {"text": said["text"], "spoken": said["spoken"]}
        return {"done": {**words, "ok": said["ok"], "origin": str(said["origin"])}}

    def _serve(self, step: dict[str, Any]) -> object:
        """Do what the voice service does with the jobs."""
        match step["do"]:
            case "start":
                return self._start()
            case "take":
                if step.get("unheard"):  # the answer of the look before never came
                    self._store.remember({**self._store.memory(), "unheard": True})
                due = self._store.look(self._now, self._steady)
                for one in due:
                    self._given[one.job.id].append(one.job)
                return [f"{one.job.id} {one.late_s:g}" for one in due]
            case "begin":
                return self._store.begin(self._job(step))
            case _:
                return self._store.note(self._job(step), step["outcome"])


def _epoch(moment: str) -> float:
    return datetime.fromisoformat(moment).timestamp()


def _kept(file: bytes) -> str:
    """Return what the file holds now, in a line: each job and when, and what became of each."""
    kept = json.loads(file)
    jobs = [f"{job['id']} {_moment(job['next'])}" for job in kept["jobs"]]
    ran = [f"{ran['job']['id']} {ran['outcome']}" for ran in kept["results"]]
    return f"{', '.join(jobs)} | {', '.join(ran)}"


def _moment(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().strftime("%m-%d %H:%M:%S")


def tell(steps: list[dict[str, Any]], path: Path) -> list[dict[str, Any]]:
    """Return what came of each step, with the jobs in `path`."""
    story = _Story(path)
    return [story.step(step) for step in steps]
