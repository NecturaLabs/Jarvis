"""Coding mode's project line: the CI state of the newest commit and the tests counted."""

import subprocess
from typing import TYPE_CHECKING

import pytest

from jarvis.chat.project import ci_state, count_tests, project, repository

if TYPE_CHECKING:
    from collections.abc import Callable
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


# A `gh` that lists every branch's runs unless asked for one, as the real one does: another
# branch's green run first, this branch's red run second. It answers only for the right repository.
GH_RUNS = r"""
repo= branch=
while [ $# -gt 0 ]; do
  case "$1" in
    -R) repo=$2; shift ;;
    -b) branch=$2; shift ;;
  esac
  shift
done
[ -z "$repo" ] || [ "$repo" = owner/repo ] || exit 1
green='{"headSha":"a","status":"completed","conclusion":"success"}'
red='{"headSha":"b","status":"completed","conclusion":"failure"}'
case "$branch" in
  topic) echo "[$red]" ;;
  *) echo "[$green,$red]" ;;
esac
"""


def _checkout(folder: Path, remote: str) -> None:
    """Make `folder` a repository on the branch `topic` whose origin is `remote`."""
    _git(folder, "init", "-q", "-b", "topic")
    if remote:
        _git(folder, "remote", "add", "origin", remote)


SSH_USER = "git@"  # apart: a whole SSH address reads as someone's e-mail (tools/check_private.py)


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/owner/repo.git",
        "https://github.com/owner/repo",
        f"{SSH_USER}github.com:owner/repo.git",
        f"ssh://{SSH_USER}github.com/owner/repo.git",
        f"ssh://{SSH_USER}ssh.github.com:443/owner/repo.git",
    ],
)
def test_the_ci_state_is_the_open_branchs_own(
    tmp_path: Path, stub_program: Callable[..., Path], remote: str
) -> None:
    """Regression: the newest run of any branch was reported as this one's."""
    stub_program("gh", script=GH_RUNS)
    _checkout(tmp_path, remote)

    found = project(tmp_path)

    assert found is not None
    assert found.ci == "fail"


@pytest.mark.parametrize(
    "remote",
    [
        "",
        "https://example.org/owner/repo.git",
        "git@github.com.example.org:owner/repo.git",
        "/srv/git/repo.git",
        "https://github.com/owner",
        "https://github.com/owner/repo/extra",
    ],
)
def test_no_github_remote_means_no_ci_part(
    tmp_path: Path, stub_program: Callable[..., Path], remote: str
) -> None:
    stub_program("gh", script=GH_RUNS)
    _checkout(tmp_path, remote)

    found = project(tmp_path)

    assert found is not None
    assert not found.ci


def test_a_detached_head_has_no_ci_part(tmp_path: Path, stub_program: Callable[..., Path]) -> None:
    stub_program("gh", script=GH_RUNS)
    _checkout(tmp_path, "https://github.com/owner/repo.git")
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    _git(tmp_path, *who, "commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "one")
    _git(tmp_path, "checkout", "-q", "--detach")

    found = project(tmp_path)

    assert found is not None
    assert not found.ci
