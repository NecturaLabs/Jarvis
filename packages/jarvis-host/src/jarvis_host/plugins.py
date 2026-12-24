"""Plugins in the Claude Code marketplace format: Jarvis reads their skills and nothing else.

A marketplace is a Git repository with `.claude-plugin/marketplace.json` naming its plugins and
where each lives (a folder in the same repository, a GitHub repository or an https address). A
plugin's `skills/<name>/SKILL.md` files are the only part Jarvis uses. Its hooks, commands, agents,
MCP servers, scripts and settings are never read and never run (docs/adr/0027).

The repositories live in Jarvis's own folder, `<data_dir>/plugins/`: `marketplaces/<host--owner--
repo>/` for each marketplace and `sources/<...>/` for a plugin that lives in another repository.
Jarvis never reads any other agent's plugins or settings. `jarvisctl plugins` fetches and updates
them, and `jarvis-tools` reads them for the prompt and `read_skill` (`rustguides.py`); both are Rust
programs. Here is what the voice service keeps of them, and the repair of an update that was cut
short. Each skill is `plugin:skill`. One named under `always_on` for a channel has its text in that
channel's instructions on every request; the others are listed and read when needed. Plugin text is
the owner's choice of third-party instructions: it guides the model and never widens what an
operation may do, since every boundary is in code before an operation runs.
"""

import contextlib
import fcntl
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis import paths

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis_host.skills import Skill

PLUGINS_DIR = "plugins"


def plugins_root(data_dir: Path) -> Path:
    """Return the folder Jarvis keeps its plugins in."""
    return data_dir / PLUGINS_DIR


@dataclass(frozen=True, slots=True)
class Loaded:
    """The plugin skills read, why anything was left out, and what each channel has always on."""

    skills: tuple[Skill, ...] = ()
    notes: tuple[str, ...] = ()
    sections: tuple[tuple[str, str], ...] = ()  # (skill, its text for the prompt) of each on
    active: tuple[tuple[str, tuple[str, ...]], ...] = ()  # each channel's always-on skills

    def always_on(self, channel: str) -> tuple[str, ...]:
        """Return the skills whose whole text is in `channel`'s instructions."""
        return next((ids for name, ids in self.active if name == channel), ())

    def text(self, channel: str) -> str:
        """Return what `channel`'s instructions gain: each always-on skill, headed by its name."""
        shown = dict(self.sections)
        return "".join(f"\n{shown[name]}" for name in self.always_on(channel))


def recover_folders(root: Path) -> None:
    """Put back a plugin folder lost between the two renames of an update's swap.

    The old copy is kept beside as `.<name>.old` until the next update; when the folder it was
    swapped for is missing, it is renamed back, so a restart with no network still has it. The
    caller holds the plugins lock.
    """
    for kind in ("marketplaces", "sources"):
        base = root / kind
        if base.is_symlink() or not base.is_dir():
            continue
        for old in base.iterdir():
            name = old.name.removeprefix(".").removesuffix(".old")
            if old.name == f".{name}.old" and old.is_dir() and not old.is_symlink():
                with contextlib.suppress(OSError):
                    if not os.path.lexists(base / name):
                        old.rename(base / name)


def recover(data_dir: Path) -> None:
    """Run `recover_folders`, unless an update is running (it would be mid-swap)."""
    lock = paths.state_dir() / "plugins.lock"
    with contextlib.suppress(OSError):
        lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            recover_folders(plugins_root(data_dir))
        finally:
            os.close(fd)
