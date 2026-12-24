"""How many files this process has open, for tests that something leaves none open."""

import contextlib
import gc
from pathlib import Path


def count() -> int:
    """Count them. What earlier tests left for Python to close is closed first."""
    gc.collect()
    return len(list(Path("/proc/self/fd").iterdir()))


def within(folder: Path) -> list[str]:
    """Return which of them lie in `folder`, itself included. Nothing else that runs counts."""
    gc.collect()
    found = list[str]()
    for held in Path("/proc/self/fd").iterdir():
        with contextlib.suppress(OSError):  # closed since
            found.append(str(held.readlink()))
    return [place for place in found if Path(place).is_relative_to(folder)]
