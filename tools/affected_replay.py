#!/usr/bin/env python3
# SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Replay the diffs of past failed CI runs through the affected-test selector.

Usage: uv run python tools/affected_replay.py [--runs N] [--base REF] [--workflow NAME]

For each of the last N failed runs of a workflow (`gh run list`), reads the test files its log names
as failed (`gh run view --log-failed`), takes the diff of the run's commit against its merge-base
with BASE, selects tests for that diff in the commit's own tree with `tools/affected_tests.py`, and
reports whether every failed test file was selected. A run whose log names no failed test (a lint
or type failure) counts in none of the rates. Needs `gh`, signed in, and the commits fetched (a
missing one is fetched from `origin`). Changes nothing in the working tree.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

SELECTOR = Path(__file__).resolve().with_name("affected_tests.py")
FAILED_TEST = re.compile(r"\b(?:FAILED|ERROR) (tests/\w+\.py)")


@dataclass(frozen=True)
class Replay:
    """What the selector did for one failed run."""

    run: int
    sha: str
    failed: frozenset[str]
    selected: frozenset[str]
    changed: int
    skipped: str = ""

    @property
    def hit(self) -> bool:
        """Whether every failed test file was selected."""
        return bool(self.failed) and self.failed <= self.selected


def _run(args: Sequence[str], *, cwd: Path | None = None) -> str:
    """Return the standard output of a command, with no inherited `GIT_*` setting."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(args, cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


def failed_tests(log: str) -> frozenset[str]:
    """Return the test files a CI log reports as failed or errored."""
    return frozenset(FAILED_TEST.findall(log))


def _has_commit(sha: str) -> bool:
    found = subprocess.run(
        ["git", "cat-file", "-e", f"{sha}^{{commit}}"], check=False, capture_output=True
    )
    return found.returncode == 0


def changed_paths(sha: str, base: str) -> list[str]:
    """Return the files the commit changed against its merge-base with `base`.

    A commit already on `base` has itself as the merge-base, so its own change is its diff against
    its first parent.
    """
    start = _run(["git", "merge-base", sha, base]).strip()
    if start == sha:
        start = f"{sha}^"
    names = _run(["git", "diff", "--name-only", "-z", "--diff-filter=ACMR", start, sha])
    return [name for name in names.split("\0") if name]


def _extract(sha: str, into: Path) -> None:
    """Write the commit's tree under `into`."""
    archive = subprocess.run(
        ["git", "archive", "--format=tar", sha],
        check=True,
        capture_output=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")


def select(sha: str, paths: Sequence[str]) -> frozenset[str]:
    """Return the test files the selector picks for `paths` in the tree of commit `sha`."""
    with tempfile.TemporaryDirectory(prefix="affected-replay-") as folder:
        tree = Path(folder)
        _extract(sha, tree)
        output = _run([sys.executable, str(SELECTOR), "--null", *paths], cwd=tree)
    return frozenset(name for name in output.split("\0") if name)


def replay(run: int, sha: str, base: str) -> Replay:
    """Replay one failed run."""
    failed = failed_tests(_run(["gh", "run", "view", str(run), "--log-failed"]))
    if not failed:
        return Replay(run, sha, failed, frozenset(), 0, "no failed test in the log")
    if (
        not _has_commit(sha)
        and subprocess.run(
            ["git", "fetch", "--quiet", "origin", sha], check=False, capture_output=True
        ).returncode
    ):
        return Replay(run, sha, failed, frozenset(), 0, "commit not available")
    paths = changed_paths(sha, base)
    return Replay(run, sha, failed, select(sha, paths), len(paths))


def report(results: Sequence[Replay]) -> str:
    """Return one line per run and the hit rate."""
    lines: list[str] = []
    for result in results:
        if result.skipped:
            lines.append(f"{result.run} {result.sha[:9]} skipped: {result.skipped}")
            continue
        status = "hit " if result.hit else "MISS"
        missed = ", ".join(sorted(result.failed - result.selected))
        lines.append(
            f"{result.run} {result.sha[:9]} {status} {len(result.selected)} chosen "
            f"for {result.changed} changed" + (f"; missed {missed}" if missed else "")
        )
    counted = [result for result in results if not result.skipped]
    hits = sum(result.hit for result in counted)
    rate = f"{hits}/{len(counted)} = {100 * hits / len(counted):.0f}%" if counted else "none"
    lines.append(f"hit rate: {rate} ({len(results) - len(counted)} runs skipped)")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> None:
    """Replay the last failed runs and print the report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=30, help="how many failed runs (default 30)")
    parser.add_argument("--base", default="origin/dev", help="the branch a diff is taken against")
    parser.add_argument("--workflow", default="CI", help="the workflow whose failures to replay")
    args = parser.parse_args(argv)

    listing = _run(
        [
            "gh", "run", "list", "--workflow", args.workflow, "--status", "failure",
            "--limit", str(args.runs), "--json", "databaseId,headSha",
        ]
    )  # fmt: skip
    runs = json.loads(listing)
    print(report([replay(run["databaseId"], run["headSha"], args.base) for run in runs]))


if __name__ == "__main__":
    main()
