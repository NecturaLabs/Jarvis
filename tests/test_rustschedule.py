"""Reminders through the Rust program, seen from Python: nothing is done twice when an answer is
lost (ADR 0072). A stand-in answers for the program; `test_schedule_program.py` has the real one.
"""

import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, cast

import pytest

from jarvis.config import ToolsConfig
from jarvis.operations import OperationError, UncertainOutcomeError, request_scope
from jarvis.policy import Origin
from jarvis_host import toolprogram
from jarvis_host.rustschedule import (
    WITHIN_S,
    RustJobStore,
    RustScheduleOps,
    job_store,
    schedule_ops,
)
from jarvis_host.schedule import PAUSE_DUE_S, BusyError, JobStore, ScheduleOps
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

type Answer = Callable[[str, dict[str, Any]], dict[str, Any] | None]
SAID = {"text": "Done.", "spoken": "Yes.", "is_failed": False, "is_models": True}


class Link:
    """In the program's place: `answer` is what it says to a call, or raises."""

    def __init__(self, answer: Answer) -> None:
        """Answer calls with `answer`."""
        super().__init__()
        self._answer = answer
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def call(self, name: str, args: dict[str, Any], **more: Any) -> dict[str, Any] | None:  # ruff: ignore[any-type] - as `ToolProgram.call`
        """Say what this call came to, with nothing new to know unless `answer` says so."""
        self.calls.append((name, args, more["setting"]))
        said = self._answer(name, args)
        return {"memory": more["setting"]["memory"], **said} if said else said

    @property
    def program(self) -> ToolProgram:
        """This, as the program."""
        return cast("ToolProgram", self)


class _Clock:
    now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def _hangs(_name: str, _args: dict[str, Any]) -> dict[str, Any] | None:
    raise TimeoutError


def _ends(_name: str, _args: dict[str, Any]) -> dict[str, Any] | None:
    return {}


def _says_something_else(_name: str, _args: dict[str, Any]) -> dict[str, Any] | None:
    return {"done": 5}


LOST: list[Answer] = [_ends, _says_something_else, _hangs]


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "schedule.json"


@pytest.mark.parametrize("answer", LOST)
def test_a_change_whose_answer_is_lost_is_not_made_by_python(path: Path, answer: Answer) -> None:
    kept = JobStore(path).add({"text": "tea", "in_minutes": 5})
    ops = RustScheduleOps(Link(answer).program, path)

    with pytest.raises(UncertainOutcomeError, match="List the reminders"):
        ops.add({"text": "milk", "in_minutes": 5})
    with pytest.raises(UncertainOutcomeError) as lost:
        ops.cancel({"id": "1"})
    assert lost.value.origin is Origin.MODEL  # what is told of the call holds the job's words

    assert JobStore(path).jobs() == [kept]
    assert "tea" in ops.list_jobs({}).text  # what only reads is read again
    assert ops.cancel_summary({"id": "1"}) == 'cancel the reminder "tea"'


def test_python_does_what_the_program_does_not_take(path: Path) -> None:
    clock = _Clock()
    link = Link(lambda _name, _args: None)
    ops = RustScheduleOps(link.program, path, clock=clock, steady=clock)
    store = RustJobStore(link.program, path, clock, clock)

    assert ops.add({"text": "tea", "in_minutes": 5}).ok
    clock.now += 300
    (due,) = store.take_due()
    assert store.begin(due.job) is True
    store.note(due.job, "completed")

    assert "it was said" in ops.list_jobs({}).text
    assert [name for name, _args, _setting in link.calls] == [
        "schedule_add",
        "schedule_take",
        "schedule_begin",
        "schedule_note",
        "schedule_list",
    ]


def test_what_the_program_refuses_python_does_not_do(path: Path) -> None:
    ops = RustScheduleOps(Link(lambda _name, _args: {"failed": "Not now."}).program, path)

    with pytest.raises(OperationError, match=r"^Not now\.$"):
        ops.add({"text": "tea", "in_minutes": 5})
    with pytest.raises(OperationError, match=r"^Not now\.$"):
        ops.list_jobs({})

    assert JobStore(path).jobs() == []


