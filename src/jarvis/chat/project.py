"""The project the chat was opened in, for coding mode's footer: its name, CI state and test count.

Only in coding mode, and only for a git repository the chat's working folder is in. The tests
are counted by their declarations with `git grep -c` (no runner is started), as
coding-agent status lines count them; the CI state is that of the newest commit's GitHub Actions
runs of the branch checked out, in the GitHub repository `origin` names, read with `gh run list`
when `gh` is installed. `ProjectLine` reads them off the window's thread, the CI state once a
minute and the tests every five. Each command has fixed arguments, no shell, no input and a
session of its own; one deadline covers a whole refresh, closing the window ends it, and anything
that fails leaves its part out.
"""

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from jarvis.jsonutil import objs

if TYPE_CHECKING:
    from collections.abc import Callable

REFRESH_S = 10.0  # one deadline for all the commands of one refresh
POLL_S = 0.1  # how soon a running command notices that the window is closing
CI_EVERY_S = 60.0
TESTS_EVERY_S = 300.0
EARLY_S = 1.0  # a timer may come this much before a part is due and still count
# Variables that would point git at another repository, and those that make git and gh ask
# nothing, tell nothing and take no lock another git command may be waiting for.
UNSET = frozenset({"GIT_DIR", "GIT_WORK_TREE"})
SET = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "GH_PROMPT_DISABLED": "1",
    "GH_NO_UPDATE_NOTIFIER": "1",
}
# Test declarations by language: (pattern for `git grep -E`, path specs).
TEST_PATTERNS = (
    (r"^\s*(async\s+)?def test_", (":(glob)**/test_*.py", ":(glob)**/*_test.py")),
    (r"#\[(tokio::)?test\]", (":(glob)**/*.rs",)),
    (
        r"^\s*(it|test)(\.(only|skip|todo|each\(.*\)))?\s*\(",
        (":(glob)**/*.test.*", ":(glob)**/*.spec.*"),
    ),
    (r"^func Test[A-Z_]", (":(glob)**/*_test.go",)),
)
FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
GITHUB_HOSTS = frozenset({"github.com", "ssh.github.com"})
_COUNT = re.compile(r":(\d+)$")
_SCP = re.compile(r"(?:[^/@]+@)?([^/:]+):(.+)")  # git's short form of an SSH address
_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")  # an owner and a repository


@dataclass(frozen=True, slots=True)
class Project:
    """What the footer says of a project: its folder's name, CI state and test count.

    `ci` is "pass", "fail", "running" or "" (unknown: no `gh`, no runs, no network).
    """

    name: str
    ci: str = ""
    tests: int = 0


