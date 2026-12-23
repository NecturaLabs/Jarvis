"""Reminders when the program gives no answer: nothing is done twice and none is lost.

A stand-in answers for the program; `test_schedule_program.py` has the real one.
"""

import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, cast

import pytest
import schedule_jobs
from schedule_jobs import schedule_program

from jarvis.config import ToolsConfig
from jarvis.operations import OperationError, UncertainOutcomeError, request_scope
from jarvis.policy import Origin
from jarvis_host import toolprogram
from jarvis_host.schedule import (
    PAUSE_DUE_S,
    WITHIN_S,
    BusyError,
    Job,
    JobStore,
    ScheduleOps,
    job_store,
    schedule_ops,
)
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["schedule_program"]  # it works beside every test here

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


def _known(path: Path) -> dict[str, Any]:
    """Return what a new store knows."""
    return JobStore(Link(lambda _name, _args: None).program, path).memory()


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
    """A file for the reminders: without one the voice service asks for nothing."""
    file = tmp_path / "state" / "schedule.json"
    file.parent.mkdir(mode=0o700)
    file.touch(mode=0o600)
    return file


@pytest.mark.parametrize("answer", LOST)
def test_what_became_of_a_change_is_not_known_without_an_answer(path: Path, answer: Answer) -> None:
    ops = ScheduleOps(Link(answer).program, path)

    with pytest.raises(UncertainOutcomeError, match="List the reminders"):
        ops.add({"text": "milk", "in_minutes": 5})
    with pytest.raises(UncertainOutcomeError) as lost:
        ops.cancel({"id": "1"})
    assert lost.value.origin is Origin.MODEL  # what is told of the call holds the job's words

    with pytest.raises(OperationError) as unread:
        ops.list_jobs({})
    assert not isinstance(unread.value, UncertainOutcomeError)  # it only reads
    assert ops.cancel_summary({"id": "1"}) == "cancel job number 1"
    assert (
        ops.add_summary({"text": " call  mum ", "in_minutes": 5})
        == 'set a reminder saying "call mum"'
    )


def test_nothing_is_done_or_lost_while_no_program_answers(path: Path) -> None:
    clock = _Clock()
    link = Link(lambda _name, _args: None)
    ops = ScheduleOps(link.program, path, clock=clock, steady=clock)
    store = JobStore(link.program, path, clock, clock)
    job = Job(1, "remind", "tea", "none", "", (), 0, clock.now)

    for do in (
        lambda: ops.add({"text": "tea", "in_minutes": 5}),
        lambda: ops.list_jobs({}),
        lambda: ops.cancel({"id": "1"}),
        lambda: store.note(job, "completed"),
    ):
        with pytest.raises(OperationError, match="List the reminders"):
            do()
    known = store.memory()
    with pytest.raises(BusyError):  # so that the voice asks again
        store.begin(job)
    with pytest.raises(BusyError):
        store.take_due()

    assert store.memory() == known
    assert store.take_due() == []
    assert len(link.calls) == 6
    clock.now += PAUSE_DUE_S
    with pytest.raises(BusyError):
        store.take_due()


def test_a_refusal_of_the_program_is_told_in_its_words(path: Path) -> None:
    ops = ScheduleOps(Link(lambda _name, _args: {"failed": "Not now."}).program, path)

    with pytest.raises(OperationError, match=r"^Not now\.$"):
        ops.add({"text": "tea", "in_minutes": 5})
    with pytest.raises(OperationError, match=r"^Not now\.$"):
        ops.list_jobs({})


def test_the_program_is_told_whose_request_it_is_and_how_long_it_has(path: Path) -> None:
    link = Link(lambda _name, _args: {"done": SAID})
    ops = ScheduleOps(link.program, path, twelve_hour=False, voice_running=lambda: False)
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
        "memory": _known(path),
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
def test_jobs_given_out_without_a_word_are_given_once_more(path: Path, lost: Answer) -> None:
    path.unlink()
    clock = _Clock()
    chat = schedule_jobs.JobStore(path, clock)
    chat.add({"text": "tea", "in_minutes": 5})
    chat.add({"text": "stretch", "repeat": "every", "every_minutes": 5})
    store = schedule_jobs.JobStore(path, clock, clock)
    assert store.take_due() == []
    clock.now += 300
    with pytest.raises(UncertainOutcomeError):
        store.lose(lost).take_due()
    clock.now += PAUSE_DUE_S
    again = store.take_due()

    assert sorted(due.job.text for due in again) == ["stretch", "tea"]
    assert {due.late_s for due in again} == {PAUSE_DUE_S}
    clock.now += PAUSE_DUE_S
    assert store.take_due() == []


