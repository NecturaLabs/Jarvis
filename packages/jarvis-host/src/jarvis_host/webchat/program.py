"""The Rust program `jarvis-web`, which serves Jarvis Web: where it is, how it starts (ADR 0070)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis import contract
from jarvis_host import hostprogram

if TYPE_CHECKING:
    from collections.abc import Sequence

    from jarvis.config_webchat import WebchatConfig

NAME: Final = "jarvis-web"
# Both ends must speak the same one: raise it in contracts/doctor.json with `PROTOCOL` in
# host-rs/web/src/link.rs.
PROTOCOL: Final[int] = contract.doctor()["programs"][NAME]
BUILT = hostprogram.BUILT / NAME
# Blocks of this many bytes and more go back to the system once they are freed. Without it glibc
# raises the limit to the size of the largest call so far, up to 32 MiB (mallopt(3)). Each thread
# may then hold smaller blocks for good. `jarvis-ctl` starts it with the same.
MEMORY: Final = {"MALLOC_MMAP_THRESHOLD_": str(1024 * 1024)}


def program(settings: WebchatConfig) -> Path:
    """Return the program to start: the one named in the settings, or the checkout's own build."""
    return Path(settings.program).expanduser() if settings.program else BUILT


def problem(path: Path) -> str:
    """Return why the program at `path` cannot be used, or "" when it can."""
    return hostprogram.problem(path, NAME, PROTOCOL)


def run(path: Path, options: Sequence[str]) -> int:
    """Serve with the program at `path` until it ends, and return its exit code.

    It starts Python again behind it, for what only Python does (`__main__.py`). The program behind
    `jarvisctl` becomes `jarvis-web` instead. A file that cannot be started raises `OSError`.
    """
    return hostprogram.run([str(path), "serve", sys.executable, *options], MEMORY)
