"""The Rust program `jarvis-web`, which serves Jarvis Web: where it is (ADR 0070)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis import contract
from jarvis_host import hostprogram

if TYPE_CHECKING:
    from jarvis.config_webchat import WebchatConfig

NAME: Final = "jarvis-web"
# Both ends must speak the same one: raise it in contracts/doctor.json with `PROTOCOL` in
# host-rs/web/src/link.rs.
PROTOCOL: Final[int] = contract.doctor()["programs"][NAME]
BUILT = hostprogram.BUILT / NAME


def program(settings: WebchatConfig) -> Path:
    """Return the program to start: the one named in the settings, or the checkout's own build."""
    return Path(settings.program).expanduser() if settings.program else BUILT


def problem(path: Path) -> str:
    """Return why the program at `path` cannot be used, or "" when it can."""
    return hostprogram.problem(path, NAME, PROTOCOL)
