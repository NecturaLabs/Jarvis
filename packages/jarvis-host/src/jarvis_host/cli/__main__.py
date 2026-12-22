"""`python -m jarvis_host.cli`: how `jarvisctl` starts Python's commands."""

import contextlib
import sys
from pathlib import Path

from jarvis_host.cli.start import main


def _take_the_commands_name() -> None:
    """Be `jarvisctl` in a list of programs, not one more `python` that someone may stop."""
    with contextlib.suppress(OSError):
        Path("/proc/self/comm").write_text("jarvisctl", encoding="ascii")


if __name__ == "__main__":
    _take_the_commands_name()
    sys.exit(main())
