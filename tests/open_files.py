"""How many files this process has open, for tests that something leaves none open."""

import gc
from pathlib import Path


def count() -> int:
    """Count them. What earlier tests left for Python to close is closed first."""
    gc.collect()
    return len(list(Path("/proc/self/fd").iterdir()))
