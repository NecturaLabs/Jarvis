"""One story about reminders, done step by step with Python (`contracts/cases/schedule.json`)."""

from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Any

from jarvis.operations import OperationError, request_scope
from jarvis_host.schedule import JobStore, ScheduleOps

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis_host.schedule import Job


def _epoch(moment: str) -> float:
    return datetime.fromisoformat(moment).timestamp()


class _Story:
    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path
        self._now = 0.0
        self._voice = True
        self._store = JobStore(path, lambda: self._now)
        self._ops = ScheduleOps(
            self._store, clock=lambda: self._now, voice_running=lambda: self._voice
        )
        self._given: dict[int, Job] = {}

    def step(self, step: dict[str, Any]) -> dict[str, Any]:
        self._now, self._voice = _epoch(step["at"]), step.get("voice", True)
        if "file" in step:
            self._path.parent.mkdir(mode=0o700, exist_ok=True)
            self._path.write_text(step["file"], encoding="utf-8")
            self._path.chmod(int(step.get("mode", "600"), 8))
        by = step.get("by", {})
        with request_scope(foreign=by.get("foreign", False)) as request:
            request.outside.update(by.get("outside", ()))
            try:
                answer = self._do(step)
            except OperationError as exc:
                answer = {"failed": str(exc)}
        return {**answer, "kept": self._kept()}

    def _kept(self) -> str | None:
        """The file, as far as a line shows it: the numbers of the jobs, and what became of each."""
        with request_scope(foreign=False), self._store._locked() as (_, kept):  # ruff: ignore[private-member-access]
            jobs = sorted(kept, key=lambda job: job.next)
            results = self._store._kept_results(jobs)  # ruff: ignore[private-member-access]
        if self._store.unread:
            return None
        ran = [f"{ran.job.id} {ran.outcome}" for ran in results]
        return f"{', '.join(str(job.id) for job in jobs)} | {', '.join(ran)}"

    def _do(self, step: dict[str, Any]) -> dict[str, Any]:
        match step["do"]:
            case "add summary":
                return {"done": self._ops.add_summary(step["args"])}
            case "cancel summary":
                return {"done": self._ops.cancel_summary({"id": step["id"]})}
            case "take":
                since = step.get("since")
                due = self._store.give_out(None if since is None else _epoch(since))
                self._given |= {one.job.id: one.job for one in due}
                return {"done": [f"{one.job.id} {one.late_s:g}" for one in due]}
            case "begin":
                return {"done": self._store.begin(self._given[step["job"]])}
            case "note":
                self._store.note(self._given[step["job"]], step["outcome"])
                return {"done": None}
            case "add":
                result = self._ops.add(step["args"])
            case "list":
                result = self._ops.list_jobs({})
            case _:
                result = self._ops.cancel({"id": step["id"]})
        said = asdict(result)
        words = {"text": said["text"], "spoken": said["spoken"]}
        return {"done": {**words, "ok": said["ok"], "origin": str(said["origin"])}}


def tell(steps: list[dict[str, Any]], path: Path) -> list[dict[str, Any]]:
    """Return what came of each step, with the jobs in `path`."""
    story = _Story(path)
    return [story.step(step) for step in steps]
