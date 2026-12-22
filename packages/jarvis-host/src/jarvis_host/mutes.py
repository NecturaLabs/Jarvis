"""The owner's mutes of what Jarvis hears: the microphone and PC audio, each on its own.

A mute stops Jarvis hearing one input and nothing else: the model stays loaded, and the other
input, reminders, announcements, songs and the chat go on (`jarvisctl pause` frees the microphone
and the model together). Each mute is kept in `mutes.json`, so a restart (an update, a settings
change) keeps it; a missing or damaged file is no mute.

While PC audio is muted no echo check runs, and a microphone request is the owner's, as when PC
audio is not listened to at all (ADR 0056). `PcMute` says whether PC audio has been heard all along
since a moment, for the echo check of a request that began before an unmute.
"""

import logging
import math
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from jarvis import paths
from jarvis.clock import boot_clock
from jarvis.statefile import StateFile

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

log = logging.getLogger(__name__)

type Input = Literal["mic", "pc"]
INPUTS: tuple[Input, ...] = ("mic", "pc")
FILE_VERSION = 1  # mutes.json: {"version", "mic", "pc"}


def mutes_file() -> Path:
    """Return where the mutes are kept."""
    return paths.state_dir() / "mutes.json"


def _file() -> StateFile:
    return StateFile(mutes_file(), FILE_VERSION, "the saved mutes")


@dataclass(frozen=True, slots=True)
class Saved:
    """Which inputs the owner muted."""

    mic: bool = False
    pc: bool = False


def read() -> Saved:
    """Return the saved mutes; a missing or damaged file is no mute."""
    data = _file().read() or {}
    return Saved(mic=data.get("mic") is True, pc=data.get("pc") is True)


def save(saved: Saved) -> None:
    """Keep `saved` for the next start."""
    _file().write({"mic": saved.mic, "pc": saved.pc})


class PcMute:
    """PC audio's mute as the voice service holds it: on or off, and when it last went off."""

    def __init__(
        self, *, on: bool = False, enabled: bool = True, clock: Callable[[], float] = boot_clock
    ) -> None:
        """Start muted when `on`; `clock` is the voice loop's (it times wake words with it)."""
        super().__init__()
        self._lock = threading.Lock()
        self._on = on
        self._enabled = enabled
        self._clock = clock
        self._off_at = -math.inf  # heard since the start, unless muted then

    @property
    def on(self) -> bool:
        """Whether PC audio is muted now."""
        return self._on

    @property
    def enabled(self) -> bool:
        """Whether the PC-audio listener is enabled."""
        return self._enabled

    def enable(self, *, enabled: bool) -> None:
        """Change whether PC audio is enabled, starting a fresh hearing interval."""
        with self._lock:
            if self._enabled != enabled:
                self._off_at = self._clock()
                self._enabled = enabled

    def set(self, *, on: bool) -> bool:
        """Mute or unmute; return False when it already was so."""
        with self._lock:
            if self._on == on:
                return False
            self._on = on
            if not on:
                self._off_at = self._clock()
        return True

    def heard_since(self, moment: float | None) -> bool:
        """Whether PC audio is heard now and was all along since `moment` (None: now)."""
        with self._lock:
            if not self._enabled or self._on:
                return False
            return moment is None or self._off_at <= moment


class MuteError(ValueError):
    """The mute asked for cannot be made: Jarvis does not listen to PC audio."""


class _Mic(Protocol):
    @property
    def muted(self) -> bool: ...
    def mute(self) -> bool: ...
    def unmute(self) -> bool: ...


def restore(mic: _Mic, *, hears_pc: bool) -> PcMute:
    """Mute `mic` again if the owner had muted it before the restart; return PC audio's mute."""
    kept = read()
    if kept.mic:
        mic.mute()
        log.info("the microphone is muted (the owner's switch)")
    if kept.pc and hears_pc:
        log.info("PC audio is muted (the owner's switch)")
    return PcMute(on=kept.pc, enabled=hears_pc)


class Mutes:
    """Both mutes of the running voice service, each kept in `mutes.json` as it changes."""

    def __init__(
        self,
        mic: _Mic,
        pc: PcMute,
        *,
        keep: Callable[[Saved], None] = save,
    ) -> None:
        """Mute `mic` (a `PausableMic`) and the live PC audio input `pc`.

        `keep` saves the mutes for the next start (a test seam).
        """
        super().__init__()
        self._mic = mic
        self._pc = pc
        self._keep = keep
        self._lock = threading.Lock()  # one change, and its save, at a time

    def status(self) -> dict[str, bool]:
        """Return the mutes as the control socket's status carries them."""
        return {"mic_muted": self._mic.muted, "pc_muted": self._pc.on, "hears_pc": self._pc.enabled}

    def set(self, what: Input, *, on: bool) -> bool:
        """Mute or unmute one input and keep that; return False when it already was so.

        A save that fails is logged: the mute holds until Jarvis restarts. An unmute whose
        microphone cannot be opened again passes its `AudioError` on, and the microphone stays
        muted.

        Raises:
            MuteError: PC audio's mute was asked for and Jarvis does not listen to it (an unmute
                is always taken, so a mute kept from before can be lifted).
        """
        if what == "pc" and on and not self._pc.enabled:
            msg = "Jarvis does not listen to PC audio (audio.listen_to_pc is off)"
            raise MuteError(msg)
        with self._lock:
            if what == "mic":
                changed = self._mic.mute() if on else self._mic.unmute()
            else:
                changed = self._pc.set(on=on)
            if changed:
                try:
                    self._keep(Saved(mic=self._mic.muted, pc=self._pc.on))
                except OSError as exc:
                    log.warning("could not keep the mutes for the next start: %s", exc)
        return changed
