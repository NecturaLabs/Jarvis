"""When reminders are due and how that is said, for the cases that the Rust crate is held to as well
(`contracts/cases/schedule.json`, `host-rs/schedule/tests/cases.rs`)."""

import json
import time
from dataclasses import asdict, replace
from datetime import datetime
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import pytest
from schedule_story import tell

from jarvis import contract
from jarvis.operations import ArgumentError
from jarvis_host.schedule import (
    Due,
    Job,
    earliest,
    following,
    missed_words,
    plan,
    reminder_words,
    scheduled_request,
    spoken_when,
    unsure_words,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

CASES: Final[dict[str, Any]] = json.loads(
    (Path(__file__).parents[1] / "contracts/cases/schedule.json").read_text()
)
TEA: Final = Job(7, "remind", "tea", "none", "", (), 0, 0.0)


@pytest.fixture
def zone(monkeypatch: pytest.MonkeyPatch, case: dict[str, Any]) -> Iterator[None]:
    """Run in the time zone of the case."""
    monkeypatch.setenv("TZ", case["zone"])
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _named(case: dict[str, Any]) -> str:
    return json.dumps([case.get("now", case.get("after")), case.get("args", case.get("job"))])


def _epoch(moment: str) -> float:
    return datetime.fromisoformat(moment).timestamp()


def _job(fields: dict[str, Any]) -> Job:
    changed: dict[str, Any] = {**fields, "days": tuple(fields.get("days", ()))}
    return replace(TEA, **changed)


@pytest.mark.usefixtures("zone")
@pytest.mark.parametrize("case", CASES["planned"], ids=_named)
def test_a_job_is_planned_as_asked(case: dict[str, Any]) -> None:
    now = _epoch(case["now"])
    if "wrong" in case:
        with pytest.raises(ArgumentError) as wrong:
            plan(case["args"], now, 7)
        words = contract.SCHEDULE["wrong"][case["wrong"]]
        args = case["args"]
        assert str(wrong.value) == words.format(repeat=args.get("repeat"), at=args.get("at"))
        return
    job = plan(case["args"], now, 7)
    repeat = case["args"].get("repeat", "none")
    fields = {"repeat": repeat, "next": _epoch(case["next"]), **case.get("job", {})}
    assert asdict(job) == asdict(_job(fields))
    assert spoken_when(job, now, twelve_hour=True) == case["said"]


@pytest.mark.usefixtures("zone")
@pytest.mark.parametrize("case", CASES["following"], ids=_named)
def test_a_job_is_due_again(case: dict[str, Any]) -> None:
    job = _job({**case["job"], "next": _epoch(case["job"]["next"])})
    expected = None if case["next"] is None else _epoch(case["next"])
    assert following(job, _epoch(case["after"])) == expected


@pytest.mark.usefixtures("zone")
@pytest.mark.parametrize("case", CASES["earliest"], ids=_named)
def test_a_job_comes_sooner_than_a_wrong_clock_said(case: dict[str, Any]) -> None:
    job = _job({**case["job"], "next": _epoch(case["job"]["next"])})
    assert earliest(job, _epoch(case["after"])) == _epoch(case["next"])


@pytest.mark.usefixtures("zone")
@pytest.mark.parametrize("case", CASES["said"], ids=_named)
def test_a_time_is_said(case: dict[str, Any]) -> None:
    job = _job({**case["job"], "next": _epoch(case["job"]["next"])})
    now = _epoch(case["now"])
    assert [spoken_when(job, now, twelve_hour=clock) for clock in (True, False)] == case["said"]


@pytest.mark.parametrize("case", CASES["late"], ids=json.dumps)
def test_a_job_that_came_late(case: dict[str, Any]) -> None:
    due = Due(replace(TEA, action=case["action"], repeat=case["repeat"]), case["late_s"])
    assert due.missed is case["missed"]
    assert reminder_words(due) == case["reminder"]


def test_the_words_around_a_request() -> None:
    words = CASES["words"]
    job = replace(TEA, action="do", text=words["text"])
    assert missed_words(job) == words["missed"]
    assert unsure_words(job) == words["unsure"]
    assert unsure_words(replace(job, action="remind")) == words["unsure_reminder"]
    assert scheduled_request(job) == words["request"]


@pytest.mark.usefixtures("zone")
@pytest.mark.parametrize(
    "case",
    [{"zone": "Europe/London", **story} for story in CASES["stories"]],
    ids=itemgetter("about"),
)
def test_a_story_goes_as_told(tmp_path: Path, case: dict[str, Any]) -> None:
    told = tell(case["steps"], tmp_path / "state" / "schedule.json")

    for step, came in zip(case["steps"], told, strict=True):
        assert came == {name: value for name, value in step.items() if name in came}, step["at"]
        assert ("failed" in came) == ("failed" in step)
