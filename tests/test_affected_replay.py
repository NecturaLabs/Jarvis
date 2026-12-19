# SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""tools/affected_replay.py: past failed runs through the selector, on a throwaway repository."""

import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING

import affected_replay as replay
import pytest

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

LOG = """\
Lint\tUNKNOWN STEP\t2026-11-30T23:21:29Z FAILED tests/test_chat.py::test_a - AssertionError
Lint\tUNKNOWN STEP\t2026-11-30T23:21:29Z ERROR tests/test_acp.py::test_b - OSError
Lint\tUNKNOWN STEP\t2026-11-30T23:21:29Z FAILED tests/test_chat.py::test_c
Lint\tUNKNOWN STEP\t2026-11-30T23:21:29Z packages/jarvis/src/jarvis/chat.py:12: error: wrong type
"""


def _result(failed: set[str], selected: set[str], skipped: str = "") -> replay.Replay:
    return replay.Replay(7, "a" * 40, frozenset(failed), frozenset(selected), 3, skipped)


def test_the_failed_test_files_are_read_from_the_log() -> None:
    assert replay.failed_tests(LOG) == {"tests/test_chat.py", "tests/test_acp.py"}
    assert (
        replay.failed_tests("packages/jarvis/src/jarvis/chat.py:12: error: wrong type")
        == frozenset()
    )


def test_a_run_is_a_hit_only_when_every_failed_file_was_selected() -> None:
    assert _result({"tests/a.py"}, {"tests/a.py", "tests/b.py"}).hit
    assert not _result({"tests/a.py", "tests/c.py"}, {"tests/a.py"}).hit
    assert not _result(set(), {"tests/a.py"}).hit


def test_the_report_names_each_miss_and_gives_the_rate_of_the_counted_runs() -> None:
    text = replay.report(
        [
            _result({"tests/a.py"}, {"tests/a.py"}),
            _result({"tests/c.py"}, {"tests/a.py"}),
            _result(set(), set(), "no failed test in the log"),
        ]
    )

    assert "MISS" in text
    assert "missed tests/c.py" in text
    assert "skipped: no failed test in the log" in text
    assert text.endswith("hit rate: 1/2 = 50% (1 runs skipped)")


def test_a_report_with_no_counted_run_has_no_rate() -> None:
    assert replay.report([]).endswith("hit rate: none (0 runs skipped)")


@dataclass
class Repo:
    path: Path

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            cwd=self.path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def commit(self, files: dict[str, str]) -> str:
        for name, text in files.items():
            (self.path / name).parent.mkdir(parents=True, exist_ok=True)
            (self.path / name).write_text(text, encoding="utf-8")
        self.git("add", "--", *files)
        self.git("commit", "-q", "-m", "change")
        return self.git("rev-parse", "HEAD").strip()


@pytest.fixture
def repo(
    tmp_path: Path, host_program: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> Repo:
    """A repository on `dev` with two modules, `origin/dev` at the first commit."""
    host_program("git")  # builds a real repository to read a diff and an archive from
    made = Repo(tmp_path / "repo")
    made.path.mkdir()
    made.git("init", "-q", "-b", "dev")
    made.commit(
        {
            "packages/jarvis/src/jarvis/a.py": "",
            "packages/jarvis/src/jarvis/b.py": "import jarvis.a\n",
        }
    )
    made.git("update-ref", "refs/remotes/origin/dev", "HEAD")
    monkeypatch.chdir(made.path)
    return made


def test_a_topic_commit_is_diffed_against_its_merge_base_with_the_base(repo: Repo) -> None:
    repo.git("switch", "-q", "-c", "topic")
    repo.commit({"packages/jarvis/src/jarvis/a.py": "x = 1\n"})
    sha = repo.commit({"tests/test_b.py": "import jarvis.b\n"})

    assert replay.changed_paths(sha, "origin/dev") == [
        "packages/jarvis/src/jarvis/a.py",
        "tests/test_b.py",
    ]


def test_a_commit_already_on_the_base_is_diffed_against_its_parent(repo: Repo) -> None:
    sha = repo.commit({"packages/jarvis/src/jarvis/a.py": "x = 1\n"})
    repo.git("update-ref", "refs/remotes/origin/dev", sha)

    assert replay.changed_paths(sha, "origin/dev") == ["packages/jarvis/src/jarvis/a.py"]


def test_the_selector_runs_in_the_tree_of_the_commit(repo: Repo) -> None:
    sha = repo.commit({"tests/test_b.py": "import jarvis.b\n", "tests/test_c.py": "import os\n"})
    (repo.path / "tests" / "test_late.py").write_text("import jarvis.b\n", encoding="utf-8")

    assert replay.select(sha, ["packages/jarvis/src/jarvis/a.py"]) == {"tests/test_b.py"}
