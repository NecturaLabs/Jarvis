"""Web profile preferences and a private Spotify authorization for each account."""

from typing import TYPE_CHECKING

from jarvis import config
from jarvis_host.webchat.profilefiles import held

if TYPE_CHECKING:
    from pathlib import Path


def settings_path(root: Path) -> Path:
    """Find a web profile's own Jarvis settings."""
    return root / "config" / "jarvis" / "config.toml"


def settings(root: Path) -> config.Config:
    """Return a web profile's own settings, the defaults when it has none.

    An `OSError` means that the file, or a folder on the way, is a link or cannot be read.
    """
    file = settings_path(root)
    try:
        with held(root, file.parent, make=False) as folder:
            return config.load(folder / file.name, links=False)
    except FileNotFoundError:
        return config.Config()