def test_the_program_is_told_whose_request_it_is_and_how_long_it_has(path: Path) -> None:
    link = Link(lambda _name, _args: {"done": SAID})
    ops = RustScheduleOps(link.program, path, twelve_hour=False, voice_running=lambda: False)
    with request_scope(foreign=True, scheduled=True) as request:
        request.outside.update(("web", "file"))
        result = ops.add({"text": "tea", "in_minutes": 5})

    assert (result.text, result.spoken, result.origin) == ("Done.", "Yes.", Origin.MODEL)
    ((_name, args, setting),) = link.calls
    assert args == {"text": "tea", "in_minutes": 5}
    left = setting.pop("until") - time.clock_gettime(time.CLOCK_BOOTTIME)
    assert 0 < left < WITHIN_S  # so that it answers in time
    assert setting == {
        "file": str(path),
        "wait": 5,
        "now": None,
        "steady": None,
        "memory": JobStore(path).memory(),
        "twelve_hour": False,
        "voice": False,
        "caller": {
            "foreign": True,
            "scheduled": True,
            "overlap": False,
            "outside": ["file", "web"],
        },
    }


@pytest.mark.parametrize("lost", LOST)
def test_jobs_given_out_without_a_word_are_given_once_more_by_python(
    path: Path, lost: Answer
) -> None:
    clock = _Clock()
    JobStore(path, clock).add({"text": "tea", "in_minutes": 5})
    JobStore(path, clock).add({"text": "stretch", "repeat": "every", "every_minutes": 5})
    answers: list[Answer] = []

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Give the jobs out as the program does, with an answer that arrives or not."""
        program = JobStore(path, clock, clock)
        program.remember(link.calls[-1][2]["memory"])
        given = program.look(clock.now, clock.now)
        if answers:
            return answers.pop()(name, args)
        due = [{"job": asdict(one.job), "late_s": one.late_s} for one in given]
        done = {"due": due, "looked": True, "unread": None, "soonest": None, "stamp": None}
        return {"done": done, "memory": program.memory()}

    link = Link(answer)
    store = RustJobStore(link.program, path, clock, clock)
    assert store.take_due() == []
    clock.now += 300
    answers.append(lost)
    with pytest.raises(UncertainOutcomeError):
        store.take_due()
    clock.now += PAUSE_DUE_S
    again = store.take_due()

    assert len(link.calls) == 2
    assert sorted(due.job.text for due in again) == ["stretch", "tea"]
    assert {due.late_s for due in again} == {PAUSE_DUE_S}
    clock.now += PAUSE_DUE_S
    assert store.take_due() == []


def test_what_the_program_knows_is_kept_also_when_it_refuses(path: Path) -> None:
    known = {**JobStore(path).memory(), "lost": True, "copied": [5, 7]}
    link = Link(lambda _name, _args: {"failed": "Not now.", "memory": known})
    store = RustJobStore(link.program, path)

    for _ in range(2):
        with pytest.raises(OperationError):
            store.look(0.0, 0.0)

    assert link.calls[-1][2]["memory"] == {**known, "copied": (5, 7)}


@pytest.mark.parametrize("wrong", [None, {}, {"left": [{"id": 1}]}, {"looked_at": [5]}])
def test_an_answer_without_what_is_known_is_none(path: Path, wrong: dict[str, Any] | None) -> None:
    known = JobStore(path).memory()
    memory = {**known, **wrong} if wrong else wrong
    link = Link(lambda _name, _args: {"done": SAID, "memory": memory})

    with pytest.raises(UncertainOutcomeError):
        RustScheduleOps(link.program, path).add({"text": "tea", "in_minutes": 5})


def test_python_looks_itself_after_a_look_that_was_lost(path: Path) -> None:
    clock = _Clock()
    link = Link(_ends)  # it fails inside, each time, and that is no crash
    store = RustJobStore(link.program, path, clock, clock)
    JobStore(path, clock).add({"text": "tea", "in_minutes": 5})
    clock.now += 300

    with pytest.raises(UncertainOutcomeError):
        store.take_due()
    clock.now += PAUSE_DUE_S

    assert [due.job.text for due in store.take_due()] == ["tea"]
    assert len(link.calls) == 1


@pytest.mark.parametrize("lost", LOST)
def test_that_a_damaged_file_was_set_aside_is_told_also_when_the_answer_is_lost(
    path: Path, lost: Answer
) -> None:
    clock = _Clock()
    path.parent.mkdir()
    path.write_text("{", encoding="utf-8")

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Set the file aside, as the program does before it writes a new one, and end."""
        if path.exists():
            path.rename(path.with_name("schedule.json.bad-1"))
        return lost(name, args)

    store = RustJobStore(Link(answer).program, path, clock, clock)
    with pytest.raises(UncertainOutcomeError):
        store.take_due()
    clock.now += PAUSE_DUE_S

    (due,) = store.take_due()
    assert "were damaged" in due.job.text


