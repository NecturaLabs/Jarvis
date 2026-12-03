"""The voice loop's protocols and records: what it is given and what it passes around."""

import logging
import math
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from jarvis.voice.constants import SCREEN_LOCK_CACHE_S

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.agent import Steer
    from jarvis.voicelibrary import Recording
    from jarvis.wakeclips import WakeEnd


log = logging.getLogger(__name__)

AUDIO_SAMPLE_WAIT_S = 6.0  # a bit over `pw-dump`'s own 5 s limit


class AudioSample:
    """One reading of whether another program plays audio, taken off the loop's thread (#114).

    The reading (`pw-dump`) can take seconds when PipeWire is slow, so it runs on its own
    thread and `playing` waits for it only when a request is about to be handed on. A reading
    that fails or does not finish in time is None: not known.
    """

    def __init__(self, read: Callable[[], bool | None]) -> None:
        """Start `read` on its own thread."""
        super().__init__()
        self._read = read
        self._value: bool | None = None
        self._thread = threading.Thread(target=self._run, name="jarvis-audio-sample", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self._value = self._read()
        except Exception:
            log.exception("could not tell whether other audio plays; counting it as playing")

    def playing(self) -> bool | None:
        """Return the reading (True, False or None: not known), waiting for it if it runs."""
        self._thread.join(AUDIO_SAMPLE_WAIT_S)
        return None if self._thread.is_alive() else self._value


@dataclass(frozen=True, slots=True)
class Steering:
    """Words said over the request in flight, waiting for its agent to take them (`Hooks.steer`).

    `fallback` answers them as a request of their own when the request ended before it took
    them: the microphone's as a request said over Jarvis, PC audio's queued like any it heard.
    """

    steer: Steer
    fallback: Callable[[], None]


class _PcAudio(Protocol):
    def sessions(
        self,
    ) -> Generator[Generator[NDArray[np.int16]]]: ...
    def drain(self) -> None: ...


class WakeDetector(Protocol):
    """The wake-word detector the loop feeds microphone frames to."""

    def heard(self, frame: NDArray[np.int16]) -> bool:
        """Feed one frame; return True when any of the wake phrases was detected."""
        ...

    def reset(self) -> None:
        """Forget audio heard so far."""
        ...


class HearingSource(Protocol):
    """What keeps PC audio for a request heard in it (`pc/hearing.py`)."""

    @property
    def wants(self) -> bool:
        """Whether a frame is kept now: a listen runs, or the last seconds are recalled."""
        ...

    def feed(self, frame: NDArray[np.int16]) -> None:
        """Take one frame the watcher read."""
        ...

    def forget(self) -> None:
        """Drop every frame held, and end a listen that runs (Jarvis was paused)."""
        ...

    def forget_recall(self) -> None:
        """Drop the recalled frames only (the stream ended); a listen that runs carries on."""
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
class PcListener:
    """A second ear on what the PC plays (Discord by default), with its own wake word and VAD."""

    audio: _PcAudio
    wake: WakeDetector
    vad: VadModel
    hearing: HearingSource | None = None  # what `pc_audio_listen` hears, fed every frame read


@dataclass(frozen=True, slots=True)
class Utterance:
    """Captured speech, or why there is none."""

    samples: NDArray[np.int16] | None
    reason: str
    speech_s: float = 0.0  # how long the VAD rated the audio as speech


@dataclass(frozen=True, slots=True)
class PcRequest:
    """A request heard in PC audio, waiting for the loop to answer it."""

    samples: NDArray[np.int16] | None  # None: the wake word came alone, so Jarvis asks
    wake_at: float
    generation: int  # the listening period that heard this request
    answered: threading.Event | None = None  # set once that answer has been said
    recording: Recording | None = None  # its activation's recording, for the voice library


@dataclass(slots=True)
class MicWake:
    """A wake word heard at the microphone, and how its clip ended."""

    at: float
    echoed: bool = False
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