class Refresh:
    """One refresh's commands: they share a deadline, and none runs once `closed` is set."""

    def __init__(self, closed: threading.Event | None = None) -> None:
        """Start the refresh's time."""
        super().__init__()
        self._closed = closed or threading.Event()
        self._ends = time.monotonic() + REFRESH_S

    def cut(self) -> bool:
        """Whether the window closed or the time ran out: what was read may be only a part."""
        return self._closed.is_set() or time.monotonic() >= self._ends

    def run(self, args: list[str], cwd: Path) -> str | None:
        """Return what a command prints; None when it fails, is cut short or may not start.

        A command cut short is ended with every process it started (its process group).
        """
        if self.cut():
            return None
        environment = {k: v for k, v in os.environ.items() if k not in UNSET} | SET
        try:
            child = subprocess.Popen(
                args,
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            return None
        with child:
            while not self.cut():
                try:
                    printed = child.communicate(timeout=POLL_S)[0]
                except subprocess.TimeoutExpired:
                    continue
                return os.fsdecode(printed) if child.returncode == 0 else None
            with contextlib.suppress(ProcessLookupError):  # it ended just now
                os.killpg(child.pid, signal.SIGKILL)
        return None


def _line(args: list[str], cwd: Path, refresh: Refresh) -> str:
    """Return the one line a command prints, "" when it fails. Spaces in it are its own."""
    return (refresh.run(args, cwd) or "").removesuffix("\n")


def repository(folder: Path, refresh: Refresh | None = None) -> Path | None:
    """Return the top of the git repository `folder` is in, or None."""
    git = shutil.which("git")
    if git is None:
        return None
    top = _line([git, "rev-parse", "--show-toplevel"], folder, refresh or Refresh())
    return Path(top) if top else None


def count_tests(root: Path, refresh: Refresh | None = None) -> int:
    """Return how many test declarations the repository's tracked text files hold."""
    git = shutil.which("git")
    if git is None:
        return 0
    refresh = refresh or Refresh()
    total = 0
    for pattern, paths in TEST_PATTERNS:
        # The repository's config may name a command for git to run as it looks for changed
        # files (`core.fsmonitor`): never run it. `-I` leaves binary files out.
        args = [git, "-c", "core.fsmonitor=false", "grep", "-I", "-c", "-E", pattern, "--", *paths]
        out = refresh.run(args, root) or ""
        total += sum(int(m.group(1)) for line in out.splitlines() if (m := _COUNT.search(line)))
    return total


def _word(value: object) -> str:
    return value if isinstance(value, str) else ""


def ci_state(runs: object) -> str:
    """Return the newest commit's CI state from `gh run list --json headSha,status,conclusion`.

    "" when it cannot be told, so for values of any other shape than gh's.
    """
    listed = objs(runs)
    sha = _word(listed[0].get("headSha")) if listed else ""
    if not sha:
        return ""
    mine = [r for r in listed if r.get("headSha") == sha]
    if any(_word(r.get("conclusion")) in FAILED for r in mine):
        return "fail"
    statuses = [_word(r.get("status")) for r in mine]
    if any(status and status != "completed" for status in statuses):
        return "running"
    passed = all(statuses) and any(_word(r.get("conclusion")) == "success" for r in mine)
    return "pass" if passed else ""


def _address(remote: str) -> tuple[str, str]:
    """Return a remote address's host and path, in either of git's ways of writing it."""
    if "://" in remote:
        parts = urlsplit(remote)  # ValueError on a host that cannot be one
        return parts.hostname or "", parts.path
    short = _SCP.fullmatch(remote)
    return (short.group(1).lower(), short.group(2)) if short else ("", "")


def github_repository(remote: str) -> str:
    """Return the `owner/name` of a remote address on GitHub, "" for any other."""
    try:
        host, path = _address(remote)
    except ValueError:
        return ""
    slug = path.strip("/").removesuffix(".git")
    return slug if host in GITHUB_HOSTS and _SLUG.fullmatch(slug) else ""


def ci_branch(root: Path, refresh: Refresh) -> tuple[str, str] | None:
    """Return the GitHub repository and the branch whose CI is asked for, None when there is none.

    None on a detached head, or when `origin` is no GitHub repository.
    """
    git = shutil.which("git")
    if git is None:
        return None
    slug = github_repository(_line([git, "remote", "get-url", "origin"], root, refresh))
    branch = _line([git, "branch", "--show-current"], root, refresh)
    return (slug, branch) if slug and branch else None


def ci(root: Path, slug: str, branch: str, refresh: Refresh) -> str:
    """Return the CI state of `branch` of the repository, "" when `gh` cannot tell."""
    gh = shutil.which("gh")
    if gh is None:
        return ""
    args = [
        gh,
        "run",
        "list",
        "-R",
        slug,
        "-b",
        branch,
        "-L",
        "10",
        "--json",
        "headSha,status,conclusion",
    ]
    out = refresh.run(args, root)
    try:
        return ci_state(json.loads(out)) if out else ""
    except ValueError, RecursionError:  # not JSON, or nested past reading
        return ""


@dataclass(slots=True)
class _Kept[Value]:
    """One part of the line, read again every `every_s` seconds, and at once for another subject."""

    every_s: float
    empty: Value
    value: Value
    of: object = None
    read_at: float | None = None

    def read(self, of: object, now: float, refresh: Refresh, again: Callable[[], Value]) -> Value:
        """Return the part for `of` at `now`, reading it with `again` when it is due."""
        if of != self.of:
            self.value, self.of, self.read_at = self.empty, of, None
        if self.read_at is None or now - self.read_at >= self.every_s - EARLY_S:
            value = again()
            if not refresh.cut():  # a cut read may be only a part of it: read it again next time
                self.value, self.read_at = value, now
        return self.value


class ProjectLine:
    """Coding mode's project line for one chat window, which reads it off its own thread."""

    def __init__(self, folder: Path, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Say what the repository `folder` is in; `clock` tells when a part is due again."""
        super().__init__()
        self._folder = folder
        self._clock = clock
        self._closed = threading.Event()
        self._one = threading.Lock()  # one refresh at a time
        self._tests = _Kept(TESTS_EVERY_S, 0, 0)
        self._ci = _Kept(CI_EVERY_S, "", "")

    def close(self) -> None:
        """Start no more commands and end the one that runs: the window is closing."""
        self._closed.set()

    def read(self) -> Project | None:
        """Return the line, None outside a repository or once closed."""
        with self._one:
            refresh = Refresh(self._closed)
            now = self._clock()
            root = repository(self._folder, refresh)
            if root is None:
                return None
            tests = self._tests.read(root, now, refresh, lambda: count_tests(root, refresh))
            asked = ci_branch(root, refresh)
            state = ""
            if asked is not None:
                state = self._ci.read(
                    (root, *asked), now, refresh, lambda: ci(root, *asked, refresh)
                )
            name = "".join(c if c.isprintable() else "?" for c in root.name)
            return Project(name, state, tests)
