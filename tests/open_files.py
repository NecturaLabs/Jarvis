"""What this process has open, for tests that something leaves nothing open."""

import contextlib
import gc
from pathlib import Path


def under(folder: Path) -> list[str]:
    """Those in the folder, and the folder itself. What other tests open or close does not count."""
    gc.collect()  # closes what waits for Python to close it
    top = str(folder.resolve())
    found: list[str] = []
    for one in Path("/proc/self/fd").iterdir():
        with contextlib.suppress(FileNotFoundError):  # closed since, as the one that lists them
            found.append(str(one.readlink()))
    return [name for name in found if name == top or name.startswith(f"{top}/")]
