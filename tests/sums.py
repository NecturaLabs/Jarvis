"""`calculate` with the answers of `contracts/cases/sums.json`, for tests that start no program."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import calc

if TYPE_CHECKING:
    from jarvis.config import FormatConfig
    from jarvis.operations import Operation

SUMS = {
    case["expression"]: case
    for case in json.loads(Path("contracts/cases/sums.json").read_text(encoding="utf-8"))
}


def work_out(expression: str) -> str:
    """Answer as the program does, for a shared case or two whole numbers added."""
    if added := re.fullmatch(r"(\d+) \+ (\d+)", expression):
        return str(int(added[1]) + int(added[2]))
    case = SUMS[expression]
    if case["answer"] is None:
        raise (calc.UnreadableError if case["unreadable"] else calc.CalcError)(case["why"])
    return case["answer"]


def operations(config: FormatConfig | None = None) -> list[Operation]:
    """Return `calculate`, with these answers."""
    return calc.operations(config, work_out=work_out)
