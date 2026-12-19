#!/usr/bin/env python3
"""Holds the security-sensitive source files to a branch-coverage floor.

Usage: uv run python tools/check_coverage.py [--data-file PATH]

Run it after `uv run coverage run -m pytest -m "not local"`, which writes the data file (`.coverage`
by default). The files are the ones `.github/CODEOWNERS` lists under `/src/jarvis/` (a folder means
every Python file in it): the policy engine and its refusals, the PC operations, the web and
Spotify tools, and the rest of the list AGENTS.md calls security-sensitive. It prints the coverage
table of just those files, then compares their combined statement and branch coverage with
`security_floor` in `[tool.jarvis.coverage]` of `pyproject.toml`.

Exits 0 when coverage is at or above the floor, 1 when it is below, 2 on a usage error: no data
file, no listed file with data, or no floor. Run in CI by `.github/workflows/ci.yml`.
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Final

import coverage

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT: Final = Path(__file__).resolve().parent.parent
CODEOWNERS: Final = ROOT / ".github" / "CODEOWNERS"
SOURCES: Final = ("/packages/jarvis/src/jarvis/", "/packages/jarvis-host/src/jarvis_host/")


def security_files(root: Path = ROOT) -> list[Path]:
    """Return the Python files `.github/CODEOWNERS` lists under `packages/`, sorted."""
    files: set[Path] = set()
    for line in (root / ".github" / "CODEOWNERS").read_text(encoding="utf-8").splitlines():
        owned = line.split("#", 1)[0].split()
        if not owned or not owned[0].startswith(SOURCES):
            continue
        path = root / owned[0].lstrip("/")
        files.update(path.rglob("*.py") if path.is_dir() else [path])
    return sorted(file for file in files if file.suffix == ".py" and file.is_file())


def floor(root: Path = ROOT) -> float:
    """Return `security_floor` from `[tool.jarvis.coverage]` in `pyproject.toml`.

    A setting that is not there is a `KeyError`, which `main` turns into a usage error.
    """
    with (root / "pyproject.toml").open("rb") as handle:
        return float(tomllib.load(handle)["tool"]["jarvis"]["coverage"]["security_floor"])


def main(argv: Sequence[str] | None = None) -> int:
    """Checks the data file against the floor; returns the exit status."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--data-file",
        default=".coverage",
        help="the file `coverage run` wrote (default: .coverage)",
    )
    args = parser.parse_args(argv)
    try:
        wanted = floor()
    except KeyError:
        parser.exit(2, "pyproject.toml has no [tool.jarvis.coverage] security_floor.\n")
    data = Path(args.data_file)
    if not data.is_file():
        parser.exit(2, f"{data} not found: run `coverage run -m pytest -m 'not local'` first.\n")
    measured = coverage.Coverage(data_file=str(data))
    measured.load()
    files = [str(file) for file in security_files()]
    if not files:
        parser.exit(2, f"{CODEOWNERS.name} lists no Python file under packages/.\n")
    total = measured.report(morfs=files, file=sys.stdout, show_missing=False)
    verdict = "meets" if total >= wanted else "is below"
    print(
        f"Branch coverage of {len(files)} security-sensitive files is {total:.2f} %, "
        f"which {verdict} the floor of {wanted:.2f} % in pyproject.toml.",
        file=sys.stdout if total >= wanted else sys.stderr,
    )
    return 0 if total >= wanted else 1


if __name__ == "__main__":
    sys.exit(main())
