"""Coding mode's project line: the CI state of the newest commit and the tests counted."""

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from waiting import wait_until

from jarvis.chat import project as project_module
from jarvis.chat.project import (
    TEST_PATTERNS,
    ProjectLine,
    ci_state,
    count_tests,
    repository,
)

if TYPE_CHECKING:
    from collections.abc import Callable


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


def test_the_project_line_starts_only_its_fixed_commands(
    tmp_path: Path, stub_program: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_program("gh", script=GH_RUNS)
    checkout(tmp_path, "https://github.com/owner/repo.git")
    started: list[list[str]] = []

    real = subprocess.Popen[bytes]

    def recorded(
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        stdin: int,
        stdout: int,
        stderr: int,
        start_new_session: bool,
    ) -> subprocess.Popen[bytes]:
        started.append([Path(args[0]).name, *args[1:]])
        return real(
            args,
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=start_new_session,
        )

    monkeypatch.setattr(project_module.subprocess, "Popen", recorded)

    assert ProjectLine(tmp_path).read() is not None

    grep = ["git", "-c", "core.fsmonitor=false", "grep", "-I", "-c", "-E"]
    shown = ["--json", "headSha,status,conclusion"]
    assert started == [
        ["git", "rev-parse", "--show-toplevel"],
        *([*grep, pattern, "--", *paths] for pattern, paths in TEST_PATTERNS),
        ["git", "remote", "get-url", "origin"],
        ["git", "branch", "--show-current"],
        ["gh", "run", "list", "-R", "owner/repo", "-b", "topic", "-L", "10", *shown],
    ]


def test_a_folder_outside_a_repository_has_no_project(tmp_path: Path) -> None:
    assert ProjectLine(tmp_path).read() is None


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


def checkout(folder: Path, remote: str) -> None:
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
    checkout(tmp_path, remote)

    found = ProjectLine(tmp_path).read()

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
    checkout(tmp_path, remote)

    found = ProjectLine(tmp_path).read()

    assert found is not None
    assert not found.ci


def test_a_detached_head_has_no_ci_part(tmp_path: Path, stub_program: Callable[..., Path]) -> None:
    stub_program("gh", script=GH_RUNS)
    checkout(tmp_path, "https://github.com/owner/repo.git")
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    _git(tmp_path, *who, "commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "one")
    _git(tmp_path, "checkout", "-q", "--detach")

    found = ProjectLine(tmp_path).read()

    assert found is not None
    assert not found.ci


# The commands run apart from the window and never outlive it


def _declares_tests(folder: Path, name: str = "test_a.py", count: int = 1) -> None:
    body = "".join(f"def test_{n}():\n    pass\n" for n in range(count))
    (folder / name).write_text(body)
    _git(folder, "add", name)


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def gone(pid: int) -> bool:
    return wait_until(lambda: not _alive(pid))


# A `gh` that reports what it was started with, then answers with a green run.
GH_REPORTS = r"""
{
  printf '%s\n' "GIT_DIR=${GIT_DIR-unset}" "GIT_WORK_TREE=${GIT_WORK_TREE-unset}"
  printf '%s\n' "GIT_OPTIONAL_LOCKS=${GIT_OPTIONAL_LOCKS-unset}"
  printf '%s\n' "GIT_TERMINAL_PROMPT=${GIT_TERMINAL_PROMPT-unset}"
  printf '%s\n' "GH_PROMPT_DISABLED=${GH_PROMPT_DISABLED-unset}"
  printf '%s\n' "GH_NO_UPDATE_NOTIFIER=${GH_NO_UPDATE_NOTIFIER-unset}"
  if [ /proc/self/fd/0 -ef /dev/null ]; then echo stdin=null; else echo stdin=inherited; fi
  read -r pid comm state parent group session rest < /proc/$$/stat
  if [ "$session" = "$$" ]; then echo session=own; else echo session=shared; fi
} > "$0.seen"
echo '[{"headSha":"a","status":"completed","conclusion":"success"}]'
"""


def test_a_command_gets_no_input_no_prompts_and_a_session_of_its_own(
    tmp_path: Path, stub_program: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = stub_program("gh", script=GH_REPORTS)
    checkout(tmp_path, "https://github.com/owner/repo.git")
    # As in a shell that a git hook started: they would point git at another repository.
    monkeypatch.setenv("GIT_DIR", "/nonexistent/repository")
    monkeypatch.setenv("GIT_WORK_TREE", "/nonexistent")
    reading, writing = os.pipe()
    before = os.dup(0)
    os.dup2(reading, 0)
    try:
        found = ProjectLine(tmp_path).read()
    finally:
        os.dup2(before, 0)
        for descriptor in (before, reading, writing):
            os.close(descriptor)

    assert found is not None
    assert (found.name, found.ci) == (tmp_path.name, "pass")
    assert Path(f"{gh}.seen").read_text(encoding="utf-8").split() == [
        "GIT_DIR=unset",
        "GIT_WORK_TREE=unset",
        "GIT_OPTIONAL_LOCKS=0",
        "GIT_TERMINAL_PROMPT=0",
        "GH_PROMPT_DISABLED=1",
        "GH_NO_UPDATE_NOTIFIER=1",
        "stdin=null",
        "session=own",
    ]


# A `gh` that waits on a child of its own, as one does on a credential helper or a pager.
GH_HANGS = 'sleep 30 &\necho $! > "$0.child"\nwait'


def test_a_refresh_has_one_deadline_and_ends_the_whole_group(
    tmp_path: Path, stub_program: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(project_module, "REFRESH_S", 0.5, raising=False)
    gh = stub_program("gh", script=GH_HANGS)
    checkout(tmp_path, "https://github.com/owner/repo.git")
    _declares_tests(tmp_path)
    began = time.monotonic()

    found = ProjectLine(tmp_path).read()

    assert time.monotonic() - began < 5
    assert found is not None
    assert (found.tests, found.ci) == (1, "")  # what was read stays; the cut part is left out
    assert gone(int(Path(f"{gh}.child").read_text(encoding="utf-8")))


def test_closing_ends_the_running_command_and_starts_no_other(
    tmp_path: Path, stub_program: Callable[..., Path]
) -> None:
    gh = stub_program("gh", script=GH_HANGS)
    checkout(tmp_path, "https://github.com/owner/repo.git")
    line = ProjectLine(tmp_path)
    reader = threading.Thread(target=line.read)
    reader.start()
    child = Path(f"{gh}.child")
    wait_until(lambda: child.exists() and bool(child.read_text(encoding="utf-8").strip()))

    line.close()
    reader.join(3)

    assert not reader.is_alive()
    assert gone(int(child.read_text(encoding="utf-8")))
    child.unlink()
    assert line.read() is None
    assert not child.exists()


def test_a_binary_files_lines_are_not_counted_as_tests(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _declares_tests(tmp_path)
    (tmp_path / "test_data.py").write_bytes(b"\x00\ndef test_in_binary_data():\n")
    _git(tmp_path, "add", "test_data.py")

    assert count_tests(tmp_path) == 1


def test_a_repositorys_own_monitor_command_is_never_run(tmp_path: Path) -> None:
    """A repository's config may name a command git runs while it looks for changed files."""
    _git(tmp_path, "init", "-q")
    _declares_tests(tmp_path)
    ran = tmp_path / "ran"
    hook = tmp_path / "monitor.sh"
    hook.write_text(f'#!/bin/sh\n: > "{ran}"\n')
    hook.chmod(0o700)
    _git(tmp_path, "config", "core.fsmonitor", str(hook))

    found = ProjectLine(tmp_path).read()

    assert found is not None
    assert found.tests == 1
    assert not ran.exists()


def test_a_folder_whose_name_ends_in_a_space_keeps_it(tmp_path: Path) -> None:
    folder = tmp_path / "work "
    folder.mkdir()
    _git(folder, "init", "-q")

    assert repository(folder) == folder.resolve()


def test_a_folders_control_characters_never_reach_the_footer(tmp_path: Path) -> None:
    folder = tmp_path / "a\x1b[31mb"
    folder.mkdir()
    _git(folder, "init", "-q")

    found = ProjectLine(folder).read()

    assert found is not None
    assert found.name == "a?[31mb"


# An answer so deeply nested that reading it runs out of stack.
DEEP = '''s='['
for n in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17; do s="$s$s"; done
printf %s "$s"'''


@pytest.mark.parametrize(
    "answer",
    [
        r"printf '\377\376'",  # not text at all
        "echo '{'",  # not JSON
        "echo '{}'",  # not a list
        """echo '[{"headSha":"a","status":"completed","conclusion":["failure"]}]'""",
        """echo '[{"headSha":"a","status":3,"conclusion":null}]'""",
        """echo '[{"headSha":"a","status":{},"conclusion":"success"}]'""",
        """echo '[{"status":"completed","conclusion":"success"}]'""",
        DEEP,
        "exit 1",
    ],
    ids=["bytes", "cut", "object", "conclusion", "status", "mapping", "no-commit", "deep", "fails"],
)
def test_an_odd_answer_reads_as_unknown_and_the_rest_stays(
    tmp_path: Path, stub_program: Callable[..., Path], answer: str
) -> None:
    stub_program("gh", script=answer)
    checkout(tmp_path, "https://github.com/owner/repo.git")
    _declares_tests(tmp_path)

    found = ProjectLine(tmp_path).read()

    assert found is not None
    assert (found.name, found.ci, found.tests) == (tmp_path.name, "", 1)


def test_a_failed_run_counts_beside_an_odd_one() -> None:
    runs = [
        {"headSha": "a", "status": 3, "conclusion": ["?"]},
        {"headSha": "a", "status": "completed", "conclusion": "failure"},
    ]

    assert ci_state(runs) == "fail"


# A `gh` that notes each time it is asked.
GH_COUNTS = (
    'echo "$@" >> "$0.asked"\n'
    """echo '[{"headSha":"a","status":"completed","conclusion":"success"}]'"""
)


def test_ci_is_asked_every_minute_and_tests_counted_every_five(
    tmp_path: Path, stub_program: Callable[..., Path]
) -> None:
    gh = stub_program("gh", script=GH_COUNTS)
    checkout(tmp_path, "https://github.com/owner/repo.git")
    _declares_tests(tmp_path)
    now = [1000.0]
    line = ProjectLine(tmp_path, clock=lambda: now[0])
    asked = Path(f"{gh}.asked")

    def at(seconds: float) -> tuple[int, int]:
        """Read at `seconds` after the first read: (times asked so far, tests shown)."""
        now[0] = 1000.0 + seconds
        found = line.read()
        assert found is not None
        assert found.ci == "pass"
        return len(asked.read_text(encoding="utf-8").splitlines()), found.tests

    assert at(0) == (1, 1)
    _declares_tests(tmp_path, "test_b.py", 2)
    assert at(30) == (1, 1)
    assert at(59.9) == (2, 1)  # the window asks every 30 s, give or take its timer
    assert at(90) == (2, 1)
    assert at(299.9) == (3, 3)


def test_another_branch_is_asked_about_at_once(
    tmp_path: Path, stub_program: Callable[..., Path]
) -> None:
    stub_program("gh", script=GH_RUNS)
    checkout(tmp_path, "https://github.com/owner/repo.git")
    line = ProjectLine(tmp_path, clock=lambda: 1000.0)

    first = line.read()
    _git(tmp_path, "symbolic-ref", "HEAD", "refs/heads/other")
    second = line.read()  # at the same moment: not the minute-old answer of the branch left

    assert first is not None
    assert second is not None
    assert (first.ci, second.ci) == ("fail", "pass")