def test_what_the_program_knows_is_kept_also_when_it_refuses(path: Path) -> None:
    known = {**_known(path), "lost": True, "copied": [5, 7]}
    link = Link(lambda _name, _args: {"failed": "Not now.", "memory": known})
    store = JobStore(link.program, path)

    for _ in range(2):
        with pytest.raises(OperationError):
            store.look()

    assert link.calls[-1][2]["memory"] == {**known, "copied": (5, 7)}


@pytest.mark.parametrize("wrong", [None, {}, {"left": [{"id": 1}]}, {"looked_at": [5]}])
def test_an_answer_without_what_is_known_is_none(path: Path, wrong: dict[str, Any] | None) -> None:
    known = _known(path)
    memory = {**known, **wrong} if wrong else wrong
    link = Link(lambda _name, _args: {"done": SAID, "memory": memory})

    with pytest.raises(UncertainOutcomeError):
        ScheduleOps(link.program, path).add({"text": "tea", "in_minutes": 5})


@pytest.mark.parametrize("lost", LOST)
def test_that_a_damaged_file_was_set_aside_is_told_also_when_the_answer_is_lost(
    path: Path, lost: Answer
) -> None:
    clock = _Clock()
    path.write_text("{", encoding="utf-8")

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Set the file aside, as the program does before it writes a new one, and end."""
        path.rename(path.with_name("schedule.json.bad-1"))
        return lost(name, args)

    store = JobStore(Link(answer).program, path, clock, clock)
    with pytest.raises(UncertainOutcomeError):
        store.take_due()

    assert store.memory()["lost"] is True


def test_the_lock_is_waited_for_from_when_the_program_reads_the_call(path: Path) -> None:
    link = Link(lambda _name, _args: None)
    store = JobStore(link.program, path)
    now = time.clock_gettime(time.CLOCK_BOOTTIME)

    with pytest.raises(OperationError):
        store.take_due()
    with pytest.raises(OperationError):
        ScheduleOps(link.program, path).list_jobs({})

    (_name, _args, take), (_name, _args, listing) = link.calls
    assert (take["wait"], listing["wait"]) == (0.5, 5)
    # So a program that has to start first is not told that another one holds the file.
    assert take["until"] - now > 1.5
    assert listing["until"] - now > 5


@pytest.mark.parametrize("lost", LOST)
def test_a_job_whose_beginning_nobody_heard_of_is_noted_later(path: Path, lost: Answer) -> None:
    clock = _Clock()
    job = Job(1, "do", "pay", "none", "", (), 0, clock.now)
    store = JobStore(Link(lost).program, path, clock, clock)

    with pytest.raises(UncertainOutcomeError):
        store.begin(job)

    assert store.memory()["unnoted"] == [asdict(job)]


def test_the_voice_waits_for_a_busy_file_once_and_then_leaves_it(path: Path) -> None:
    clock = _Clock()
    link = Link(lambda _name, _args: {"failed": "It is busy.", "is_busy": True})
    store = JobStore(link.program, path, clock, clock)

    with pytest.raises(BusyError):
        store.take_due()
    clock.now += PAUSE_DUE_S - 1
    assert store.take_due() == []
    assert len(link.calls) == 1
    clock.now += 1
    with pytest.raises(BusyError):
        store.take_due()
    assert store.memory()["unheard"] is False


def test_a_reminder_that_hangs_ends_no_other_work(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[ToolProgram] = []
    ask = ToolProgram.call

    def call(self: ToolProgram, name: str, args: dict[str, Any], **more: Any) -> object:  # ruff: ignore[any-type] - as `ToolProgram.call`
        given.append(self)
        return ask(self, name, args, **more)

    monkeypatch.setattr(ToolProgram, "call", call)
    tools = ToolsConfig(program="/nonexistent/jarvis-tools")
    with pytest.raises(OperationError):
        job_store(tools, path).take_due()
    with pytest.raises(OperationError):
        schedule_ops(tools, path, twelve_hour=True, voice_running=lambda: True).list_jobs({})

    others = toolprogram.shared(toolprogram.chosen(tools))  # a download, a page, a song
    assert given
    assert others not in given
