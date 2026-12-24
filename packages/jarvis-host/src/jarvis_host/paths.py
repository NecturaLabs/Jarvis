"""Where the owner's host keeps what is its own: `jarvis-host/` in place of `jarvis/`."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jarvis import paths

if TYPE_CHECKING:
    from pathlib import Path


def activate() -> None:
    """Switch the active `jarvis.paths` namespace to `jarvis-host` for this host process."""
    paths.select_app(paths.HOST_APP)


def host_state_dir() -> Path:
    """Return the host state folder (`$XDG_STATE_HOME/jarvis-host`)."""
    return paths.xdg_state_home() / paths.HOST_APP
