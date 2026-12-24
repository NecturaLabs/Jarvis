"""What is kept of Python's `jarvisctl` is of tests that are still there, and as it was said."""

import json
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from recorded_answers import FOLDER, Recorded

if TYPE_CHECKING:
    from pathlib import Path

FILES = sorted(FOLDER.glob("*.json"))


@pytest.fixture
def recorded(tmp_path: Path) -> Recorded:
    return Recorded(tmp_path / "answers.json", "test_it")


@pytest.mark.parametrize("file", FILES, ids=lambda file: file.stem)
def test_every_answer_is_of_a_test(file: Path) -> None:
    tests = (FOLDER.parents[1] / f"test_{file.stem}.py").read_text(encoding="utf-8")
    there = set(re.findall(r"^def (test_\w+)\(", tests, re.MULTILINE))
    kept = json.loads(file.read_text(encoding="utf-8"))
    assert {name.partition("[")[0] for name in kept["answers"]} <= there


def test_what_differs_from_run_to_run_has_a_name(recorded: Recorded, tmp_path: Path) -> None:
    recorded.hide(tmp_path, "tmp")
    recorded.hide(tmp_path / "home", "home")
    now = datetime.now(UTC)
    told = f"{tmp_path}/a, {tmp_path}/home/b at {now.isoformat()}, http://127.0.0.1:45678/v1"

    assert recorded.plain(told) == "{tmp}/a, {home}/b at {today}, http://127.0.0.1:{port}/v1"
    assert recorded.plain({"port": 45678, "size": 45678}) == {"port": "{port}", "size": 45678}
    assert recorded.plain("port = 8080, 2026-02-20") == "port = 8080, 2026-02-20"

    recorded.days[7] = "in a week"
    later = now + timedelta(days=7)
    assert recorded.plain(f"{later:%Y-%m-%d %H:%M}") == "{in a week}"


def test_another_answer_or_one_that_was_not_asked_for_fails(
    recorded: Recorded, monkeypatch: pytest.MonkeyPatch
) -> None:
    long = "a line\n" * 40
    answers = [(0, long, {"held": [long, long]}), ["two"]]
    monkeypatch.setattr("recorded_answers.WRITES", "python")
    for answer in answers:
        recorded.same(answer, lambda answer=answer: answer)
    recorded.ended()
    assert recorded.file.read_text(encoding="utf-8").count("a line") == 40  # it is written once

    monkeypatch.setattr("recorded_answers.WRITES", "")
    again = Recorded(recorded.file, "test_it")
    again.same(answers[0], pytest.fail)
    with pytest.raises(AssertionError, match="asked for 1 of the 2"):
        again.ended()
    with pytest.raises(AssertionError, match="three"):
        again.same(["three"], pytest.fail)
    with pytest.raises(AssertionError, match="nothing is kept for answer 2"):
        again.same(["three"], pytest.fail)
