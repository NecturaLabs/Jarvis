"""The owner's mute of the microphone.

It stops Jarvis hearing the microphone and nothing else: the model stays loaded, and reminders,
announcements, songs and the chat go on (`jarvisctl pause` frees the microphone and the model
together). The mute is kept in `mutes.json`, so a restart (an update, a settings change) keeps it; a
missing or damaged file is no mute.
"""

import logging
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from jarvis import paths
from jarvis.statefile import StateFile

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

log = logging.getLogger(__name__)

FILE_VERSION = 1  # mutes.json: {"version", "mic", "pc"}


def mutes_file() -> Path:
    """Return where the mutes are kept."""
    return paths.state_dir() / "mutes.json"


def _file() -> StateFile:
    return StateFile(mutes_file(), FILE_VERSION, "the saved mutes")


@dataclass(frozen=True, slots=True)
class Saved:
    """What the file holds: `pc` is an earlier release's mute of PC audio, kept as it was."""

    mic: bool = False
    pc: bool = False


def read() -> Saved:
    """Return the saved mutes; a missing or damaged file is no mute."""
    data = _file().read() or {}
    return Saved(mic=data.get("mic") is True, pc=data.get("pc") is True)


def save(saved: Saved) -> None:
    """Keep `saved` for the next start."""
    _file().write({"mic": saved.mic, "pc": saved.pc})


class _Mic(Protocol):
    @property
    def muted(self) -> bool: ...
    def mute(self) -> bool: ...
    def unmute(self) -> bool: ...


def restore(mic: _Mic) -> None:
    """Mute `mic` again if the owner had muted it before the restart."""
    if read().mic:
        mic.mute()
        log.info("the microphone is muted (the owner's switch)")


class Mutes:
    """The running voice service's mute, kept in `mutes.json` as it changes."""

    def __init__(self, mic: _Mic, *, keep: Callable[[Saved], None] = save) -> None:
        """Mute `mic` (a `PausableMic`); `keep` saves it for the next start (a test seam)."""
        super().__init__()
        self._mic = mic
        self._keep = keep
        self._lock = threading.Lock()  # one change, and its save, at a time

    def status(self) -> dict[str, bool]:
        """Return the mute as the control socket's status carries it.

        `pc_muted` and `hears_pc` are for a panel of an earlier release that still runs: without
        them it drops the answer to a mute.
        """
        return {"mic_muted": self._mic.muted, "pc_muted": False, "hears_pc": False}

    def set(self, *, on: bool) -> bool:
        """Mute or unmute the microphone and keep that; return False when it already was so.

        A save that fails is logged: the mute holds until Jarvis restarts. An unmute whose
        microphone cannot be opened again passes its `AudioError` on, and it stays muted.
        """
        with self._lock:
            changed = self._mic.mute() if on else self._mic.unmute()
            if changed:
                try:
                    self._keep(Saved(mic=self._mic.muted, pc=read().pc))
                except OSError as exc:
                    log.warning("could not keep the mute for the next start: %s", exc)
        return changed
