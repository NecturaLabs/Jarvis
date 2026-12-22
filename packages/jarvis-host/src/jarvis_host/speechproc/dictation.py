"""The words of a recording that is still being made (`webchat/listen.py` sends the sound).

A pass transcribes everything since the last cut, always with Whisper's full window: a shorter one
makes it repeat itself. Past `WINDOW_S` the sound is cut at its quietest moment and the words
before the cut are settled, so a pass takes as long in the fifth minute as in the first.

The words that stay are heard with the noise behind them turned down (`clean`). That takes about
0.1 s per second of sound, so the passes that only show words go without it.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

import numpy as np

from jarvis_host.audio.base import FRAME, RATE
from jarvis_host.audio.stt import is_phantom
from jarvis_host.speechproc.base import Heard
from jarvis_host.voice.constants import FRAME_S, MIN_REQUEST_SPEECH_S, TAIL_GAP_FRAMES

if TYPE_CHECKING:
    from collections.abc import Callable

    from numpy.typing import NDArray

    from jarvis.config import AudioConfig
    from jarvis_host.voice.parts import VadModel

STEP_S = 0.6  # new sound between two passes
WINDOW_S = 20.0  # a pass hears at most this much; what came before is settled
CUT_FROM_S = 10.0  # a cut is made this far into the window or later
LEAD_S = 0.5  # sound kept from before the first speech
TAIL_S = 0.24  # a pass that ended this long after the last speech heard its soft ending too


class Ears(Protocol):
    """What turns sound into words."""

    def live(self, samples: NDArray[np.int16]) -> str | None:
        """Return the words quickly, or None when they can't be had now."""
        ...

    def hear_all(self, samples: NDArray[np.int16]) -> str:
        """Return the words, however long it takes."""
        ...


