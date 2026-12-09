"""Taking a request: after the wake word, transcribed, handed to the agent and answered."""

import logging
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis import announce
from jarvis.agent import Hooks
from jarvis.audio import (
    RATE,
    AudioError,
    is_phantom,
)
from jarvis.echo import OVERLAP_S, echo_of
from jarvis.levels import levels
from jarvis.policy import Origin
from jarvis.shortcuts import Reach
from jarvis.voice.acknowledge import VoiceAcknowledge
from jarvis.voice.capture import (
    keep_for_debugging,
    same_wake,
    why_no_request,
    with_lead,
)
from jarvis.voice.constants import (
    MIN_REQUEST_SPEECH_S,
    NO_SPEECH,
    PC_LINK_WAIT_S,
    STILL_WAITING,
    WAKING,
    State,
)
from jarvis.voice.parts import (
    AudioSample,
    MicWake,
    Transcription,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.schedule import Outcome
    from jarvis.voicelibrary import Recording, RequestEnd

log = logging.getLogger(__name__)


def _untold(_session: str) -> None:
    """Hear nothing of the session a request is kept in."""


@dataclass(frozen=True, slots=True)
class _PcBeside:
    """What PC audio did around a microphone request, for its agent call and audit (#86)."""

    overlap: bool  # PC audio played, held the wake word or was captured within `OVERLAP_S`
    wake_gap_s: float | None  # from PC audio's last wake word to this request's; None: none
    echo: str  # what the signal check found: "echo", "none" or "not_run"

    @property
    def played(self) -> bool:
        """Whether the speakers played the request: the signal check found it in PC audio."""
        return self.echo == "echo"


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
        if same_wake(self._pc_wake_at, wake_at):
            wake.echoed = True
        self._sample_audio_at_wake(wake_at)  # a barge-in sampled at its own wake word already
        try:
            if heard is None:
                self._capture_mic(wake_at, commands)
            else:
                samples, capture_s = heard
                self._answer(
                    samples,
                    Origin.OWNER_SPEECH,
                    wake_at=wake_at,
                    capture_s=capture_s,
                    commands=commands,
                )
        finally:
            self._close_recording(wake_at)  # the activation is over, however it ended
            self._mic_wake = None
            self._wake_audio = None
            self._end_clip(wake.outcome, wake_at)

    def _capture_mic(self, wake_at: float, commands: Reach = Reach.NONE) -> None:
        threading.Thread(
            target=self._warm_and_read_ahead, args=(wake_at,), name="jarvis-prewarm", daemon=True
        ).start()
        # The chime plays while the request is already being heard: words said right after the
        # wake word are kept. Measured: Silero rates the chime far below speech, and it does not
        # change what Whisper hears even at full level over the first words.
        self._cue_at = None
        line = self._start_wake_ack(wake_at)  # or a spoken line in its place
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
            if self._heard_on_pc(wake_at):
                # PC audio said it too (a video): no greeting, the rest of the usual wait.
                rest = self._cfg.model_copy(
                    update={"no_speech_timeout_s": self._cfg.no_speech_timeout_s - greet_s}
                )
                heard = self._hear_request(self._recorded(wake_at, self._mic.frames()), 0, rest)
            else:
                # The wake word came alone and the owner is waiting to be answered: say so
                # aloud, then hear the request without another wake word. Words begun as the
                # greeting starts are drained with its echo.
                log.info("a wake word came alone: greeting")
                self._greet()
                if self._silent():  # spoken over: the loop takes the new wake word
                    self.state = State.IDLE
                    return
                self.state = State.CAPTURE
                started = time.perf_counter()
                heard = self._hear_request(
                    self._recorded(wake_at, self._mic.frames()), 0, self._cfg
                )
        if heard is None:
            self.state = State.IDLE
            return
        if heard.samples is None or heard.speech_s < MIN_REQUEST_SPEECH_S:
            log.info("wake without a request (%s)", why_no_request(heard))
            self._note_wake_end("no_request")
            if self._cues_on() and not self._heard_on_pc(wake_at) and not self._silent():
                self._chime("dropped")  # the owner hears that nothing was taken
            self.state = State.IDLE
            return
        self._answer(
            heard.samples,
            Origin.OWNER_SPEECH,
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

    def _taken_as(self, origin: Origin, wake_at: float | None, beside: _PcBeside | None) -> Origin:
        """Return the origin a request is answered as: PC audio when PC audio said it too."""
        if origin is not Origin.OWNER_SPEECH:
            return origin
        if wake_at is not None and self._heard_on_pc(wake_at):
            log.info("the wake word was also in PC audio; treating the request as PC audio")
        elif beside is not None and beside.played:
            log.info("the speakers played this request; treating it as PC audio")
            if wake_at is not None:  # as a wake PC audio heard too, its clip is not kept
                self._drop_clip(wake_at)
        else:
            return origin
        self._reply_origin = Origin.PC_AUDIO
        return Origin.PC_AUDIO

    def _taken_once(
        self,
        origin: Origin,
        samples: NDArray[np.int16],
        wake_at: float | None,
        beside: _PcBeside | None,
    ) -> Origin | None:
        """`_taken_as`, or None when the request is the microphone's copy of a PC capture (#115)."""
        taken = self._taken_as(origin, wake_at, beside)
        if (
            origin is Origin.OWNER_SPEECH
            and taken is Origin.PC_AUDIO
            and self._pc_capture_holds(samples, wake_at)
        ):
            return None
        return taken

    def _pc_capture_holds(self, samples: NDArray[np.int16], wake_at: float | None) -> bool:
        """Whether a PC capture holds this request, taken as PC audio, so only it is answered.

        The caller's words reached the microphone through the speakers, and PC audio heard them
        too. Both copies are PC audio; the capture holds the whole of them and waits in the
        queue, so the microphone's copy is the one dropped, before the agent. A copy is linked to
        a capture only by both signals at once: their spans overlap in time, and `echo_of` finds
        the request in the capture's own samples. Never by their words. Anything less sure leaves
        both to be answered. A capture still going is waited for (`PC_LINK_WAIT_S`).
        """
        if wake_at is None:
            return False
        self._pc_capture_ended.wait(PC_LINK_WAIT_S)
        with self._pc_heard.mutex:
            queued = list(self._pc_heard.queue)
        began, ends = wake_at, wake_at + samples.size / RATE
        for request in queued:
            captured = request.samples
            if captured is None or request.generation != self._pc_generation:
                continue
            overlap = min(ends, request.wake_at + captured.size / RATE) - max(
                began, request.wake_at
            )
            if overlap <= 0:
                continue
            try:
                found = echo_of(samples, captured)
            except Exception:
                log.exception("the echo check against the PC capture failed; answering both")
                return False
            if not found.echo:
                continue
            log.info(
                "dropped a microphone request the PC audio capture holds: overlap %.2f s, "
                "peak %.1f, share %.2f, lag %.3f s",
                overlap,
                found.peak,
                found.share,
                found.lag_s,
            )
            if self._audit is not None:
                self._audit.record(
                    "pc_duplicate_dropped",
                    overlap_s=round(overlap, 2),
                    peak=round(found.peak, 1),
                    share=round(found.share, 2),
                    lag_s=found.lag_s,
                )
            return True
        return False

    def _beside_pc(self, samples: NDArray[np.int16], wake_at: float | None) -> _PcBeside | None:
        """Say what PC audio did around a microphone request; None when it is not listened to.

        The request is compared with the PC audio kept when its capture ended (`echo_of`), or,
        for one not captured here, with what is kept now. A check that fails leaves the request
        as it was, says it did not run, and marks it as beside PC audio: it was not cleared.
        """
        began = self._began(samples, wake_at)
        since = began - OVERLAP_S
        echo = self._echo(since)
        if echo is None:
            return self._beside_muted_pc(began, since)
        pc_wake_at, captured_at = self._pc_wake_at, self._pc_captured_at
        overlap = self._pc_capture_at is not None or any(
            at is not None and at >= since for at in (echo.sound_at, pc_wake_at, captured_at)
        )
        gap = None if pc_wake_at is None else round(began - pc_wake_at, 2)
        try:
            found = echo_of(samples, echo.taken_for(samples))  # held no longer than this check
        except Exception:
            log.exception("the echo check failed; the request stays as heard, beside PC audio")
            return _PcBeside(overlap=True, wake_gap_s=gap, echo="not_run")
        log.log(
            logging.INFO if found.echo or overlap else logging.DEBUG,  # a clean check is routine
            "echo check: %s (peak %.1f, share %.2f, lag %.3f s); PC audio within %g s: %s",
            "echo" if found.echo else "none",
            found.peak,
            found.share,
            found.lag_s,
            OVERLAP_S,
            overlap,
        )
        return _PcBeside(overlap, gap, "echo" if found.echo else "none")

    def _beside_muted_pc(self, began: float, since: float) -> _PcBeside | None:
        """Say a request PC audio was muted during is beside it, unchecked, when it played since.

        None without PC audio, or when nothing of it came since `since`: other audio playing then
        marks the request (`_sample_unchecked_audio`).
        """
        echo, pc_wake_at = self._pc_echo, self._pc_wake_at
        if echo is None:
            return None
        times = (echo.sound_at, pc_wake_at, self._pc_captured_at)
        if self._pc_capture_at is None and not any(at is not None and at >= since for at in times):
            return None
        gap = None if pc_wake_at is None else round(began - pc_wake_at, 2)
        return _PcBeside(overlap=True, wake_gap_s=gap, echo="not_run")

    def _began(self, samples: NDArray[np.int16], wake_at: float | None) -> float:
        """When a request began: its wake word, or, for one heard without, its first sample."""
        return wake_at if wake_at is not None else self._clock() - samples.size / RATE

    def _sample_unchecked_audio(
        self, origin: Origin, wake_at: float | None, since: float | None = None
    ) -> list[AudioSample]:
        """Start reading whether other audio plays for a microphone request (#114).

        Only when PC audio is not listened to, or was muted since the request began (`since`,
        else `wake_at`): then no echo check can tell a caller's voice from the speakers from the
        owner's, and a serious call is refused while other audio plays (or that cannot be told).
        One reading was begun at the wake word (`handle_wake`); this is the second, as the
        capture ends. Both run off the loop's thread.
        """
        began = since if since is not None else wake_at
        checked_from = None if began is None else began - OVERLAP_S  # as `_beside_pc` checks
        if origin is not Origin.OWNER_SPEECH or self._echo(checked_from) is not None:
            return []
        woke = None if wake_at is None else self._sample_audio_at_wake(wake_at)
        now = AudioSample(self._media_playing)
        return [now] if woke is None else [woke, now]

    @staticmethod
    def _unchecked_audio(samples: list[AudioSample]) -> bool:
        """Whether any reading found other audio playing or could not tell (fail closed)."""
        return any(sample.playing() is not False for sample in samples)

    def _answer(  # ruff: ignore[too-many-arguments] - the capture's timing and how it was heard
        self,
        samples: NDArray[np.int16],
        origin: Origin,
        *,
        wake_at: float | None = None,
        capture_s: float = 0.0,
        follow_up: bool = False,
        commands: Reach = Reach.NONE,
        recording: Recording | None = None,
    ) -> None:
        """Transcribe one captured request and speak the agent's reply.

        A `follow_up` request (heard without the wake word) that cannot be made out is dropped
        without a word: it may not have been meant for Jarvis. `commands` is how far the way it
        was heard lets it take a plain command (`Hooks.commands`). With the voice library on, the
        activation's recording is labelled with what was heard and how it ended: `recording`, a
        PC-audio one, kept here once answered, or the microphone's, which its activation's end
        keeps. One the owner muted the microphone during is dropped, not acted on.
        """
        self._reply_origin = origin
        kept = recording
        if kept is None and origin is Origin.OWNER_SPEECH and wake_at is not None:
            kept = self._recordings.get(wake_at)  # a follow-up without the keyword has none
        if origin is Origin.OWNER_SPEECH and self._mic_muted():
            log.info("dropped a request: the microphone was muted while it was said")
            self._ended(kept, "cut_off")
            self._reply_origin = None
            return
        try:
            self._reply(
                samples,
                origin,
                wake_at=wake_at,
                capture_s=capture_s,
                follow_up=follow_up,
                commands=commands,
                kept=kept,
            )
        finally:
            self._reply_origin = None
            if recording is not None and self._library is not None:
                self._library.keep(recording)  # written on the library's own thread

    def _ended(self, kept: Recording | None, outcome: RequestEnd) -> None:
        """Note how a request ended, for its wake clip and its recording in the voice library."""
        self._note_wake_end("no_request" if outcome == "duplicate" else outcome)
        if kept is not None:
            kept.outcome = outcome

    @staticmethod
    def _labelled(kept: Recording | None, text: str, taken: Origin | None) -> None:
        """Give a recording its transcript, and how Jarvis took it (None: a dropped duplicate)."""
        if kept is not None:
            kept.text, kept.origin = text, (taken or Origin.PC_AUDIO).value

    def _reply(  # ruff: ignore[too-many-arguments] - the capture's timing and how it was heard
        self,
        samples: NDArray[np.int16],
        origin: Origin,
        *,
        wake_at: float | None,
        capture_s: float,
        follow_up: bool = False,
        commands: Reach = Reach.NONE,
        kept: Recording | None = None,
    ) -> None:
        beside = self._beside_pc(samples, wake_at) if origin is Origin.OWNER_SPEECH else None
        # read while it is transcribed
        audio = self._sample_unchecked_audio(origin, wake_at, self._began(samples, wake_at))
        spoken = self._speaks()  # a spoken line, once the request is taken, in the chime's place
        if (
            self._cues_on()
            and not spoken
            and not follow_up
            and origin in {Origin.OWNER_SPEECH, Origin.PC_AUDIO}
        ):
            # Taken: a soft falling chime while the request is made out and answered, so the
            # owner is not left wondering whether it was heard. Speech waits for it to end. Not
            # in the follow-up window, where speech that cannot be made out is dropped without
            # a sound. A request heard in PC audio gets it too, and so does one the microphone
            # heard from PC audio's wake word (owner, 2026-12-02; before, neither did).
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
            self._speech_cached() if origin is Origin.OWNER_SPEECH else None,
            self._primed(wake_at),
        )
        try:
            early = self._early.take(samples)
            text = self._transcribe(samples) if early is None else early
        except AudioError as exc:
            log.warning("transcription failed: %s", exc)
            if origin is Origin.OWNER_SPEECH and not follow_up:
                self._arm_failed(origin)
                self._play_failed()
                self._say("I couldn't make that out.")
                self._answered = True
            return
        stt_s = time.perf_counter() - started
        taken = self._taken_once(origin, samples, wake_at, beside)
        self._labelled(kept, text, taken)
        if taken is None:
            self._ended(kept, "duplicate")
            return
        origin = taken
        from_owner = origin is Origin.OWNER_SPEECH
        recording = keep_for_debugging(samples) if from_owner else None
        if is_phantom(text) or (not text and not from_owner):
            log.info("ignored a phantom or empty transcript: %r", text)
            self._ended(kept, "no_request")
            return
        if not text:
            self._ended(kept, "no_request")
            if not follow_up:
                self._say("I didn't catch that.")
                self._answered = True
            return
        log.info("heard (%s): %r", origin.value, text)
        started = time.perf_counter()
        agent_s = self._think(
            text,
            origin,
            input_recording="" if recording is None else recording.name,
            pc_audio_at=wake_at if origin is Origin.PC_AUDIO else None,
            commands=commands,
            beside=beside,
            unchecked_audio=self._unchecked_audio(audio),
            taken=spoken and origin is Origin.OWNER_SPEECH,
            session=_untold if kept is None else kept.kept_in,
        )
        if not (self._cancelled() or self._muted):
            self._ended(kept, "answered")
        # A reply that said nothing (the owner asked for quiet) opens no follow-up window.
        self._answered = (
            from_owner and not self._cancelled() and not self._muted and not self._said_nothing
        )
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
        if from_owner:
            self._record_timing(
                (capture_s, stt_s, agent_s),
                heard_at=heard_at,
                first=(first, first_audio),
                wake_at=wake_at,
                follow_up=follow_up,
                early=early is not None,
            )

    def _record_timing(  # ruff: ignore[too-many-arguments] - the request's timings, each its own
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

    def _think(  # ruff: ignore[too-many-arguments] - request text, provenance and recording
        self,
        text: str,
        origin: Origin,
        steered_by: Collection[str] = (),
        *,
        scheduled: bool = False,
        input_recording: str = "",
        pc_audio_at: float | None = None,
        commands: Reach = Reach.NONE,
        beside: _PcBeside | None = None,
        unchecked_audio: bool = False,
        taken: bool = False,
        session: Callable[[str], None] = _untold,
    ) -> float:
        """Hand `text` to the agent and speak its reply; return the seconds the agent took.

        `steered_by` is what outside text could have steered it before, and `scheduled` says it
        is a job's (`Agent.handle`). `input_recording` names a microphone WAV already saved.
        `commands` is how far the way the words were heard lets them take a plain command.
        `beside` is what PC audio did around a microphone request (`Hooks.pc_overlap`);
        `unchecked_audio` that it was made over other audio with no echo check
        (`Hooks.unchecked_audio`). `taken` says a line once the work is under way (`_say_taken`).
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

        self._arm_failed(origin, scheduled=scheduled)
        self._open_steering(origin, (bool(beside is not None and beside.overlap), unchecked_audio))
        self._watch_work()
        working = self._working_timer(
            origin, scheduled=scheduled, taken=self._say_taken if taken else None
        )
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
                    pc_audio_at=pc_audio_at,
                    commands=commands,
                    started_slow=self._started_slow,
                    narrate=self.say_progress,
                    pc_overlap=None if beside is None else beside.overlap,
                    pc_wake_gap_s=None if beside is None else beside.wake_gap_s,
                    pc_echo="" if beside is None else beside.echo,
                    unchecked_audio=unchecked_audio,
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
