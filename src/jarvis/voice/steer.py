"""Words said over a request while Jarvis works or speaks: they steer it, as whose words they are.

The owner (owner, 2026-12-03): a wake word heard while Jarvis works or speaks pauses the reply,
and what is said after it steers the request in flight instead of replacing it; the model decides
what the rest of the reply becomes. The owner's words steer any request. Words heard in PC audio
steer only a request PC audio began, never one of the owner's: the owner always comes first.
"""

import contextlib
import functools
import logging
import threading
from typing import TYPE_CHECKING, Literal, override

from jarvis.agent import Steer
from jarvis.audio import AudioError, is_phantom
from jarvis.policy import Origin
from jarvis.voice.parts import Steering
from jarvis.voice.request import VoiceRequest

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.voice.parts import PcRequest
    from jarvis.voice.watch import SteerEnd
    from jarvis.voicelibrary import RequestEnd

log = logging.getLogger(__name__)


class VoiceSteer(VoiceRequest):
    """Takes words said over the request in flight into it, each with its provenance."""

    @override
    def _steer_with(
        self, samples: NDArray[np.int16], wake_at: float, capture_s: float
    ) -> SteerEnd | None:
        """Take words the microphone heard over the request in flight into it.

        They are made out and told apart as before a request: PC audio's when PC audio held the
        same wake word or the speakers played them (`_beside_pc`), else the owner's. The owner's
        steer it, unless they came with a mark the request lacks (PC audio just played, other
        audio no check could hear): those are a request of their own (None), so they keep the
        refusals the mark brings. PC audio's steer only a request PC audio began; over the
        owner's the speech goes on ("resume") and the refusal is audited. A copy of words PC
        audio's own watcher takes (`_pc_steer`) goes too. Nothing made out goes on as a wake
        word alone does; a transcription that fails leaves the words to be answered on their own,
        and so do words said at the lock screen (`audio.listen_when_locked`), which ignores them.
        """
        with self._steer_lock:
            if not self._steerable:
                return None
            over, marks = self._steer_origin, self._steer_marks
        if self._locked():  # a request of its own, which the lock screen then ignores
            return None
        text = self._steer_words(samples)
        if text is None:
            return None
        beside = self._beside_pc(samples, wake_at)
        pc = self._heard_on_pc(wake_at) or (beside is not None and beside.played)
        origin = Origin.PC_AUDIO if pc else Origin.OWNER_SPEECH
        self._labelled(self._recordings.get(wake_at), text, origin)
        overlap = beside is not None and beside.overlap
        refused = self._not_taken(text, origin, over, (overlap, wake_at, marks))
        if refused is not None and refused != "own":
            self._end_steer(wake_at, refused)
            return "resume"
        fallback = functools.partial(self._answer_later, samples, capture_s, (wake_at, text))
        takes_over = origin is Origin.OWNER_SPEECH and over is Origin.PC_AUDIO
        mark = (overlap, self._unchecked_now(wake_at)) if takes_over else (False, False)
        if refused == "own" or not self._steer(text, origin, fallback, mark):
            self._early.keep(samples, text)  # answered on their own, not made out again
            return None
        if takes_over:
            with self._steer_lock:  # now the owner's: PC audio steers it no more
                self._steer_origin = Origin.OWNER_SPEECH
        if origin is Origin.OWNER_SPEECH:
            self._stop_songs()  # the owner took over: no song from the chat plays on
        self._end_steer(wake_at, "answered")
        return "steered"

    def _not_taken(
        self,
        text: str,
        origin: Origin,
        over: Origin | None,
        heard: tuple[bool, float, tuple[bool, bool]],
    ) -> RequestEnd | Literal["own"] | None:
        """Say why the microphone's words over a request of `over` do not steer it, or None.

        "own": they are a request of their own. Otherwise how their activation ends while the
        speech goes on: nothing made out, PC audio over the owner's request (audited), or the
        microphone's copy of words PC audio's own watcher takes. `heard` is whether PC audio
        played around them (`pc_overlap`), when the wake word came, and the request's marks.
        """
        overlap, wake_at, marks = heard
        if not text or is_phantom(text):
            log.info("nothing made out of what was said over Jarvis: going on")
            return "no_request"
        if origin is Origin.PC_AUDIO and over is not Origin.PC_AUDIO:
            # The owner always comes first: PC audio never pauses or steers their request.
            log.info("PC audio spoke over the owner's request: going on")
            if self._audit is not None:
                self._audit.record("steer_refused", origin=origin.value, reason="owner_request")
            return "no_request"
        if origin is Origin.PC_AUDIO:
            if self._pc is not None and self._cfg.pc_audio_apps and self._heard_on_pc(wake_at):
                log.info("the microphone's copy of words PC audio heard itself: dropped")
                return "duplicate"
            return None
        if over is Origin.OWNER_SPEECH and self._marked_more(wake_at, marks, overlap=overlap):
            log.info("words said over Jarvis came over other audio: answered on their own")
            return "own"
        return None

    def _pc_steer(self, request: PcRequest, fallback: Callable[[], None]) -> bool:
        """Take words PC audio said over a request PC audio began into it; whether it took them.

        PC audio's watcher held the speech and the work while it heard them (`_held_for_pc`).
        Words not made out, or a request that ended or is the owner's, leave them to be queued
        like any PC audio request; `fallback` queues them if the request ends before taking them.
        """
        samples = request.samples
        if samples is None or not self._pc_may_steer() or self._locked():
            return False
        text = self._steer_words(samples)
        if not text or is_phantom(text):
            return False

        def queue() -> None:
            self._early.keep(samples, text)  # answered on their own, not made out again
            fallback()

        if not self._steer(text, Origin.PC_AUDIO, queue):
            return False
        recording = request.recording
        if recording is not None and self._library is not None:
            recording.text, recording.origin, recording.outcome = (
                text,
                Origin.PC_AUDIO.value,
                "answered",
            )
            self._library.keep(recording)  # written on the library's own thread
        return True

    def _pc_may_steer(self) -> bool:
        """Whether words PC audio says now may steer the request in flight.

        Only a request PC audio began, only from named apps (with every output listened to,
        PC audio holds Jarvis's own voice), only with `audio.barge_in`, and not while a sentence
        that would wake Jarvis itself plays.
        """
        with self._steer_lock:
            steerable = self._steerable and self._steer_origin is Origin.PC_AUDIO
        return (
            steerable
            and self._cfg.barge_in
            and bool(self._cfg.pc_audio_apps)
            and (not self._speaker.busy or self._speaker.interruptible)
        )

    @contextlib.contextmanager
    def _held_for_pc(self) -> Generator[list[bool]]:
        """Hold the speech and the agent while PC audio's words over its own request are heard.

        Yields a flag to set once they steer the request: the speech not yet heard is then
        dropped, else it goes on.
        """
        steered = [False]
        try:
            with self._pc_hearing:
                self._hold_speech()
                log.info("wake word in PC audio over its own request: holding to listen")
                yield steered
        finally:  # the agent goes on now, and sees what came of it
            self._release_speech(hush=steered[0])

    def _steer(
        self,
        text: str,
        origin: Origin,
        fallback: Callable[[], None],
        mark: tuple[bool, bool] = (False, False),
    ) -> bool:
        """Hand the request in flight `text` as words of `origin`; False once it has ended.

        The model is told what of the answer was heard before them (`Steer.heard`). `mark` is
        the owner's words' `pc_overlap` and `unchecked_audio`, for a request PC audio began that
        they take over.
        """
        heard = " ".join(self._speaker.take_heard())
        steer = Steer(text, origin, heard, pc_overlap=mark[0], unchecked_audio=mark[1])
        if not self._add_steer(Steering(steer, fallback)):
            return False
        log.info("heard over the request (%s): it is steered", origin.value)
        if self._cues_on():
            # As for a request taken: the soft falling cue, and the next words wait for it.
            with self._words_lock:
                self._chiming = threading.Thread(
                    target=self._chime, args=("heard",), name="jarvis-chime", daemon=True
                )
                self._chiming.start()
        return True

    def _answer_later(
        self, samples: NDArray[np.int16], capture_s: float, said: tuple[float, str]
    ) -> None:
        """Answer the microphone's words on their own: the request ended before taking them."""
        wake_at, text = said
        self._early.keep(samples, text)
        self._barge_later(samples, capture_s, wake_at)

    def _steer_words(self, samples: NDArray[np.int16]) -> str | None:
        """Make out words said over Jarvis; None when transcription failed."""
        try:
            early = self._early.take(samples)
            return self._transcribe(samples) if early is None else early
        except AudioError as exc:
            log.warning("could not make out what was said over Jarvis: %s", exc)
            return None

    def _marked_more(self, wake_at: float, marks: tuple[bool, bool], *, overlap: bool) -> bool:
        """Whether the owner's words carry a mark their request lacks (`pc_overlap`, #114)."""
        return (overlap and not marks[0]) or (self._unchecked_now(wake_at) and not marks[1])

    def _unchecked_now(self, wake_at: float) -> bool:
        """Whether the owner's words came over other audio no echo check could hear (#114)."""
        return self._unchecked_audio(self._sample_unchecked_audio(Origin.OWNER_SPEECH, wake_at))

    def _end_steer(self, wake_at: float, outcome: RequestEnd) -> None:
        """End the clip and the recording of the wake word the words were said after."""
        self._end_clip("no_request" if outcome == "duplicate" else outcome, wake_at)
        self._close_recording(wake_at, outcome)
