"""The project the chat was opened in, for coding mode's footer: its name, CI state and test count.

Only in coding mode, and only for a git repository the chat's working folder is in. The tests
are counted by their declarations with `git grep -c` (no runner is started), as
coding-agent status lines count them; the CI state is that of the newest commit's GitHub Actions
runs of the branch checked out, in the GitHub repository `origin` names, read with `gh run list`
when `gh` is installed. All run with fixed arguments, a timeout and no shell, off the window's
thread; anything that fails leaves its part out.
"""

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from jarvis.jsonutil import objs

TIMEOUT_S = 10.0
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


def _run(args: list[str], cwd: Path) -> str | None:
    try:
        done = subprocess.run(
            args, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT_S, check=False
        )
    except OSError, subprocess.SubprocessError:
        return None
    return done.stdout if done.returncode == 0 else None


def repository(folder: Path) -> Path | None:
    """Return the top of the git repository `folder` is in, or None."""
    git = shutil.which("git")
    out = _run([git, "rev-parse", "--show-toplevel"], folder) if git else None
    return Path(out.strip()) if out and out.strip() else None


def count_tests(root: Path) -> int:
    """Return how many test declarations the repository's tracked files hold."""
    git = shutil.which("git")
    if git is None:
        return 0
    total = 0
    for pattern, paths in TEST_PATTERNS:
        out = _run([git, "grep", "-c", "-E", pattern, "--", *paths], root) or ""
        total += sum(int(m.group(1)) for line in out.splitlines() if (m := _COUNT.search(line)))
    return total


def ci_state(runs: object) -> str:
    """Return the newest commit's CI state from `gh run list --json headSha,status,conclusion`."""
    listed = objs(runs)
    if not listed:
        return ""
    sha = listed[0].get("headSha")
    mine = [r for r in listed if r.get("headSha") == sha]
    if any(r.get("conclusion") in FAILED for r in mine):
        return "fail"
    if any(r.get("status") != "completed" for r in mine):
        return "running"
    return "pass" if any(r.get("conclusion") == "success" for r in mine) else ""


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


def _line(args: list[str], cwd: Path) -> str:
    """Return the one line a command prints, "" when it fails."""
    return (_run(args, cwd) or "").removesuffix("\n")


def ci(root: Path) -> str:
    """Return the CI state of the branch checked out, "" when `gh` cannot tell.

    "" too without `gh`, on a detached head, or when `origin` is no GitHub repository.
    """
    gh, git = shutil.which("gh"), shutil.which("git")
    if gh is None or git is None:
        return ""
    slug = github_repository(_line([git, "remote", "get-url", "origin"], root))
    branch = _line([git, "branch", "--show-current"], root)
    if not slug or not branch:
        return ""
    args = [gh, "run", "list", "-R", slug, "-b", branch, "-L", "10"]
    args += ["--json", "headSha,status,conclusion"]
    out = _run(args, root)
    try:
        return ci_state(json.loads(out)) if out else ""
    except ValueError:
        return ""


def project(folder: Path) -> Project | None:
    """Return the footer's view of the repository `folder` is in, None outside one."""
    root = repository(folder)
    if root is None:
        return None
    return Project(root.name, ci(root), count_tests(root))
