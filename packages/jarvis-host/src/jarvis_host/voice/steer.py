"""Words said over a request while Jarvis works or speaks: they steer it.

The owner (owner, 2026-12-03): a wake word heard while Jarvis works or speaks pauses the reply,
and what is said after it steers the request in flight instead of replacing it; the model decides
what the rest of the reply becomes.
"""

import functools
import logging
from typing import TYPE_CHECKING, override

from jarvis.agent import Steer
from jarvis.policy import Origin
from jarvis_host.audio import AudioError, is_phantom
from jarvis_host.audioerror import SpeechServerError
from jarvis_host.voice.parts import Steering
from jarvis_host.voice.request import VoiceRequest

if TYPE_CHECKING:
    from collections.abc import Callable

    import numpy as np
    from numpy.typing import NDArray

    from jarvis_host.voice.watch import SteerEnd
    from jarvis_host.voicelibrary import RequestEnd

log = logging.getLogger(__name__)


class VoiceSteer(VoiceRequest):
    """Takes words said over the request in flight into it."""

    @override
    def _steer_with(
        self, samples: NDArray[np.int16], wake_at: float, capture_s: float
    ) -> SteerEnd | None:
        """Take words the microphone heard over the request in flight into it.

        Nothing made out goes on as a wake word alone does ("resume"); a transcription that fails
        leaves the words to be answered on their own (None; when the speech server missed them,
        by saying so), and so do words said at the lock screen (`audio.listen_when_locked`),
        which ignores them.
        """
        with self._steer_lock:
            if not self._steerable:
                return None
        if self._locked():  # a request of its own, which the lock screen then ignores
            return None
        text = self._steer_words(samples)
        if text is None:
            return None
        recording = self._recordings.get(wake_at)
        if recording is not None:
            recording.text = text
        if not text or is_phantom(text):
            log.info("nothing made out of what was said over Jarvis: going on")
            self._end_steer(wake_at, "no_request")
            return "resume"
        fallback = functools.partial(self._answer_later, samples, capture_s, (wake_at, text))
        if not self._steer(text, fallback):
            self._early.keep(samples, text)  # answered on their own, not made out again
            return None
        self._stop_songs()  # the owner took over: no song from the chat plays on
        self._end_steer(wake_at, "answered")
        return "steered"

    def _steer(self, text: str, fallback: Callable[[], None]) -> bool:
        """Hand the request in flight `text` as the owner's words; False once it has ended.

        The model is told what of the answer was heard before them (`Steer.heard`).
        """
        heard = " ".join(self._speaker.take_heard())
        if not self._add_steer(Steering(Steer(text, Origin.OWNER_SPEECH, heard), fallback)):
            return False
        log.info("heard over the request: it is steered")
        if self._cues_on():
            # As for a request taken: the soft falling cue, and the next words wait for it.
            self._queue_chime("heard")
        return True

    def _answer_later(
        self, samples: NDArray[np.int16], capture_s: float, said: tuple[float, str]
    ) -> None:
        """Answer the microphone's words on their own: the request ended before taking them."""
        wake_at, text = said
        self._early.keep(samples, text)
        self._barge_later(samples, capture_s, wake_at)

    def _steer_words(self, samples: NDArray[np.int16]) -> str | None:
        """Make out words said over Jarvis; None when transcription failed.

        When the speech server missed them, that is what they are answered with (`keep`).
        """
        try:
            early = self._early.take(samples)
            return self._transcribe(samples) if early is None else early
        except AudioError as exc:
            log.warning("could not make out what was said over Jarvis: %s", exc)
            if isinstance(exc, SpeechServerError):
                self._early.keep(samples, exc)
            return None

    def _end_steer(self, wake_at: float, outcome: RequestEnd) -> None:
        """End the clip and the recording of the wake word the words were said after."""
        self._end_clip(outcome, wake_at)
        self._close_recording(wake_at, outcome)