@dataclass(slots=True)
class Dictation:
    """The words of a recording that is still being made."""

    ears: Ears
    vad: VadModel
    threshold: float  # the speech probability that counts as speech
    clean: Callable[[NDArray[np.int16]], NDArray[np.int16]] | None = None  # turns noise down
    skip: int = 0  # the first frames, which hold the wake word's own end: not speech
    # Whether the pass at a pause is already cleaned. It is for a request, which ends by itself
    # after a pause: its words are then ready when it does.
    clean_pauses: bool = False
    _pcm: bytearray = field(default_factory=bytearray)
    _speech: list[bool] = field(default_factory=list[bool])  # for each `FRAME` of sound
    _settled: list[tuple[int, int, str | None]] = field(
        default_factory=list[tuple[int, int, "str | None"]]
    )
    _start: int = 0  # where the window begins, in samples like every place here
    _spoken: int = 0  # where the last speech ended
    _heard: int = 0  # where the last pass ended
    _words: str | None = None  # what the last pass heard in the window
    _stays: bool = False  # whether that pass was as good as the last one gets

    def add(self, pcm: bytes) -> None:
        """Take more sound."""
        self._pcm += pcm
        while len(self._pcm) // 2 >= self._scored + FRAME:
            frame = self._samples(self._scored, self._scored + FRAME)
            heard = self.vad.speech_probability(frame) >= self.threshold
            speech = heard and len(self._speech) >= self.skip
            self._speech.append(speech)
            if speech:
                self._spoken = self._scored
            elif self._spoken <= self._start:  # nothing said in this window yet
                self._start = max(self._start, self._scored - int(LEAD_S * RATE))

    @property
    def _scored(self) -> int:
        return len(self._speech) * FRAME

    @property
    def seconds(self) -> float:
        """How much sound was taken."""
        return len(self._pcm) / 2 / RATE

    @property
    def due(self) -> bool:
        """Whether another pass would hear more: enough new speech, or the end of a phrase."""
        return (
            self._spoken > self._start
            and self._heard < self._phrase
            and (self._scored - self._heard >= STEP_S * RATE or self._scored >= self._phrase)
        )

    @property
    def _phrase(self) -> float:
        """Where the last speech and its soft ending are over."""
        return self._spoken + TAIL_S * RATE

    @property
    def requested(self) -> bool:
        """Whether enough was said to be a request."""
        return sum(self._speech) * FRAME_S >= MIN_REQUEST_SPEECH_S

    def ended(self, audio: AudioConfig) -> bool:
        """Whether a request is over, by the voice service's own waits (`[audio]`)."""
        if not self.requested:
            return self.seconds >= audio.no_speech_timeout_s
        quiet = (self._scored - self._spoken) / RATE
        return quiet >= audio.end_silence_s or self.seconds >= audio.max_utterance_s

    def samples(self) -> NDArray[np.int16]:
        """Return the whole recording."""
        return self._samples(0, len(self._pcm) // 2)

    def _samples(self, first: int, end: int) -> NDArray[np.int16]:
        return np.frombuffer(bytes(self._pcm[first * 2 : end * 2]), "<i2").astype(np.int16)

    def listen(self) -> str | None:
        """Return all that is heard so far, or None when it can't be had now."""
        self._settle()
        end = self._scored
        clean = self.clean_pauses and end >= self._phrase
        self._words = self._live(self._start, end, clean=clean)
        self._heard, self._stays = end, clean or self.clean is None
        self._settled = [
            (first, cut, self._live(first, cut, clean=True) if words is None else words)
            for first, cut, words in self._settled
        ]
        parts = [*(words for _, _, words in self._settled), self._words]
        return None if None in parts else " ".join(filter(None, parts))

    def finish(self) -> str:
        """Return the words of the whole recording."""
        self._settle()
        parts = [
            self.ears.hear_all(self._samples(first, end)) if words is None else words
            for first, end, words in self._settled
        ]
        if self._spoken > self._start:
            last = self._words if self._stays and self._heard >= self._phrase else None
            if last is None:
                last = self.ears.hear_all(self._samples(self._start, len(self._pcm) // 2))
            parts.append(last)
        return " ".join(filter(None, parts))

    def _live(self, first: int, end: int, *, clean: bool) -> str | None:
        samples = self._samples(first, end)
        return self.ears.live(self.clean(samples) if clean and self.clean else samples)

    def _settle(self) -> None:
        """Cut what is past the window off at its quietest moments and keep its words."""
        while self._scored - self._start > WINDOW_S * RATE:
            tenth = RATE // 10
            low = self._start + int(CUT_FROM_S * RATE)
            block = self._samples(low, self._start + int(WINDOW_S * RATE)).astype(np.float32)
            energy = (block.reshape(-1, tenth) ** 2).mean(axis=1)
            end = low + int(np.argmin(energy)) * tenth + tenth // 2
            if any(self._speech[self._start // FRAME : end // FRAME + 1]):
                words = self._live(self._start, end, clean=True)
                self._settled.append((self._start, end, words))
            self._start, self._words = end, None


class LiveListening:
    """A dictation as the web server uses it (`base.Listening`)."""

    def __init__(self, dictation: Dictation, audio: AudioConfig, *, request: bool) -> None:
        """Listen with `dictation`; a `request` said after the wake word ends by itself."""
        super().__init__()
        self.dictation = dictation
        self._audio = audio
        self._request = request
        dictation.skip = TAIL_GAP_FRAMES if request else 0
        dictation.clean_pauses = request

    @property
    def seconds(self) -> float:
        """How much sound was taken."""
        return self.dictation.seconds

    def add(self, pcm: bytes) -> None:
        """Take more sound."""
        self.dictation.add(pcm)

    def hear(self) -> Heard:
        """Make a pass if more would be heard, then say whether the request is over."""
        words = (self.dictation.listen() or "") if self.dictation.due else ""
        return Heard(words, ended=self._request and self.dictation.ended(self._audio))

    def finish(self) -> str:
        """Return the words of the whole recording, "" when a request was none."""
        words = self.dictation.finish()
        if self._request and (not self.dictation.requested or is_phantom(words)):
            return ""
        return words

    def recording(self) -> bytes:
        """Return all the sound that was taken, its whole samples."""
        return self.dictation.samples().astype("<i2").tobytes()