def test_the_lock_is_waited_for_from_when_the_program_reads_the_call(path: Path) -> None:
    link = Link(lambda _name, _args: None)
    store = RustJobStore(link.program, path)
    store.add({"text": "tea", "in_minutes": 5})
    now = time.clock_gettime(time.CLOCK_BOOTTIME)

    store.take_due()
    RustScheduleOps(link.program, path).list_jobs({})

    (_name, _args, take), (_name, _args, listing) = link.calls
    assert (take["wait"], listing["wait"]) == (0.5, 5)
    # So a program that has to start first is not told that another one holds the file.
    assert take["until"] - now > 1.5
    assert listing["until"] - now > 5


@pytest.mark.parametrize("lost", LOST)
def test_a_job_whose_beginning_nobody_heard_of_is_noted_later(path: Path, lost: Answer) -> None:
    clock = _Clock()
    python = JobStore(path, clock, clock)
    job = python.add({"text": "pay", "action": "do", "in_minutes": 5})
    clock.now += 300
    python.take_due()
    store = RustJobStore(Link(lost).program, path, clock, clock)

    with pytest.raises(UncertainOutcomeError):
        store.begin(job)

    assert store.memory()["unnoted"] == [asdict(job)]


def test_the_voice_waits_for_a_busy_file_once_and_then_leaves_it(path: Path) -> None:
    clock = _Clock()
    link = Link(lambda _name, _args: {"failed": "It is busy.", "is_busy": True})
    store = RustJobStore(link.program, path, clock, clock)
    JobStore(path, clock).add({"text": "tea", "in_minutes": 5})

    with pytest.raises(BusyError):
        store.take_due()
    clock.now += PAUSE_DUE_S - 1
    assert store.take_due() == []
    assert len(link.calls) == 1
    clock.now += 1
    with pytest.raises(BusyError):
        store.take_due()
    assert store.memory()["unheard"] is False


def test_the_setting_chooses_the_side(path: Path) -> None:
    rust, python = ToolsConfig(), ToolsConfig(schedule="python")

    def ops(tools: ToolsConfig) -> ScheduleOps:
        return schedule_ops(tools, path, twelve_hour=True, voice_running=lambda: True)

    assert [type(ops(rust)), type(job_store(rust, path))] == [RustScheduleOps, RustJobStore]
    assert [type(ops(python)), type(job_store(python, path))] == [ScheduleOps, JobStore]


def test_a_reminder_that_hangs_ends_no_other_work(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[ToolProgram] = []
    ask = ToolProgram.call

    def call(self: ToolProgram, name: str, args: dict[str, Any], **more: Any) -> object:  # ruff: ignore[any-type] - as `ToolProgram.call`
        given.append(self)
        return ask(self, name, args, **more)

    monkeypatch.setattr(ToolProgram, "call", call)
    tools = ToolsConfig(schedule="rust", program="/nonexistent/jarvis-tools")
    job_store(tools, path).take_due()
    schedule_ops(tools, path, twelve_hour=True, voice_running=lambda: True).list_jobs({})

    others = toolprogram.shared(toolprogram.chosen(tools))  # a download, a page, a song
    assert given
    assert others not in given
