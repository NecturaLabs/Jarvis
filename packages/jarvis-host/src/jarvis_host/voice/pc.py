"""Listening to PC audio: its wake word, the requests said in it and answering them."""

import contextlib
import functools
import itertools
import logging
import math
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jarvis.policy import Origin
from jarvis.shortcuts import Reach
from jarvis_host import modes
from jarvis_host.audio import NotesDetections
from jarvis_host.voice.capture import (
    capture_utterance,
    same_wake,
    why_no_request,
    with_lead,
)
from jarvis_host.voice.constants import (
    FRAME_S,
    MIN_REQUEST_SPEECH_S,
    NO_SPEECH,
    PAUSED_POLL_S,
    PC_PROMPT_WAIT_S,
    RESUME_AFTER_S,
    State,
)
from jarvis_host.voice.parts import (
    HearingSource,
    PcListener,
    PcRequest,
)
from jarvis_host.voice.serve import VoiceServe
from jarvis_host.voicelibrary import Recording

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    import numpy as np
    from numpy.typing import NDArray

    from jarvis_host.voicelibrary import RequestEnd


log = logging.getLogger(__name__)


@dataclass(slots=True)
class _PcCapture:
    generation: int
    blocked: bool = False


class VoicePc(VoiceServe):
    """Listens to PC audio beside the microphone and answers the requests said in it."""

    # The recording of PC audio's activation being captured, for the voice library: opened,
    # filled and handed on or kept on the PC-audio watcher's thread alone (`_open_pc_recording`).
    _pc_recording: Recording | None = None

    def set_pc_listener(self, pc: PcListener | None) -> None:
        """Attach or detach the PC input. The caller owns and closes its devices."""
        if pc is not None and self._library is not None and isinstance(pc.wake, NotesDetections):
            pc.wake.note_detections()
        with self._pc_frames:
            previous, self._pc = self._pc, pc
            self._pc_mute.enable(enabled=pc is not None)
            if pc is None and previous is not None:
                self._forget_pc_audio(previous.hearing)
        self._pc_changed.set()

    def _watch_pc(self, should_stop: Callable[[], bool]) -> None:
        """Follow the attached PC listener until replaced or stopped."""
        while not should_stop():
            self._pc_changed.clear()
            pc = self._pc
            if pc is None:
                if should_stop():
                    return
                self._pc_changed.wait()
                continue
            log.info("listening to PC audio")
            try:
                self._watch_sessions(
                    pc, lambda current=pc: should_stop() or self._pc is not current
                )
            except Exception:
                log.exception("listening to PC audio failed; starting again")
                self._pc_changed.wait(self._pc_retry_s)
            else:
                if not self._live_pc:
                    return
                if self._pc is pc:
                    self._pc_changed.wait(self._pc_retry_s)

    def _watch_sessions(self, pc: PcListener, should_stop: Callable[[], bool]) -> None:
        """Watch a listener's streams in turn, holding none while paused or muted."""
        with contextlib.closing(pc.audio.sessions()) as sessions:
            while self._resumed(should_stop):
                session = next(sessions, None)
                if session is None:
                    return
                # Both closed as the stream ends, so what `_heard` holds goes then, not later.
                with (
                    contextlib.closing(session),
                    contextlib.closing(self._heard(pc.hearing, session, should_stop)) as frames,
                ):
                    if self._watch_session(pc, frames, should_stop):
                        return

    def _resumed(self, should_stop: Callable[[], bool]) -> bool:
        """Wait while Jarvis is paused or PC audio muted; return False once it is stopping."""
        waiting = threading.Event()
        while self._pc_off() and not should_stop():
            waiting.wait(PAUSED_POLL_S)
        return not should_stop()

    def _heard(
        self,
        hearing: HearingSource | None,
        frames: Iterator[NDArray[np.int16]],
        stopped: Callable[[], bool] = lambda: False,
    ) -> Generator[NDArray[np.int16]]:
        """Pass on each PC frame, handing it to `hearing` and the echo check's ring too.

        Jarvis's own voice plays through the PC (all of it, when every output is listened to),
        so `hearing` hears nothing while it speaks, and with every output listened to the ring
        keeps silence then. A pause drops whatever both hold, and the end of the stream the
        recall. The ring and the copies taken from it outlive the stream by `RING_S` (`end`), so
        a microphone request that echoes a call's last words is still checked, and then go
        (`PcEcho.expire`, from `_listen`). A plain loop, so closing this leaves `frames` open.
        """
        paused = False
        echo = self._pc_echo
        lead_in = self._pc_lead_in()  # a lead-in is one stream's unbroken run of frames
        try:
            for frame in frames:
                with self._pc_frames:
                    if stopped():
                        return
                    if self._pc_off():
                        if not paused:
                            self._forget_pc_audio(hearing)
                            paused = True
                    else:
                        paused = False
                        lead_in(frame)  # the voice library's wake recordings
                        busy = self._speaker.busy
                        if hearing is not None and hearing.wants and not busy:
                            hearing.feed(frame)
                        if echo is not None:
                            echo.feed(frame, quiet=busy and not self._cfg.pc_audio_apps)
                yield frame
        finally:
            if not paused and self._pc_off():
                # The pause came after the last frame was kept and the watcher stopped on it, so
                # the loop above never saw it: what that frame left goes now, not at `end`'s expiry.
                self._forget_pc_audio(hearing)
            if hearing is not None:
                # A listen that runs goes on with the next stream's frames.
                hearing.forget_recall()
            if echo is not None:
                echo.end()

    def _pc_lead_in(self) -> Callable[[NDArray[np.int16]], None]:
        """Empty the PC ring of lead-in frames, and return what adds a frame to it (or nothing)."""
        ring = self._pc_ring
        if ring is None:
            return lambda _frame: None
        ring.clear()
        return ring.append

    def _forget_pc_audio(self, hearing: HearingSource | None) -> None:
        """Drop what `hearing` and the echo check's ring hold (Jarvis paused, or PC audio muted)."""
        if hearing is not None:
            hearing.forget()
        if self._pc_echo is not None:
            self._pc_echo.forget()
        if self._pc_ring is not None:
            self._pc_ring.clear()

    def _watch_session(
        self, pc: PcListener, frames: Iterator[NDArray[np.int16]], should_stop: Callable[[], bool]
    ) -> bool:
        """Capture PC-audio requests independently of the loop that answers them."""
        pc.wake.reset()
        blocked = False
        for frame in frames:
            if should_stop():
                return True
            if self._pc_off():
                return False  # the stream's recorders close; none is opened until resume
            state = self.state
            if self._pc_answer_window(pc, frame, state):
                blocked = True
                continue
            if blocked:
                pc.wake.reset()
                blocked = False
            if not pc.wake.heard(frame):
                continue
            wake_at = self._clock()
            self._open_pc_recording(pc, wake_at)
            self.note_pc_wake(wake_at)
            log.debug("wake word in PC audio")  # the detector logged it, with its score, at INFO
            mic = self._mic_wake
            if (
                state in {State.CAPTURE, State.TRANSCRIBE}
                and mic is not None
                and same_wake(mic.at, wake_at)
            ):
                log.info("PC audio matched the wake word already captured by the microphone")
                continue
            if self._pc_capture_blocked(state):
                continue
            self._pc_capture_at = wake_at
            self._pc_capture_ended.clear()
            try:
                self._capture_pc(pc, frames, wake_at, barge=self._pc_can_interrupt(state))
            finally:
                self._pc_capture_at = None
                self._pc_captured_at = self._clock()
                self._pc_capture_ended.set()  # after the request is queued, if it was
        return False

    def _open_pc_recording(self, pc: PcListener, wake_at: float) -> None:
        """Start the recording of PC audio's activation at `wake_at`, when the library is on.

        Its lead-in is the ring of the stream's last frames (`_heard`); one still open is kept.
        """
        if self._library is None:
            return
        self._close_pc_recording()
        wake = pc.wake
        apps = self._cfg.pc_audio_app_names
        self._pc_recording = Recording(
            "pc",
            [] if self._pc_ring is None else list(self._pc_ring),
            detection=wake.take_detection() if isinstance(wake, NotesDetections) else None,
            wake_at=wake_at,
            app=apps[0] if len(apps) == 1 else None,
            origin=Origin.PC_AUDIO.value,
        )

    def _pc_recorded(
        self, wake_at: float, frames: Iterator[NDArray[np.int16]]
    ) -> Iterator[NDArray[np.int16]]:
        """Pass on `frames`, each one read also kept as the PC activation's request recording."""
        recording = self._pc_recording
        if recording is not None and recording.wake_at != wake_at:
            recording = None
        for frame in frames:  # a plain loop: closing this closes nothing else
            if recording is not None:
                recording.request.append(frame)
            yield frame

    def _close_pc_recording(self, outcome: RequestEnd | None = None) -> None:
        """Keep the PC activation's recording that no request took (or `outcome` says why)."""
        recording, self._pc_recording = self._pc_recording, None
        if recording is None or self._library is None:
            return
        if outcome is not None:
            recording.outcome = outcome
        self._library.keep(recording)

    def _pc_can_interrupt(self, state: State) -> bool:
        """Allow named app streams to interrupt a PC reply or announcement."""
        return (
            state is State.SPEAK
            and self._cfg.barge_in
            and bool(self._cfg.pc_audio_apps)
            and self._speaker.busy
            and self._speaker.interruptible
            and self.state is State.SPEAK
            and self._reply_origin is not Origin.OWNER_SPEECH
        )

    def _pc_capture_blocked(self, state: State) -> bool:
        """Exclude Jarvis's own playback in all-output mode."""
        return not self._cfg.pc_audio_apps and state is not State.IDLE

    def _pc_answer_window(self, pc: PcListener, frame: NDArray[np.int16], state: State) -> bool:
        """Count PC speech that could be mistaken for the owner's follow-up."""
        if state is not State.FOLLOW_UP:
            return False
        if pc.vad.speech_probability(frame) >= self._cfg.vad_threshold:
            self._pc_speech += 1
        return True

    def _capture_pc(
        self,
        pc: PcListener,
        frames: Iterator[NDArray[np.int16]],
        wake_at: float,
        *,
        barge: bool = False,
        prompted: bool = False,
    ) -> None:
        """Take a request said in PC audio after its wake word, and queue it for the loop.

        While the loop is idle the chat is told PC audio's wake word was heard (`_note_pc`), and
        that nothing runs if no request came of it. The loop's own state is left alone: only its
        thread moves it.
        """
        chimes = not prompted and self._pc_wake_chimes(wake_at)
        shown = self._note_pc(State.CAPTURE)
        if chimes:  # its own thread, so no frame of the request is missed; or a line, no name
            threading.Thread(target=self._pc_wake_ack, name="jarvis-chime", daemon=True).start()
        handed = False
        try:
            if not prompted and self._pc_may_steer():
                # Said over a request PC audio began: its speech and work wait to hear it out.
                with self._held_for_pc() as steered:
                    handed = self._take_pc_request(
                        pc, frames, wake_at, barge=barge, prompted=prompted, steered=steered
                    )
            else:
                handed = self._take_pc_request(pc, frames, wake_at, barge=barge, prompted=prompted)
        finally:
            if self._pc_recording is not None and self._pc_recording.wake_at == wake_at:
                self._close_pc_recording()  # the activation ended without a request: cut off
            if shown and not handed:
                self._note_pc(State.IDLE)

    def _pc_wake_chimes(self, wake_at: float) -> bool:
        """Whether PC audio's wake word gets the wake chime, as at the microphone (2026-12-02).

        Never for a wake word the microphone is serving already, which chimed; otherwise as
        `_pc_may_chime` says.
        """
        mic = self._mic_wake
        if mic is not None and same_wake(mic.at, wake_at):
            return False
        return self._pc_may_chime()

    def _pc_may_chime(self) -> bool:
        """Whether a cue for PC audio may play now, checked as the microphone's wake word is.

        Only while the loop is idle (a busy one plays the heard cue once it takes the request),
        Jarvis is not paused nor PC audio muted, the screen lets requests in, the owner is not
        dictating and no update holds requests out; and not while every PC output is listened to,
        where the cue itself would be captured as PC audio. A cue would otherwise tell whoever is
        talking through the PC that Jarvis heard its name where it takes nothing.
        """
        if self.state is not State.IDLE or not self._cfg.pc_audio_apps or self._pc_off():
            return False
        if self._locked() or self._dictating() is True:
            return False
        with modes.voice_request() as admitted:
            return admitted

    def _note_pc(self, state: State) -> bool:
        """Audit a move of PC audio's own capture while the loop is idle; whether it was."""
        if self._audit is None or self.state is not State.IDLE:
            return False
        self._audit.record("voice_state", state=state.value, origin=Origin.PC_AUDIO.value)
        return True

    def _take_pc_request(  # ruff: ignore[too-many-parameters] - the capture and how it is taken
        self,
        pc: PcListener,
        frames: Iterator[NDArray[np.int16]],
        wake_at: float,
        *,
        barge: bool,
        prompted: bool,
        steered: list[bool] | None = None,
    ) -> bool:
        """`_capture_pc`'s work; whether the loop now has it (a request, or a greeting).

        A request carries its activation's recording (`PcRequest.recording`), for the library.
        With `steered` (`_held_for_pc`), the words may steer the request PC audio began
        (`_pc_steer`); the flag is set when they do, and they are heard for no longer than
        `RESUME_AFTER_S` after the wake word, as over the owner's held speech.
        """
        threading.Thread(target=self._prewarm, name="jarvis-prewarm", daemon=True).start()
        capture = _PcCapture(self._pc_generation)
        tapped = self._pc_tap(pc, frames, capture)
        tap, lead = (tapped, 0) if prompted else with_lead(pc.wake, tapped)
        tap = self._pc_recorded(wake_at, tap)  # the request recording: every frame read
        cfg = self._cfg
        if steered is not None:
            timeout_s = min(cfg.no_speech_timeout_s, RESUME_AFTER_S)
            cfg = cfg.model_copy(update={"no_speech_timeout_s": timeout_s})
        wake_window_s = 0.0 if lead else cfg.no_speech_timeout_s
        heard = capture_utterance(tap, pc.vad, cfg, lead_frames=lead, wake_window_s=wake_window_s)
        if not capture.blocked:
            pc.wake.reset()
        if self._pc_off():
            why = "Jarvis was paused" if self._paused() else "PC audio was muted"
            log.info("dropped a PC audio request: %s meanwhile", why)
            return False
        if capture.generation != self._pc_generation:
            log.info("dropped a PC audio request: listening restarted meanwhile")
            return False
        if capture.blocked:
            return False
        if (
            heard.reason == NO_SPEECH
            and not prompted
            and self.state is State.IDLE
            and self._pc_heard.empty()
        ):
            log.info("a wake word in PC audio came alone: asking")
            self._prompt_pc(pc, frames, wake_at, capture.generation)
            return True
        if heard.samples is None or heard.speech_s < MIN_REQUEST_SPEECH_S:
            log.info("dropped a PC audio request: %s", why_no_request(heard))
            self._close_pc_recording("no_request")
            if self._cues_on() and self._pc_may_chime():
                # As at the microphone: nothing was taken. Its own thread, so the watcher reads on.
                threading.Thread(
                    target=self._chime, args=("dropped",), name="jarvis-chime", daemon=True
                ).start()
            return False
        recording, self._pc_recording = self._pc_recording, None
        request = PcRequest(heard.samples, wake_at, capture.generation, recording=recording)
        return self._hand_on_pc(request, barge=barge, steered=steered)

    def _hand_on_pc(self, request: PcRequest, *, barge: bool, steered: list[bool] | None) -> bool:
        """Have the request PC audio began take the words, or queue them; whether either was done.

        With `steered` (`_held_for_pc`) they may steer it, and the flag says they did. Queued over
        a reply to PC audio (`barge`), they stop it.
        """
        if not self._pc_mute.heard_since(request.wake_at):
            return False
        unrecorded = replace(request, recording=None)  # kept once steering took it
        if steered is not None and self._pc_steer(request, lambda: self._requeue_pc(unrecorded)):
            steered[0] = True
            return True
        if barge and not self._pc_heard.full() and self._pc_can_interrupt(self.state):
            log.info("PC-audio request spoke over Jarvis")
            self.hush()
        queued = self._queue_pc(request)
        if not queued:
            self._keep_pc_unanswered(request)
        return queued

    def _pc_tap(
        self, pc: PcListener, frames: Iterator[NDArray[np.int16]], capture: _PcCapture
    ) -> Iterator[NDArray[np.int16]]:
        """Feed a capture without missing PC speech in an answer window."""
        for frame in frames:
            state = self.state
            if (
                self._pc_answer_window(pc, frame, state)
                or self._pc_off()
                or self._should_stop()
                or capture.generation != self._pc_generation
            ):
                capture.blocked = True
                return
            # The frame that ends the capture still goes to the wake model, as the watcher feeds
            # it: it may be part of a wake word the microphone heard first (it marks that request).
            if pc.wake.heard(frame):
                self.note_pc_wake(self._clock())
            if self._pc_capture_blocked(state):
                capture.blocked = True
                return
            yield frame

    def _requeue_pc(self, request: PcRequest) -> None:
        """Queue words PC audio said over its request, which ended before it took them."""
        if not self._queue_pc(request):
            log.info("dropped words PC audio said over its request: it ended meanwhile")

    def _queue_pc(self, request: PcRequest) -> bool:
        if request.generation != self._pc_generation or not self._pc_mute.heard_since(
            request.wake_at
        ):
            return False
        try:
            self._pc_heard.put_nowait(request)
            self._pc_queued_at = request.wake_at
        except queue.Full:
            log.warning("dropped a PC audio request: the request queue is full")
            return False
        return True

    def _prompt_pc(
        self, pc: PcListener, frames: Iterator[NDArray[np.int16]], wake_at: float, generation: int
    ) -> None:
        """Have the loop answer a bare wake word aloud, then take the request said after it."""
        answered = threading.Event()
        if not self._queue_pc(PcRequest(None, wake_at, generation, answered=answered)):
            return
        # Keep monitoring the stream while the greeting waits its turn, in case the owner
        # starts a request before the loop can greet the caller.
        until = time.monotonic() + PC_PROMPT_WAIT_S
        early: deque[NDArray[np.int16]] = deque(maxlen=math.ceil(PC_PROMPT_WAIT_S / FRAME_S))
        while not answered.is_set():
            if self._pc_off() or self._should_stop() or generation != self._pc_generation:
                answered.set()
                return
            if time.monotonic() >= until:
                answered.set()
                log.info("the PC audio greeting timed out while waiting for the loop")
                return
            frame = next(frames, None)
            if frame is None:
                answered.set()
                return
            if pc.wake.heard(frame):  # a microphone wake now is its echo (`_heard_on_pc`)
                self.note_pc_wake(self._clock())
            if answered.is_set():
                early.append(frame)
                break
            if not self._pc_answer_window(pc, frame, self.state) and self._cfg.pc_audio_apps:
                early.append(frame)
        if not self._locked() and generation == self._pc_generation:
            self._capture_pc(pc, itertools.chain(early, frames), wake_at, prompted=True)

    def _answer_pc(self, request: PcRequest) -> None:
        answered = request.answered
        if request.samples is None:  # a bare wake word: ask, and the watcher takes what follows
            if answered is not None and answered.is_set():
                return
            self.state = State.SPEAK
            try:
                self._greet(owner=False)
                self._speaker.wait()
            finally:
                self.state = State.IDLE
                if answered is not None:
                    answered.set()
            return
        self._answer(
            request.samples,
            Origin.PC_AUDIO,
            wake_at=request.wake_at,
            commands=Reach.ANY,
            recording=request.recording,
        )

    def _serve_queued_pc(self) -> bool:
        if self._pc_heard.empty():
            return False
        with modes.voice_request() as admitted:
            if not admitted:
                return False
            request = self._pc_heard.get_nowait()
            if not self._pc_mute.heard_since(request.wake_at):
                muted = self._pc_mute.on
                why = "PC audio was muted meanwhile" if muted else "listening was interrupted"
                log.info("dropped a PC audio request: %s", why)
                if request.answered is not None:
                    request.answered.set()
                if muted:
                    self._discard_pc_requests(why, keep=False)
                return True
            if request.generation != self._pc_generation:
                self._keep_pc_unanswered(request)
                return True
            if self._ignored_while_locked("a PC-audio request"):
                self._keep_pc_unanswered(request)
                if request.answered is not None:
                    request.answered.set()
                return True
            self._serve(functools.partial(self._answer_pc, request), "pc")
        self._mic.drain()
        return True
