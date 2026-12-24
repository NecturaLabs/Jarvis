"""Listening while Jarvis works or speaks: what is said over it holds it and takes the request."""

import contextlib
import itertools
import logging
import threading
import time
from typing import TYPE_CHECKING, Literal

from jarvis import logfiles
from jarvis.policy import Origin
from jarvis_host.audio import (
    AudioError,
    OverSpeech,
)
from jarvis_host.voice.capture import (
    same_wake,
    why_no_request,
    with_lead,
)
from jarvis_host.voice.constants import (
    BARGE_SPEECH_S,
    FRAME_S,
    MIN_REQUEST_SPEECH_S,
    PC_ECHO_WAIT_S,
    RESUME_AFTER_S,
    STEER_POLL_S,
    State,
)
from jarvis_host.voice.hearing import VoiceHearing
from jarvis_host.voice.parts import (
    Steering,
    Utterance,
    VadModel,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator, Sequence

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.hooks import Steer


# How words said over the request in flight ended once it could take them (`_steer_with`): they
# steer it, or the speech goes on (nothing to take, or words it may not take).
type SteerEnd = Literal["steered", "resume"]


log = logging.getLogger(__name__)


class _SpeechRun:
    """Tell when the owner has spoken `BARGE_SPEECH_S` without a break; keep what they said."""

    def __init__(self, vad: VadModel, threshold: float) -> None:
        super().__init__()
        self._vad = vad
        self._threshold = threshold
        self._needed = max(1, round(BARGE_SPEECH_S / FRAME_S))
        self.frames: list[NDArray[np.int16]] = []

    def reset(self) -> None:
        self._vad.reset()
        self.frames = []

    def clear(self) -> None:
        """Break the run (Jarvis stopped speaking): what was heard is no longer a start."""
        self.frames = []

    def heard(self, frame: NDArray[np.int16]) -> bool:
        """Add `frame`; True once the run of speech is long enough (its frames are `frames`)."""
        if self._vad.speech_probability(frame) < self._threshold:
            self.frames = []
            return False
        self.frames.append(frame)
        return len(self.frames) >= self._needed


class VoiceWatch(VoiceHearing):
    """Watches the microphone while a request is worked on or spoken."""

    def _watch(self) -> None:
        """Start the wake watcher for an active request unless barge-in is off.

        A watcher whose thread ended (its microphone read failed) is replaced, so speaking over
        Jarvis works again for the rest of the request.
        """
        if self._cfg.barge_in:
            with self._watch_lock:
                if self._watcher is None or not self._watcher[0].is_alive():
                    done = threading.Event()
                    watcher = threading.Thread(
                        target=logfiles.carrying(self._watch_speech),
                        args=(done,),
                        name="jarvis-barge-in",
                        daemon=True,
                    )
                    self._watcher = (watcher, done)
                    watcher.start()

    def _watch_work(self) -> None:
        if not self._cancelled():
            # Let a reply that is ready immediately take the microphone first.
            # Frames stay queued so a wake heard during that first frame is still available.
            self._work_wake_at = time.monotonic() + FRAME_S
            self.state = State.THINK
            self._watch()

    @contextlib.contextmanager
    def _making_sound(self) -> Generator[None]:
        """Listen for the wake word while an operation makes a sound (the `making_sound` hook).

        A song takes a while to make with nothing playing meanwhile; spoken over with a request,
        the request in flight is cancelled, which stops it being made, and the new one is taken.
        """
        self._making = True
        self._watch()
        try:
            yield
        finally:
            self._making = False

    def _watch_speech(self, done: threading.Event) -> None:
        """Listen for the wake word while Jarvis works or speaks; on it, hear what follows.

        The loop joins the watcher before taking the microphone for the next request.
        """
        try:
            self._listen_while_working(done)
        except AudioError:
            log.warning("the microphone stopped while Jarvis was speaking")
        except Exception:
            log.exception("listening while speaking failed")

    def _listen_while_working(self, done: threading.Event) -> None:
        self._wake.reset()
        run = self._speech_run()
        frames = self._mic.frames()
        while not done.is_set():
            speaking = self._speaker.busy
            thinking = bool(self._work_wake_at) and time.monotonic() >= self._work_wake_at
            if not (speaking or thinking or self._making):
                done.wait(0.02)
                continue
            frame = next(frames, None)
            if frame is None or done.is_set():
                return
            if not self._speaker.interruptible or self._mic_muted():  # muted: silence
                continue
            # A reply can be in synthesis behind an acknowledgement. Its echo must not
            # count as speech over the reply, though a wake word can still interrupt.
            speaking = self._speaker.busy and self._playing_cue() is None
            if self._held_on_speech(run, frame, frames, speaking=speaking):
                return
            woke = self._heard_over_speech(frame) if speaking else self._wake.heard(frame)
            if woke and self._stopped_by_wake(frames, speaking=speaking):
                return

    def _stopped_by_wake(self, frames: Iterator[NDArray[np.int16]], *, speaking: bool) -> bool:
        """Act on a wake word heard while Jarvis works or speaks; True when listening is over."""
        wake_at = self._clock()
        if self._direct_pc_wake(wake_at) or self._echo_over_owner_reply(wake_at):
            return False
        self._keep_clip(wake_at)
        # Spoken to while it speaks or works, Jarvis stops to listen: with a request, it answers
        # that; without, it goes on.
        if self._hold_for_request(frames, wake_at, speaking=speaking):
            return True
        self._wake.reset()
        return False

    def _speech_run(self) -> _SpeechRun | None:
        """Return the watch for speech over Jarvis's voice, with `barge_in_mode = "speech"`."""
        if self._cfg.barge_in_mode != "speech":
            return None
        run = _SpeechRun(self._vad, self._cfg.vad_threshold)
        run.reset()
        return run

    def _held_on_speech(
        self,
        run: _SpeechRun | None,
        frame: NDArray[np.int16],
        frames: Iterator[NDArray[np.int16]],
        *,
        speaking: bool,
    ) -> bool:
        """Hold Jarvis's speech on a run of the owner's speech over it; True with a request.

        `audio.barge_in_mode = "speech"`: what was said is the start of the request, heard as one
        said after the wake word over the speech (`_hold_for_request`), and the model reads it as
        said over the reply. Nothing is held while another program plays audio, whose voices
        reach the microphone too. With no request after the run, the reply goes on.
        """
        if run is None:
            return False
        if not speaking:
            run.clear()
            return False
        if not run.heard(frame):
            return False
        lead = run.frames
        run.reset()
        if self._media_playing() is True:
            # Voices in a video or a call reach the microphone too: only the wake word holds then.
            log.info("speech over Jarvis while other audio plays: not held")
            return False
        if self._hold_for_request(frames, self._clock(), lead=lead):
            return True
        self._wake.reset()
        return False

    def _hold_for_request(
        self,
        frames: Iterator[NDArray[np.int16]],
        wake_at: float,
        *,
        speaking: bool = True,
        lead: Sequence[NDArray[np.int16]] | None = None,
    ) -> bool:
        """Hold the speech and the work, and hear what is said over them; True for a new request.

        Words the request in flight takes (`_steer_with`) steer it: what was not heard of the
        speech is dropped, the agent goes on with them, and listening goes on. Words it cannot
        take end it, and are answered next as a request of their own. With nothing said within
        `RESUME_AFTER_S` (or too little), or words it may not take (PC audio over the owner's
        reply), the speech goes on from the sentence it cut, as it does when the microphone
        fails meanwhile. `lead` is speech that already held it (`_held_on_speech`), kept as the
        words' start. Meanwhile the agent waits at its next step (`_cancelled_once_heard`). When
        the owner's dictation starts meanwhile, it takes what was said, and Jarvis says nothing
        more of this request.
        """
        started = time.perf_counter()
        heard: Utterance | Literal["failed"] | None = "failed"
        end: SteerEnd | None = None
        try:
            with self._hearing:
                try:
                    self._hold_speech()
                    log.info(
                        "%s while %s: holding to listen",
                        "wake word" if lead is None else "speech",
                        "speaking" if speaking else "working",
                    )
                    heard = self._hear_over_held(self._recorded(wake_at, frames), lead)
                finally:
                    # Speech that held it is not yet a request: a cough or a word to someone
                    # else lets the reply go on; more speech after it makes it one.
                    held_by = len(lead) * FRAME_S if lead is not None else 0.0
                    end = self._take_held_request(
                        heard, wake_at, time.perf_counter() - started, held_by=held_by
                    )
                    if self._barged_request is None and end is None:
                        self._end_held_clip(heard, wake_at)  # else its request ends it
                    if end == "steered":
                        # Drop the old speech before the agent can queue the corrected reply.
                        self._release_speech(hush=True)
        finally:
            if end != "steered":
                hush = self._barged_request is not None or heard is None
                if not hush and end is None:
                    why = (
                        why_no_request(heard)
                        if isinstance(heard, Utterance)  # ty: ignore[redundant-condition-strict] - the finally also runs on a failed read
                        else "microphone failed"
                    )
                    what = "wake" if lead is None else "speech over Jarvis"
                    log.info("%s without a request (%s): going on", what, why)
                self._release_speech(hush=hush)
        return self._barged_request is not None

    def _end_held_clip(self, heard: Utterance | Literal["failed"] | None, wake_at: float) -> None:
        """End the clip of a wake whose held speech brought no request."""
        if heard is None:  # dictation took what was said: its audio is dictation
            self._drop_clip(wake_at)
            self._drop_recording(wake_at)
        else:
            outcome = "no_request" if isinstance(heard, Utterance) else "cut_off"
            self._end_clip(outcome, wake_at)
            self._close_recording(wake_at, outcome)

    def _take_held_request(
        self,
        heard: Utterance | Literal["failed"] | None,
        wake_at: float,
        capture_s: float,
        *,
        held_by: float = 0.0,
    ) -> SteerEnd | None:
        """Take what was heard over held speech; mute after dictation.

        Words the request in flight takes steer it (`_steer_with`, which says how that ended);
        others are kept as a request to be answered next. `held_by` is the speech that held it
        (`_held_on_speech`), which does not count toward it.
        """
        if isinstance(heard, Utterance) and heard.samples is not None:
            if heard.speech_s - held_by >= MIN_REQUEST_SPEECH_S:
                end = self._steer_with(heard.samples, wake_at, capture_s)
                if end is not None:
                    return end
                self._barge_later(heard.samples, capture_s, wake_at)
                self._stop_songs()  # the owner took over: no song from the chat plays on
        elif heard is None:
            self._muted = True
            self._stop_songs()
        return None

    def _barge_later(self, samples: NDArray[np.int16], capture_s: float, wake_at: float) -> None:
        """Keep a request heard over Jarvis to be answered next: the request in flight ends."""
        self._barged_request = (samples, capture_s)
        self._barged_at = wake_at

    def _steer_with(  # ruff: ignore[unused-self] - `VoiceSteer` overrides it
        self, samples: NDArray[np.int16], wake_at: float, capture_s: float
    ) -> SteerEnd | None:
        """Take words said over the request in flight into it, as `VoiceSteer` decides.

        None: the words are a request of their own, answered next, and the request in flight
        ends, as before steering (and while no request takes words).
        """
        del samples, wake_at, capture_s
        return None

    def _open_steering(self, origin: Origin, *, overlap: bool) -> None:
        """Let the request now in flight take words said over it; `origin` says whose it is.

        `overlap` is its `pc_overlap`: words heard with that mark when the request lacks it are a
        request of their own, so they keep the refusals it brings.
        """
        with self._steer_lock:
            self._steerable, self._steer_origin, self._steer_overlap = True, origin, overlap

    def _close_steering(self) -> None:
        """Take no more words into the request in flight: from now, they are their own request."""
        with self._steer_lock:
            self._steerable = False

    def _add_steer(self, steering: Steering) -> bool:
        """Have the request in flight take `steering` at its next step; False once it ended."""
        with self._steer_lock:
            if not self._steerable:
                return False
            self._steers.append(steering)
            self._steer_added.set()
            return True

    def _take_steers(self) -> list[Steer]:
        """Hand the agent the words said over its request, once (the agent's `steer` hook)."""
        with self._steer_lock:
            taken, self._steers = self._steers, []
            self._steer_added.clear()
        return [steering.steer for steering in taken]

    def _steering(self) -> bool:
        """Whether words said over the request wait for its agent (the `steering` hook)."""
        with self._steer_lock:
            return bool(self._steers)

    def _until_heard(self) -> bool:
        """Wait until the reply has played, or words said over it wait; True for those.

        It is the agent's `until_heard` hook, asked once a reply is written: a request whose
        reply is still playing can still be steered. Held speech (a wake word over it) counts as
        playing. False once the request is cancelled.
        """
        while not self._cancelled():
            if self._steering():
                return True
            if not self._speaker.busy:
                return self._steering()
            self._steer_added.wait(STEER_POLL_S)
        return False

    def _answer_late_steers(self) -> None:
        """Answer the words said over the last request that it ended before taking, on their own."""
        with self._steer_lock:
            late, self._steers = self._steers, []
            self._steer_added.clear()
        for steering in late:
            log.info(
                "words said over a request came as it ended: answered as a request of their own"
            )
            steering.fallback()

    def _hear_over_held(
        self,
        frames: Iterator[NDArray[np.int16]],
        spoken: Sequence[NDArray[np.int16]] | None = None,
    ) -> Utterance | None:
        """Hear a request while the speech is held; None when the owner's dictation took it.

        `spoken` is speech that held it, the start of the request; else the wake word's lead.
        """
        prewarm = logfiles.carrying(self._prewarm)
        threading.Thread(target=prewarm, name="jarvis-prewarm", daemon=True).start()
        chiming = threading.Thread(target=self._chime, name="jarvis-chime", daemon=True)
        chiming.start()
        started = time.perf_counter()
        if spoken is None:
            lead_frames, lead = with_lead(self._wake, frames)
        else:
            lead_frames, lead = itertools.chain(spoken, frames), 0
        held_s = len(spoken) * FRAME_S if spoken is not None else 0.0  # not yet a request
        dictated = [False]

        def until_dictation() -> Iterator[NDArray[np.int16]]:
            for frame in lead_frames:
                if self._dictating() is True:
                    dictated[0] = True
                    return
                yield frame

        timeout_s = min(self._cfg.no_speech_timeout_s, RESUME_AFTER_S)
        cfg = self._cfg.model_copy(update={"no_speech_timeout_s": timeout_s})
        heard = self._capture_request(
            until_dictation(), cfg, lead=lead, min_speech_s=MIN_REQUEST_SPEECH_S + held_s
        )
        chiming.join()
        if dictated[0]:
            self._note_dictation_ignored(
                "a request said over Jarvis", reason="dictation started mid-request"
            )
            return None
        log.debug("heard over the held speech in %.2f s", time.perf_counter() - started)
        return heard

    def _echo_over_owner_reply(self, wake_at: float) -> bool:
        """Give the PC stream a chance to identify a mic wake as an echo before stopping speech."""
        if self._pc is None or self._reply_origin is not Origin.OWNER_SPEECH:
            return False
        self._pc_woke.clear()
        if not same_wake(self._pc_wake_at, wake_at):
            self._pc_woke.wait(PC_ECHO_WAIT_S)
        return same_wake(self._pc_wake_at, wake_at)

    def _heard_over_speech(self, frame: NDArray[np.int16]) -> bool:
        wake = self._wake
        return wake.heard_over_speech(frame) if isinstance(wake, OverSpeech) else wake.heard(frame)

    def _note_closest_miss(self) -> None:
        """Log the best wake score Jarvis's speech drowned, so a missed barge-in can be told."""
        if not isinstance(self._wake, OverSpeech):
            return
        missed = self._wake.closest_miss()
        if missed is not None and self._barged_at is None:
            log.debug("no wake word while speaking; the closest was %s", missed)

    def _end_speaking(self) -> None:
        """Wait for the speech to finish (or be spoken over), then put the mic back to rest.

        A failed speech raises the speaker's `AudioError` once the mic is back to rest.
        """
        try:
            self._speaker.wait()
        finally:
            with self._watch_lock:
                watching = self._watcher
                if watching is not None:
                    watcher, done = watching
                    done.set()
                    watcher.join()
                    self._watcher = None
            if watching is not None:
                self._note_closest_miss()
            if self._barged_at is None:
                # Jarvis's own voice is in what the mics heard meanwhile; after a barge-in the
                # owner's request follows the wake word, so nothing is dropped then.
                self._mic.drain()
                self._wake.reset()
                pc = self._pc
                if pc is not None and not self._cfg.pc_audio_apps:
                    pc.audio.drain()

    def _cancelled_once_heard(self) -> bool:
        """Say whether the request must stop, once a request said over the speech is heard out.

        It is the agent's `cancelled` hook: while a watcher (the microphone's, or PC audio's over
        a reply to PC audio) holds the speech to hear what follows the wake word, the agent waits
        here, so it takes no step before it knows whether it must stop or take words that steer
        it. Only the agent's own thread calls it, never a watcher.
        """
        with self._hearing, self._pc_hearing:
            return self._cancelled()
