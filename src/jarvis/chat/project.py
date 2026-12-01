"""The project the chat was opened in, for coding mode's footer: its name, CI state and test count.

Only in coding mode, and only for a git repository the chat's working folder is in. The tests
are counted by their declarations with `git grep -c` (no runner is started), as
coding-agent status lines count them; the CI state is that of the newest commit's GitHub Actions
runs, read with `gh run list` when `gh` is installed. Both run with fixed arguments, a timeout and
no shell, off the window's thread; anything that fails leaves its part out.
"""

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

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
_COUNT = re.compile(r":(\d+)$")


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


def ci(root: Path) -> str:
    """Return the repository's CI state, "" when `gh` is missing or cannot tell."""
    gh = shutil.which("gh")
    if gh is None:
        return ""
    args = [gh, "run", "list", "--limit", "10", "--json", "headSha,status,conclusion"]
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
