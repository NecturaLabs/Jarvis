"""Coding mode's project line: the CI state of the newest commit and the tests counted."""

import subprocess
from typing import TYPE_CHECKING

import pytest

from jarvis.chat.project import ci_state, count_tests, project, repository

if TYPE_CHECKING:
    from pathlib import Path


pytestmark = pytest.mark.usefixtures("git")  # a real repository is built and read


@pytest.mark.parametrize(
    ("runs", "state"),
    [
        ([], ""),
        ("not a list", ""),
        ([{"headSha": "a", "status": "completed", "conclusion": "success"}], "pass"),
        (
            [
                {"headSha": "a", "status": "completed", "conclusion": "success"},
                {"headSha": "a", "status": "completed", "conclusion": "failure"},
                {"headSha": "b", "status": "completed", "conclusion": "success"},
            ],
            "fail",
        ),
        ([{"headSha": "a", "status": "in_progress", "conclusion": None}], "running"),
        ([{"headSha": "a", "status": "completed", "conclusion": "skipped"}], ""),
    ],
)
def test_the_ci_state_is_the_newest_commits(runs: object, state: str) -> None:
    assert ci_state(runs) == state


def _git(folder: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True)


def test_tests_are_counted_by_their_declarations_in_tracked_files(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "test_a.py").write_text(
        "def test_one():\n    pass\n\nasync def test_two():\n    pass\n"
    )
    (tmp_path / "b.test.ts").write_text("it('works', () => {})\ntest.skip('later', () => {})\n")
    (tmp_path / "untracked_test.py").write_text("def test_not_counted():\n    pass\n")
    _git(tmp_path, "add", "test_a.py", "b.test.ts")

    assert count_tests(tmp_path) == 4
    assert repository(tmp_path / ".") == tmp_path.resolve()


def test_a_folder_outside_a_repository_has_no_project(tmp_path: Path) -> None:
    assert project(tmp_path) is None
