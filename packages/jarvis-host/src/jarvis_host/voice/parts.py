"""The voice loop's protocols and records: what it is given and what it passes around."""

import logging
import math
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from jarvis_host.voice.constants import SCREEN_LOCK_CACHE_S

if TYPE_CHECKING:
    from collections.abc import Callable

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.agent import Steer
    from jarvis_host.wakeclips import WakeEnd


log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Steering:
    """Words said over the request in flight, waiting for its agent to take them (`Hooks.steer`).

    `fallback` answers them as a request of their own when the request ended before it took
    them, as a request said over Jarvis.
    """

    steer: Steer
    fallback: Callable[[], None]


class WakeDetector(Protocol):
    """The wake-word detector the loop feeds microphone frames to."""

    def heard(self, frame: NDArray[np.int16]) -> bool:
        """Feed one frame; return True when any of the wake phrases was detected."""
        ...

    def reset(self) -> None:
        """Forget audio heard so far."""
        ...


class VadModel(Protocol):
    """The voice activity detector that tells speech from silence."""

    def speech_probability(self, frame: NDArray[np.int16]) -> float:
        """Return the highest speech probability among the chunks this frame completes."""
        ...

    def reset(self) -> None:
        """Forget audio heard so far."""
        ...


class Watching(Protocol):
    """Screen watches (`pc/watch.py`): whether one is due, and the checks that make lines to say."""

    def ready(self) -> bool:
        """Whether a check is due now (cheap: asked between audio frames)."""
        ...

    def check_due(self, stop: Callable[[], bool]) -> list[str]:
        """Make the checks that are due, dropping one when `stop()` turns true; return the lines."""
        ...

    @property
    def written_lines(self) -> list[str]:
        """The last check's lines as they read written (with PIDs and exact seconds), in order."""
        ...


@dataclass(slots=True)
class ScreenChecks:
    """The screen watches' checks as the loop runs them: what they said, and the one in progress."""

    watching: Watching
    lines: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])  # said, written
    thread: threading.Thread | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    activity: int = 0  # counts what is not idleness: a wake word, a request, a line said
    active_at: float = -math.inf  # when the last of them happened (the loop's clock)
    locked_at: float = -math.inf  # when the screen lock was last asked about, and what it said
    locked: bool = False
    locked_for: float = SCREEN_LOCK_CACHE_S  # how long that answer is kept


@dataclass(frozen=True, slots=True)
class Utterance:
    """Captured speech, or why there is none."""

    samples: NDArray[np.int16] | None
    reason: str
    speech_s: float = 0.0  # how long the VAD rated the audio as speech


@dataclass(slots=True)
class MicWake:
    """A wake word heard at the microphone, and how its clip ended."""

    at: float
    outcome: WakeEnd = "cut_off"  # how it ended, for its clip; set once known to be otherwise


@dataclass(frozen=True, slots=True)
class Transcription:
    """What a spoken request's transcription and the model's first read had, for `voice_timing`."""

    audio_s: float  # the request's audio
    runs: int  # Voxtype runs started early for it, stopped ones too
    cached: bool | None  # the speech model's file was in memory as the capture ended
    primed: bool | None  # the model read the request's start ahead (`VoiceRequest._primed`)

    def fields(self, *, own_run: bool) -> dict[str, object]:
        """Return the fields `voice_timing` holds, leaving out what is not known.

        `own_run` says the request was transcribed on its own too, after the early runs.
        """
        runs = self.runs + own_run
        known: dict[str, object] = {"audio_s": round(self.audio_s, 2), "stt_runs": runs}
        if self.cached is not None:
            known["model_cached"] = self.cached
        if self.primed is not None:
            known["primed"] = self.primed
        return known
