"""The diagnostic logs as a test reads them, without the program that shows them to the user."""

import json
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path


def read(root: Path) -> list[dict[str, Any]]:
    """Return every record in the folders of days under `root`, the oldest first."""
    lines = [
        line
        for file in sorted(root.glob("*/*.jsonl"))
        for line in file.read_text(encoding="utf-8").splitlines(keepends=True)
    ]
    # One without its end is still being written.
    records = [json.loads(line) for line in lines if line.endswith("\n")]
    return sorted(records, key=lambda record: datetime.fromisoformat(record["ts"]))
