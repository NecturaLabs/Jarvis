"""Hearing a request at the microphone, and the follow-up window after a reply."""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis_host.voice.base import VoiceBase
from jarvis_host.voice.capture import (
    capture_utterance,
)
from jarvis_host.voice.constants import (
    FRAME_S,
    MIN_FOLLOW_UP_SPEECH_S,
    MIN_REQUEST_SPEECH_S,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.config import AudioConfig
    from jarvis_host.voice.parts import (
        Utterance,
    )

log = logging.getLogger(__name__)


@dataclass(slots=True)
class _Window:
    """What the follow-up window has seen so far."""

    woke_at: float | None = None  # when the wake word was heard in it
    slept: bool = False  # the PC slept meanwhile
    read: int = 0  # frames read since it opened


class VoiceHearing(VoiceBase):
    """Hears a request at the microphone and listens through the follow-up window."""

    def _listen_for_follow_up(
        self, window_s: float
    ) -> tuple[float | None, NDArray[np.int16] | None]:
        """Listen through the window; return when the wake word was heard, or the request heard.

        Speech too short for a request is dropped, and the rest of the window listened to. A
        sleep of the PC ends the window: it counts audio frames, which stand still meanwhile.
        """
        window = _Window()
        pc_speech = self._pc_speech
        self._wake.reset()
        while (left_s := window_s - window.read * FRAME_S) > 0:
            cfg = self._cfg.model_copy(update={"no_speech_timeout_s": left_s})
            heard = self._capture_request(
                self._window_frames(window),
                cfg,
                min_speech_s=MIN_FOLLOW_UP_SPEECH_S,
                may_start=lambda: self._may_follow_up(pc_speech),
            )
            if window.slept:
                log.info("the PC slept in the follow-up window; it is over")
                return None, None
            if window.woke_at is not None:
                # PC audio may be what said it when it held speech: no clip then.
                self._keep_clip(window.woke_at, clip=self._pc_speech == pc_speech)
                return window.woke_at, None
            if heard.samples is None:
                return None, None
            if heard.speech_s >= MIN_FOLLOW_UP_SPEECH_S:
                return None, heard.samples
            log.info("dropped %.2f s of speech in the follow-up window: too short", heard.speech_s)
        return None, None

    def _capture_request(
        self,
        frames: Iterator[NDArray[np.int16]],
        cfg: AudioConfig,
        *,
        lead: int = 0,
        min_speech_s: float,
        may_start: Callable[[], bool] = lambda: True,
    ) -> Utterance:
        """Capture a request at the microphone, transcribing it early when it may (`may_start`)."""
        early = self._early if self._cfg.transcribe_early else None
        if early is not None:
            early.begin(min_speech_s, may_start)
        heard = capture_utterance(
            frames,
            self._vad,
            cfg,
            lead_frames=lead,
            on_pause=None if early is None else early.pause,
            on_resume=None if early is None else early.resumed,
        )
        if early is not None:
            early.settle(heard)
        if self._pc_echo is not None and heard.samples is not None:
            # What PC audio played up to now, for the request's echo check (`_beside_pc`).
            self._pc_echo.keep_for(heard.samples)
        return heard

    def _window_frames(self, window: _Window) -> Iterator[NDArray[np.int16]]:
        """The mic's frames until the window is stopped, paused, slept through or woken."""
        for frame in self._mic.frames():
            if self._should_stop() or self._paused():
                return
            if self._slept():  # the frame count stood still while the PC slept
                window.slept = True
                return
            if self._wake.heard(frame):
                window.woke_at = self._clock()
                return
            window.read += 1
            yield frame

    def _may_follow_up(self, pc_speech: int) -> bool:
        """Whether speech in the follow-up window may still be a request, asked without a log line.

        Speech that will be dropped is not sent to speech-to-text early (`EarlyTranscript`).
        """
        return not (
            self._should_stop()
            or self._paused()
            or self._using_voxtype()
            or self._over_audio()
            or self._pc_speech != pc_speech
        )

    def _keeps_follow_up(self, pc_speech: int) -> bool:
        """Whether speech heard in the follow-up window may be taken as a request.

        `pc_speech` is the PC speech count when the window opened.
        """
        if self._should_stop():
            return False
        if self._paused():
            log.info("dropped a follow-up: Jarvis was paused meanwhile")
            return False
        if self._using_voxtype():
            log.info("dropped a follow-up: the owner started dictating or a meeting")
            return False
        if self._over_audio():
            log.info("dropped a follow-up: other audio started playing")
            return False
        if self._pc_speech != pc_speech:
            log.info("dropped a follow-up: PC audio held speech meanwhile")
            return False
        return True

    def _hear_request(
        self, frames: Iterator[NDArray[np.int16]], lead: int, cfg: AudioConfig
    ) -> Utterance | None:
        """Hear a request at the microphone; None when dictation or sleep took it."""
        dictated = [False]
        slept = [False]

        def until_dictation() -> Iterator[NDArray[np.int16]]:
            for frame in frames:
                if self._dictating() is True:
                    dictated[0] = True
                    return
                if self._slept():
                    slept[0] = True
                    return
                yield frame

        heard = self._capture_request(
            until_dictation(), cfg, lead=lead, min_speech_s=MIN_REQUEST_SPEECH_S
        )
        if dictated[0] or self._dictating() is True:
            # The owner's own dictation started meanwhile: what was said is going into it.
            self._note_dictation_ignored(
                "a request being captured", reason="dictation started mid-request"
            )
            if self._mic_wake is not None:  # what its clip and recording hold may be dictation
                self._drop_clip(self._mic_wake.at)
                self._drop_recording(self._mic_wake.at)
            return None
        if slept[0]:
            log.info("the PC slept after the wake word; dropping the request and listening afresh")
            return None
        return heard
