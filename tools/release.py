#!/usr/bin/env python3
# SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Prepares a release: the version, the dated changelog section and the release notes.

Usage: uv run python tools/release.py VERSION [--date YYYY-MM-DD] [--dry-run] [--root DIR]

VERSION is the new `MAJOR.MINOR.PATCH`, above the one in `pyproject.toml` (the first release, with
no dated section in the changelog yet, may be the version already there). The script
  1. sets that version in `pyproject.toml` and in the `jarvis` entry of `uv.lock`,
  2. moves the `## [Unreleased]` section of `CHANGELOG.md` into `## [VERSION] - DATE`, merging
     headings of one type (every `### Added` into one, and so on) and ordering them as Keep a
     Changelog lists them, and updates the link references at the foot of the file,
  3. prints the release notes (the new section without its heading) on stdout, and the git
     commands that finish the release on stderr.
It never commits, tags or pushes: the commands it prints are the owner's to run, on `main`, when the
owner asks for a release. With `--dry-run` it writes nothing. Exit 0 on success, 1 when it refuses
(a version that is not above the current one, an empty Unreleased section, a section already there),
2 on a usage error. Standard library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT: Final = Path(__file__).resolve().parent.parent
# The order Keep a Changelog lists the types in; any other heading follows, in first-seen order.
TYPES: Final = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security")
DEFAULT_BRANCH: Final = "dev"

_VERSION: Final = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_PROJECT_VERSION: Final = re.compile(r'(?m)^version = "([^"]*)"$')
_LOCK_VERSION: Final = re.compile(
    r'(\[\[package\]\]\nname = "(?:jarvis|jarvis-host|jarvis-workspace)"\nversion = ")([^"]*)(")'
)
WORKSPACE_PYPROJECTS: Final = (
    Path("packages/jarvis/pyproject.toml"),
    Path("packages/jarvis-host/pyproject.toml"),
)
_UNRELEASED: Final = "## [Unreleased]"
_LINK: Final = re.compile(r"^\[[^\]]+\]: ")
_RELEASED: Final = re.compile(r"^## \[(\d+\.\d+\.\d+)\]")
_REPOSITORY: Final = re.compile(
    r"^\[Unreleased\]: (https://github\.com/[^/]+/[^/]+)/", re.MULTILINE
)


class ReleaseError(Exception):
    """A release that cannot be prepared, with what to change."""


def parse_version(text: str) -> tuple[int, int, int]:
    """`1.2.3` as numbers.

    Raises:
        ReleaseError: the text is not `MAJOR.MINOR.PATCH`.
    """
    match = _VERSION.fullmatch(text)
    if match is None:
        msg = f"{text!r} is not a version of the form MAJOR.MINOR.PATCH"
        raise ReleaseError(msg)
    return int(match[1]), int(match[2]), int(match[3])


def current_version(pyproject: str) -> str:
    """The `[project]` version of a `pyproject.toml`.

    Raises:
        ReleaseError: the file has no `version = "..."` line.
    """
    match = _PROJECT_VERSION.search(pyproject)
    if match is None:
        msg = 'pyproject.toml has no `version = "..."` line'
        raise ReleaseError(msg)
    return match[1]


def bump_pyproject(pyproject: str, version: str) -> str:
    """`pyproject.toml` with its project version replaced."""
    return _PROJECT_VERSION.sub(f'version = "{version}"', pyproject, count=1)


def bump_lock(lock: str, version: str) -> str:
    """`uv.lock` with the version of the workspace packages replaced.

    Raises:
        ReleaseError: the lock holds no `jarvis` package.
    """
    bumped, count = _LOCK_VERSION.subn(rf"\g<1>{version}\g<3>", lock)
    if count == 0:
        msg = "uv.lock has no `jarvis` package entry"
        raise ReleaseError(msg)
    return bumped


def merge_types(lines: Sequence[str]) -> str:
    """The body of a changelog section with one `###` heading per type.

    Text before the first heading stays first. Entries keep their wording and their order within a
    type, the second `### Added` following the first.
    """
    preamble: list[str] = []
    bodies: dict[str, list[str]] = {}
    current = preamble
    for line in lines:
        if line.startswith("### "):
            current = bodies.setdefault(line[4:].strip(), [])
        else:
            current.append(line)
    order = [t for t in TYPES if t in bodies] + [t for t in bodies if t not in TYPES]
    parts = ["\n".join(preamble).strip("\n")] if "".join(preamble).strip() else []
    parts.extend(f"### {name}\n\n" + "\n".join(bodies[name]).strip("\n") for name in order)
    return "\n\n".join(part for part in parts if part.strip())


def _unreleased_span(lines: Sequence[str]) -> tuple[int, int]:
    """The index of the `## [Unreleased]` line and of the line that ends its section.

    Raises:
        ReleaseError: there is no `## [Unreleased]` heading.
    """
    try:
        start = lines.index(_UNRELEASED)
    except ValueError:
        msg = f"CHANGELOG.md has no `{_UNRELEASED}` heading"
        raise ReleaseError(msg) from None
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i].startswith("## ") or _LINK.match(lines[i])
        ),
        len(lines),
    )
    return start, end


