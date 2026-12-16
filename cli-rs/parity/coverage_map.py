"""Check the gap index and its literal Rust test references without building either client."""

from __future__ import annotations

import re
import sys
from collections import Counter
from functools import cache
from typing import TYPE_CHECKING

from .inventory import HERE, rows

if TYPE_CHECKING:
    from pathlib import Path

_COLUMNS = 5

_EVIDENCE = {"Missing", "Component", "Process", "Process + Replay", "Conflict"}
_TEST = re.compile(r"^\s*#\[test\]\s*(?:#\[.*?\]\s*)*fn (\w+)\(", re.MULTILINE)


@cache
def _tests(path: Path) -> set[str]:
    return set(_TEST.findall(path.read_text(encoding="utf-8"))) if path.is_file() else set()


def _valid(ref: str) -> bool:
    match = re.fullmatch(r"`cli-rs/([\w/]+\.rs)#(\w+)`", ref)
    if not match:
        return False
    path = (HERE.parent / match[1]).resolve()
    return path.is_relative_to(HERE.parent) and match[2] in _tests(path)


def main() -> int:
    """Validate the index and count evidence categories."""
    matrix = rows((HERE / "MATRIX.md").read_text(encoding="utf-8"))
    remaining = {row.case for row in matrix if row.case.startswith("gap.")}
    counts: Counter[str] = Counter()
    errors = []
    for number, line in enumerate(
        (HERE / "COVERAGE.md").read_text(encoding="utf-8").splitlines(), 1
    ):
        if not line.startswith("|") or line.startswith(("| Case |", "|---")):
            continue
        cells = [cell.strip() for cell in line.split("|")[1:-1]]
        if len(cells) != _COLUMNS or not all(cells):
            errors.append(f"line {number}: malformed coverage row")
            continue
        case, kind, refs, _, _ = cells
        if case not in remaining:
            errors.append(f"{case}: unexpected or repeated case")
        remaining.discard(case)
        if kind not in _EVIDENCE or (kind == "Missing") != (refs == "—"):
            errors.append(f"{case}: inconsistent evidence category")
        if refs != "—":
            errors.extend(f"{case}: invalid test {ref}" for ref in refs.split() if not _valid(ref))
        counts[kind] += 1
    errors.extend(f"{case}: missing coverage row" for case in sorted(remaining))
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    print(f"{counts.total()} cases indexed", dict(sorted(counts.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
