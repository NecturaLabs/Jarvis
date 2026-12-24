"""Taking a request: after the wake word, transcribed, handed to the agent and answered."""

import logging
import threading
import time
from typing import TYPE_CHECKING

from jarvis import logfiles
from jarvis.hooks import Hooks
from jarvis.policy import Origin
from jarvis.shortcuts import Reach
from jarvis_host import announce
from jarvis_host.audio import (
    RATE,
    AudioError,
    is_phantom,
)
from jarvis_host.audioerror import SpeechServerError
from jarvis_host.levels import levels
from jarvis_host.voice.acknowledge import VoiceAcknowledge
from jarvis_host.voice.capture import (
    keep_for_debugging,
    why_no_request,
    with_lead,
)
from jarvis_host.voice.constants import (
    MIN_REQUEST_SPEECH_S,
    NO_SPEECH,
    STILL_WAITING,
    UNHEARD,
    WAKING,
    State,
)
from jarvis_host.voice.parts import (
    MicWake,
    Transcription,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    import numpy as np
    from numpy.typing import NDArray

    from jarvis_host.schedule import Outcome
    from jarvis_host.voicelibrary import Recording, RequestEnd

log = logging.getLogger(__name__)


def _untold(_session: str) -> None:
    """Hear nothing of the session a request is kept in."""


class VoiceRequest(VoiceAcknowledge):
    """Captures a request after the wake word, transcribes it and hands it to the agent."""

    def handle_wake(
        self,
        wake_at: float | None = None,
        heard: tuple[NDArray[np.int16], float] | None = None,
        *,
        barged_in: bool = False,
    ) -> None:
        """Capture one request after the wake word (heard at `wake_at`) and answer it.

        `heard` is a request already heard over Jarvis's held speech, and how long that took.
        A request that began as a `barged_in` over Jarvis's own speech takes no plain command:
        "Jarvis, stop" there means stop talking.
        """
        commands = Reach.NONE if barged_in else Reach.ANY
        wake_at = self._clock() if wake_at is None else wake_at
        wake = MicWake(wake_at)
        self._mic_wake = wake
        self._cue_at = None  # set by this request's own chime, if it gets one
        try:
            if heard is None:
                self._capture_mic(wake_at, commands)
            else:
                samples, capture_s = heard
                self._answer(
                    samples,
                    wake_at=wake_at,
                    capture_s=capture_s,
                    commands=commands,
                )
        finally:
            self._close_recording(wake_at)  # the activation is over, however it ended
            self._mic_wake = None
            self._end_clip(wake.outcome, wake_at)

    def _capture_mic(self, wake_at: float, commands: Reach = Reach.NONE) -> None:
        threading.Thread(
            target=logfiles.carrying(self._warm_and_read_ahead),
            args=(wake_at,),
            name="jarvis-prewarm",
            daemon=True,
        ).start()
        # The chime plays while the request is already being heard: words said right after the
        # wake word are kept. Measured: Silero rates the chime far below speech, and it does not
        # change what Whisper hears even at full level over the first words.
        self._cue_at = None
        line = self._start_wake_ack()  # or a spoken line in its place
        self.state = State.CAPTURE
        started = time.perf_counter()
        frames, lead = with_lead(self._wake, self._mic.frames())
        frames = self._recorded(wake_at, frames)  # the request recording: every frame read
        listen, greet_s = self._cfg, self._cfg.wake_greeting_s
        if line is not None:
            # The line's sound is cut from what is heard, the wait for the request is that much
            # longer, and no greeting follows: the line was one. Words said over it are lost.
            frames, greet_s = line.cut(frames), 0.0
            listen = listen.model_copy(
                update={"no_speech_timeout_s": listen.no_speech_timeout_s + line.seconds}
            )
        greets = 0 < greet_s < listen.no_speech_timeout_s
        first = listen.model_copy(update={"no_speech_timeout_s": greet_s}) if greets else None
        heard = self._hear_request(frames, lead, first or listen)
        if greets and heard is not None and heard.samples is None and heard.reason == NO_SPEECH:
            # The wake word came alone and the owner is waiting to be answered: say so aloud,
            # then hear the request without another wake word. Words begun as the greeting
            # starts are drained with its echo.
            log.info("a wake word came alone: greeting")
            self._greet()
            if self._silent():  # spoken over: the loop takes the new wake word
                self.state = State.IDLE
                return
            self.state = State.CAPTURE
            started = time.perf_counter()
            heard = self._hear_request(self._recorded(wake_at, self._mic.frames()), 0, self._cfg)
        if heard is None:
            self.state = State.IDLE
            return
        if heard.samples is None or heard.speech_s < MIN_REQUEST_SPEECH_S:
            log.info("wake without a request (%s)", why_no_request(heard))
            self._note_wake_end("no_request")
            if self._cues_on() and not self._silent():
                self._chime("dropped")  # the owner hears that nothing was taken
            self.state = State.IDLE
            return
        self._answer(
            heard.samples,
            wake_at=wake_at,
            capture_s=time.perf_counter() - started,
            commands=commands,
        )

    def _warm_and_read_ahead(self, wake_at: float) -> None:
        """Warm the model and the speech model, then have the model read the request's start.

        Only at the microphone's wake word, which the loop takes while no request runs: a
        request in flight holds the agent, which then reads nothing ahead (#91).
        """
        got: list[bool | None] = []
        self._read_ahead = (wake_at, got)
        self._prewarm()
        try:
            got.append(self._prime())
        except Exception:
            log.exception("the model could not read the request's start ahead")
            got.append(False)

    def _primed(self, wake_at: float | None) -> bool | None:
        """Whether the model read ahead the start of the request woken at `wake_at`.

        None when no read-ahead ended for it, or it had nothing new to read.
        """
        ahead = self._read_ahead
        if wake_at is None or ahead is None or ahead[0] != wake_at or not ahead[1]:
            return None
        return ahead[1][0]

    def _answer(
        self,
        samples: NDArray[np.int16],
        *,
        wake_at: float | None = None,
        capture_s: float = 0.0,
        follow_up: bool = False,
        commands: Reach = Reach.NONE,
    ) -> None:
        """Transcribe one captured request and speak the agent's reply.

        A `follow_up` request (heard without the wake word) that cannot be made out is dropped
        without a word: it may not have been meant for Jarvis. `commands` is how far the way it
        was heard lets it take a plain command (`Hooks.commands`). With the voice library on, the
        activation's recording is labelled with what was heard and how it ended; the activation's
        end keeps it. One the owner muted the microphone during is dropped, not acted on.
        """
        self._reply_origin = Origin.OWNER_SPEECH
        # A follow-up without the keyword has none.
        kept = None if wake_at is None else self._recordings.get(wake_at)
        if self._mic_muted():
            log.info("dropped a request: the microphone was muted while it was said")
            self._ended(kept, "cut_off")
            self._reply_origin = None
            return
        try:
            self._reply(
                samples,
                wake_at=wake_at,
                capture_s=capture_s,
                follow_up=follow_up,
                commands=commands,
                kept=kept,
            )
        finally:
            self._reply_origin = None

    def _ended(self, kept: Recording | None, outcome: RequestEnd) -> None:
        """Note how a request ended, for its wake clip and its recording in the voice library."""
        self._note_wake_end(outcome)
        if kept is not None:
            kept.outcome = outcome

    def _reply(  # ruff: ignore[too-many-parameters] - the capture's timing and how it was heard
        self,
        samples: NDArray[np.int16],
        *,
        wake_at: float | None,
        capture_s: float,
        follow_up: bool = False,
        commands: Reach = Reach.NONE,
        kept: Recording | None = None,
    ) -> None:
        spoken = self._speaks()  # a spoken line, once the request is taken, in the chime's place
        if self._cues_on() and not spoken and not follow_up:
            # Taken: a soft falling chime while the request is made out and answered, so the
            # owner is not left wondering whether it was heard. Speech waits for it to end. Not
            # in the follow-up window, where speech that cannot be made out is dropped without
            # a sound.
            self._chiming = threading.Thread(
                target=self._chime, args=("heard",), name="jarvis-chime", daemon=True
            )
            self._chiming.start()
        self.state = State.TRANSCRIBE  # after the chime starts: the move is written to the log
        log.debug("levels: %s", levels(samples).summary())
        heard_at = time.perf_counter(), time.monotonic()
        started = heard_at[0]
        self._speaker.take_first_audio()  # a greeting before the request is not its answer
        self._transcription = Transcription(
            samples.size / RATE,
            self._early.runs if self._cfg.transcribe_early else 0,
            self._speech_cached(),
            self._primed(wake_at),
        )
        try:
            early = self._early.take(samples)
            text = self._transcribe(samples) if early is None else early
        except AudioError as exc:
            log.warning("transcription failed: %s", exc)
            self._say_transcription_failed(exc, follow_up=follow_up)
            return
        stt_s = time.perf_counter() - started
        if kept is not None:
            kept.text = text
        recording = keep_for_debugging(samples)
        if is_phantom(text):
            log.info("ignored a phantom or empty transcript (%d characters)", len(text))
            self._ended(kept, "no_request")
            return
        if not text:
            self._ended(kept, "no_request")
            if not follow_up:
                self._say("I didn't catch that.")
                self._answered = True
            return
        log.info("heard a request (%d characters)", len(text))
        started = time.perf_counter()
        agent_s = self._think(
            text,
            Origin.OWNER_SPEECH,
            input_recording="" if recording is None else recording.name,
            commands=commands,
            taken=spoken,
            session=_untold if kept is None else kept.kept_in,
        )
        if not (self._cancelled() or self._muted):
            self._ended(kept, "answered")
        # A reply that said nothing (the owner asked for quiet) opens no follow-up window.
        self._answered = not (self._cancelled() or self._muted or self._said_nothing)
        first = self._first_words
        first_audio = self._speaker.take_first_audio()
        log.debug(
            "timing: capture %.2f s, transcription %.2f s, first words after %s, agent %.2f s, "
            "done speaking after %.2f s",
            capture_s,
            stt_s,
            "-" if first is None else f"{first - started:.2f} s",
            agent_s,
            time.perf_counter() - started,
        )
        self._record_timing(
            (capture_s, stt_s, agent_s),
            heard_at=heard_at,
            first=(first, first_audio),
            wake_at=wake_at,
            follow_up=follow_up,
            early=early is not None,
        )

    def _say_transcription_failed(self, exc: AudioError, *, follow_up: bool) -> None:
        """Say that a request got no words.

        What the speech server did not hear is lost, so it is said in the follow-up window too, and
        no window follows: nothing could hear in it.
        """
        unheard = isinstance(exc, SpeechServerError)
        if follow_up and not unheard:
            return
        self._arm_failed()
        self._play_failed()
        self._say(UNHEARD if unheard else "I couldn't make that out.")
        self._answered = not unheard

    def _record_timing(  # ruff: ignore[too-many-parameters] - the request's timings, each its own
        self,
        seconds: tuple[float, float, float],
        *,
        heard_at: tuple[float, float],
        first: tuple[float | None, float | None],
        wake_at: float | None,
        follow_up: bool,
        early: bool = False,
    ) -> None:
        """Audit a spoken request's timing as numbers only (`voice_timing`).

        `seconds` are the capture, transcription and agent seconds; `heard_at` is when the
        capture ended, on `time.perf_counter` and on `time.monotonic` (the speaker's clock);
        `first` is when the first words were queued and when the first sound played, on each;
        `early` says the transcript was made at a pause before the end of speech. What the
        transcription had to work with (`Transcription`) and what the first model call read
        come from the request's own run.
        """
        if self._audit is None:
            return
        capture_s, stt_s, agent_s = seconds
        words_at, audio_at = first
        timing: dict[str, object] = {
            "capture_s": round(capture_s, 3),
            "stt_s": round(stt_s, 3),
            "agent_s": round(agent_s, 3),
            "spoken_s": round(time.perf_counter() - heard_at[0], 3),
            "follow_up": follow_up,
            "stt_early": early,  # the transcript was made at a pause, before the end of speech
        }
        if wake_at is not None and self._cue_at is not None:
            timing["wake_to_cue_ms"] = round((self._cue_at - wake_at) * 1000)
        if words_at is not None:
            timing["first_words_s"] = round(words_at - heard_at[0], 3)
        if audio_at is not None:
            timing["first_audio_s"] = round(audio_at - heard_at[1], 3)
        if self._transcription is not None:
            timing.update(self._transcription.fields(own_run=not early))
        if self._first_call is not None:
            prompt, reused = self._first_call
            timing["first_read_tokens"] = prompt - reused  # what the first call read anew
        self._audit.record("voice_timing", **timing)

    def _think(  # ruff: ignore[too-many-parameters] - request text, provenance and recording
        self,
        text: str,
        origin: Origin,
        steered_by: Collection[str] = (),
        *,
        scheduled: bool = False,
        input_recording: str = "",
        commands: Reach = Reach.NONE,
        taken: bool = False,
        session: Callable[[str], None] = _untold,
    ) -> float:
        """Hand `text` to the agent and speak its reply; return the seconds the agent took.

        `steered_by` is what outside text could have steered it before, and `scheduled` says it
        is a job's (`VoiceAgent.handle`). `input_recording` names a microphone WAV already saved.
        `commands` is how far the way the words were heard lets them take a plain command.
        `taken` says a line once the work is under way (`_say_taken`).
        `session` is told the transcript session the request is kept in (`Hooks.session`).
        Words said over it while it runs steer it (`VoiceSteer`), until its reply has played.
        """
        self.state = State.THINK
        started = time.perf_counter()
        self._first_words = None
        self._saying = ""
        self._answering = False
        self._said_nothing = False
        self._speaker.take_heard()
        playback_errors: list[AudioError] = []
        playback_s = 0.0

        def heard_reply() -> str | None:
            nonlocal playback_s
            began = time.perf_counter()
            try:
                self._speaker.wait()
            except AudioError as exc:
                playback_errors.append(exc)
            playback_s += time.perf_counter() - began
            heard = self._speaker.take_heard()
            # Cut short (spoken over, hushed, paused): only what was heard is kept (ADR 0008).
            cut = self._barged_request is not None or self._silent()
            return " ".join(heard) if cut else None

        self._work_label, self._work_topic, self._told = None, "", False
        self._first_call = None

        def recorded(entry: dict[str, object]) -> None:
            prompt, reused = entry.get("prompt_tokens"), entry.get("reused_tokens")
            if (
                entry.get("event") == "model_call"
                and self._first_call is None
                and isinstance(prompt, int)
                and isinstance(reused, int)
            ):
                self._first_call = (prompt, reused)
            self._work_event(entry)

        self._arm_failed(scheduled=scheduled)
        self._open_steering()
        self._watch_work()
        working = self._working_timer(scheduled=scheduled, taken=self._say_taken if taken else None)
        try:
            reply = self._agent.handle(
                text,
                Hooks(
                    recorded=recorded,
                    waking=lambda: self._cue(WAKING),
                    still_waiting=lambda: self._cue(STILL_WAITING),
                    cancelled=self._cancelled_once_heard,
                    speak=self._utter,
                    play=self._play,
                    hushed=self._silent,
                    making_sound=self._making_sound,
                    hush=self._hush,
                    quiet=self._asked_quiet,
                    input_recording=input_recording,
                    finished=self._finished,
                    heard_reply=heard_reply,
                    answering=self._note_answering,
                    commands=commands,
                    started_slow=self._started_slow,
                    narrate=self.say_progress,
                    session=session,
                    steer=self._take_steers,
                    steering=self._steering,
                    until_heard=self._until_heard,
                ),
                origin,
                steered_by=steered_by,
                scheduled=scheduled,
            )
            if playback_errors:
                raise playback_errors[0]
            if scheduled:
                announce.publish(reply, announce.SCHEDULE)  # the request ran on its own: say so
            if not reply.strip() and self._first_words is None:  # ty: ignore[redundant-condition-strict] - the request callbacks can set _first_words
                self._said_nothing = True
            return time.perf_counter() - started - playback_s
        finally:
            with self._words_lock:
                self._progress_on = False
            if working is not None:
                ladder, done = working
                done.set()
                ladder.join()
            self._work_wake_at = 0.0
            self._close_steering()  # words said from now are a request of their own
            self._end_speaking()

    def _finished(self, outcome: Outcome) -> None:
        self._outcome = outcome