def cut_release(changelog: str, version: str, day: str) -> tuple[str, str]:
    """The changelog with Unreleased cut into `## [version] - day`, and that section's notes.

    Raises:
        ReleaseError: Unreleased is empty, or `version` already has a section.
    """
    lines = changelog.split("\n")
    start, end = _unreleased_span(lines)
    body = merge_types(lines[start + 1 : end])
    if not body:
        msg = "the Unreleased section of CHANGELOG.md has no entries to release"
        raise ReleaseError(msg)
    if any(line.startswith(f"## [{version}]") for line in lines):
        msg = f"CHANGELOG.md already has a section for {version}"
        raise ReleaseError(msg)
    previous = next((m[1] for line in lines[end:] if (m := _RELEASED.match(line))), None)
    section = [f"## [{version}] - {day}", "", *body.split("\n"), ""]
    cut = [*lines[: start + 1], "", *section, *lines[end:]]
    return _update_links("\n".join(cut), version, previous), body + "\n"


def _update_links(changelog: str, version: str, previous: str | None) -> str:
    """The link references at the foot of the file, for the new version and Unreleased.

    Raises:
        ReleaseError: the file has no `[Unreleased]: https://github.com/...` reference to build on.
    """
    found = _REPOSITORY.search(changelog)
    if found is None:
        msg = "CHANGELOG.md has no `[Unreleased]: https://github.com/...` link reference"
        raise ReleaseError(msg)
    repository = found[1]
    tag = (
        f"{repository}/releases/tag/v{version}"
        if previous is None
        else f"{repository}/compare/v{previous}...v{version}"
    )
    unreleased = f"[Unreleased]: {repository}/compare/v{version}...{DEFAULT_BRANCH}"
    lines = changelog.split("\n")
    here = next(i for i, line in enumerate(lines) if line.startswith("[Unreleased]: "))
    lines[here : here + 1] = [unreleased, f"[{version}]: {tag}"]
    return "\n".join(lines)


def would_do(version: str, day: str) -> str:
    """What a run without `--dry-run` would write, for a dry run to say."""
    return (
        "Dry run: nothing was written. Without --dry-run it would set the version to "
        f"{version} in pyproject.toml and uv.lock and cut the Unreleased section of CHANGELOG.md "
        f"into `## [{version}] - {day}`."
    )


def commands(version: str) -> str:
    """The commands that finish a release, for the owner to run on `main`."""
    return (
        f"Release {version} is prepared; nothing is committed, tagged or pushed. "
        "Once it is on `main`:\n"
        f'  git tag -s v{version} -m "Jarvis {version}"\n'
        f"  git push origin v{version}\n"
        f'  gh release create v{version} --title "Jarvis {version}" --notes-file <the notes above>'
    )


def release(root: Path, version: str, day: str, *, write: bool) -> str:
    """Prepare the release of `version` in the tree at `root` and return its notes.

    Raises:
        ReleaseError: the version is not above the current one, or a file cannot be updated.
    """
    new = parse_version(version)
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    old = current_version(pyproject)
    log = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    # The first release may be the version the project already has; every later one is above it.
    first = not any(_RELEASED.match(line) for line in log.split("\n"))
    if new < parse_version(old) or (new == parse_version(old) and not first):
        msg = f"{version} is not above the current version {old}"
        raise ReleaseError(msg)
    changelog, notes = cut_release(log, version, day)
    lock = bump_lock((root / "uv.lock").read_text(encoding="utf-8"), version)
    if write:
        (root / "pyproject.toml").write_text(bump_pyproject(pyproject, version), encoding="utf-8")
        for member in WORKSPACE_PYPROJECTS:
            member_path = root / member
            if member_path.is_file():
                member_text = member_path.read_text(encoding="utf-8")
                member_path.write_text(bump_pyproject(member_text, version), encoding="utf-8")
        (root / "uv.lock").write_text(lock, encoding="utf-8")
        (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    return notes


def main(argv: Sequence[str] | None = None) -> int:
    """Prepare a release from the command line; returns the exit status."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("version", help="the new version, MAJOR.MINOR.PATCH")
    parser.add_argument("--date", help="the release date, YYYY-MM-DD (default: today, UTC)")
    parser.add_argument("--dry-run", action="store_true", help="print the notes, write nothing")
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository root")
    args = parser.parse_args(argv)
    day = args.date or dt.datetime.now(dt.UTC).date().isoformat()
    try:
        dt.date.fromisoformat(day)
    except ValueError:
        parser.error(f"--date {day!r} is not YYYY-MM-DD")
    try:
        notes = release(args.root, args.version, day, write=not args.dry_run)
    except ReleaseError as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 1
    print(notes, end="")
    summary = would_do(args.version, day) if args.dry_run else commands(args.version)
    print(f"\n{summary}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
