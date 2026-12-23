"""What the Rust program `jarvis-web` is told to start `jarvis-reader` with (ADR 0087).

The process gets none of the accounts' files, no key and no token: only what is said here.
"""

from __future__ import annotations

import os
import shutil
import sys
from typing import TYPE_CHECKING, Final

from jarvis import paths
from jarvis_host import hostprogram
from jarvis_host.web import browser

if TYPE_CHECKING:
    from jarvis_host.webchat.gateway_research import ResearchGateway

COMMAND: Final = (sys.executable, "-I", "-m", "jarvis_host.reader")
# Where the browser and its own Chrome are, and how the PC writes times and words.
_KEPT: Final = ("HOME", "LANG", "PATH", "TZ", "XDG_RUNTIME_DIR")


def told(research: ResearchGateway) -> dict[str, object]:
    """Return the command, its whole environment and the first packet it is sent."""
    program = shutil.which(browser.PROGRAM) if research.browses else None
    files = paths.runtime_dir() / "browser"
    return {
        "command": COMMAND,
        "environment": {name: os.environ[name] for name in _KEPT if name in os.environ},
        "first": {
            "log_level": hostprogram.log_level(),
            "research": research.research.model_dump(mode="json"),
            "tools": research.tools.model_dump(mode="json"),
            "denied": sorted(research.denied),
            "browser": {"program": program, "files": str(files)} if program else None,
        },
    }
