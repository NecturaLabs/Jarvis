"""The bottom of `VoiceLoop`'s layer chain: its state, collaborators and shared helpers."""

import collections
import functools
import logging
import queue
import threading
from typing import TYPE_CHECKING, Protocol

from jarvis import statusbell
from jarvis.audio import (
    Cue,
    KeepsDetections,
    NotesDetections,
)
from jarvis.clock import boot_clock
from jarvis.echo import PcEcho
from jarvis.mutes import PcMute
from jarvis.policy import Origin
from jarvis.voice.capture import (
    EarlyTranscript,
    same_wake,
)
from jarvis.voice.constants import (
    MAX_PC_REQUESTS,
    SLEPT_S,
    State,
    time_asleep,
)
from jarvis.voice.parts import (
    AudioSample,
    MicWake,
    PcListener,
    PcRequest,
    ScreenChecks,
    Steering,
    Transcription,
    VadModel,
    WakeDetector,
    Watching,
)
from jarvis.voicelibrary import LEAD_FRAMES, Recording, RequestEnd
from jarvis.wakeclips import TappedMic

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Sequence

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.agent import Hooks
    from jarvis.audio import Detection
    from jarvis.config import AudioConfig
    from jarvis.schedule import Due, Job, Outcome
    from jarvis.sing.handover import SongQueue
    from jarvis.voice.acklines import Acknowledgements
    from jarvis.voicelibrary import VoiceLibrary
    from jarvis.wakeclips import WakeClips, WakeEnd

log = logging.getLogger(__name__)

MAX_OPEN = 4  # the most microphone activations whose recordings wait for their end at once


class _Mic(Protocol):
    def frames(self) -> Iterator[NDArray[np.int16]]: ...
    def drain(self) -> None: ...


class _Responder(Protocol):
    def handle(
        self,
        text: str,
        hooks: Hooks,
        origin: Origin = Origin.OWNER_SPEECH,
        *,
        steered_by: Collection[str] = (),
        scheduled: bool = False,
    ) -> str: ...


class _Audit(Protocol):
    def record(self, event: str, **fields: object) -> None: ...


class _Speaker(Protocol):
    @property
    def busy(self) -> bool: ...
    @property
    def interruptible(self) -> bool: ...
    def say(self, text: str) -> None: ...
    def queue(
        self, text: str, *, track_reply: bool = False, after: Callable[[], object] | None = None
    ) -> None: ...
    def queue_sound(
        self,
        pcm: bytes,
        rate: int,
        lyrics: Sequence[tuple[float, float, str]] = (),
        times: int = 1,
    ) -> None: ...
    def wait(self) -> None: ...
    def hush(self) -> None: ...
    def hold(self) -> None: ...
    def resume(self) -> None: ...
    def take_heard(self) -> list[str]: ...
    def take_first_audio(self) -> float | None: ...
    def chime(self, kind: Cue = "listening", started: Callable[[], None] | None = None) -> None: ...


class VoiceBase:
    """The loop's state, its collaborators and the helpers every layer uses."""

    _work_wake_at = 0.0

    _greeted = ""  # the last greeting a bare wake word got

    _pc_wake_at: float | None = None  # when PC audio last held the wake word

    _reply_origin: Origin | None = None  # origin of a request being answered aloud

    _state = State.IDLE

    _outcome: Outcome | None = None  # how the agent said the last request ended

    # A request heard over Jarvis's held speech, and how long hearing it took.
    _barged_request: tuple[NDArray[np.int16], float] | None = None

    def __init__(  # ruff: ignore[too-many-arguments, too-many-positional-arguments, too-many-statements] - collaborators, each a test seam
        self,
        agent: _Responder,
        mic: _Mic,
        wake: WakeDetector,
        vad: VadModel,
        speaker: _Speaker,
        cfg: AudioConfig,
        transcribe: Callable[[NDArray[np.int16]], str],
        prewarm: Callable[[], object] = lambda: None,
        pc: PcListener | None = None,
        *,
        prime: Callable[[], bool | None] = lambda: None,
        speech_model_cached: Callable[[], bool | None] = lambda: None,
        clock: Callable[[], float] = boot_clock,
        pc_retry_s: float = 1.0,
        dictating: Callable[[], bool | None] = lambda: False,
        meeting: Callable[[], bool] = lambda: False,
        media_playing: Callable[[], bool | None] = lambda: False,
        audit: _Audit | None = None,
        paused: Callable[[], bool] = lambda: False,
        until_resumed: Callable[[], None] = lambda: None,
        mic_muted: Callable[[], bool] = lambda: False,
        pc_mute: PcMute | None = None,
        reopen: Callable[[], bool] | None = None,
        locked: Callable[[], bool] = lambda: False,
        asleep_s: Callable[[], float] = time_asleep,
        after_sleep: Callable[[], None] = lambda: None,
        due: Callable[[], Sequence[Due]] = tuple,
        ran: Callable[[Job, Outcome], None] = lambda _job, _outcome: None,
        begin: Callable[[Job], bool] = lambda _job: True,
        schedule_ready: Callable[[], bool] = lambda: True,
        watching: Watching | None = None,
        notices: Callable[[], list[str]] = list,
        clips: WakeClips | None = None,
        songs: SongQueue | None = None,
        acknowledgements: Acknowledgements | None = None,
        library: VoiceLibrary | None = None,
    ) -> None:
        """Wire the loop to its parts.

        `pc` also takes requests heard in PC audio. `prewarm` loads the model and warms the
        speech model's file at any wake word; after it, at the microphone's wake word only,
        `prime` has the model read what the owner's request will start with
        (`Agent.prime_conversation`: True read, False failed, None nothing done).
        `speech_model_cached` says whether the speech model's file is in memory, for
        `voice_timing` (None: unknown). `clock` times wake words for telling one request heard
        twice from two.
        `dictating` says whether the owner's own dictation is recording or transcribing, and None
        when that is not known: a wake word heard meanwhile is ignored (and said to `audit`), and
        no follow-up is taken (also while the answer is unknown). `meeting` says whether a Voxtype
        meeting is running, which blocks follow-ups too. Both must answer at once: they are asked
        on this thread. `media_playing` says whether another program plays audio (None when not
        known); no follow-up is taken then either, as what it plays is not the owner speaking to
        Jarvis. `paused` says whether
        `jarvis pause` let go of the microphone: a request in flight then ends without an
        apology, and PC audio is not listened to; `until_resumed` returns once it is over.
        `mic_muted` says whether the owner muted the microphone (its frames are silence then): no
        wake word is looked for in them and no follow-up is listened for. While `pc_mute` is on,
        PC audio is not listened to, as while paused, and no echo check runs on a microphone
        request (#114).
        `reopen` starts the microphone again after its capture ended on its own (PipeWire
        restarted, the microphone unplugged) and answers False once Jarvis is stopping; without
        it, that end ends the loop. While `locked` is true, a wake word or a PC request is
        ignored (it is asked only then). `asleep_s` is how long the PC has slept since boot: when
        it grows, the loop listens afresh and calls `after_sleep`.
        `due` takes the reminders and scheduled requests whose time came (`JobStore.take_due`);
        it is asked between every two frames, so it must be cheap. What it gives waits while the
        owner dictates or a meeting runs, and `ran` keeps how each one went (`JobStore.note`); one
        that `begin` says was cancelled meanwhile is not run (`JobStore.begin`, which also notes
        the others started).
        `watching` makes the screen watches' checks, one at a time on a thread of their own, only
        while the loop is idle (nothing said or heard, not dictating or paused); the lines they
        make are said between requests.
        `clips` keeps the audio of each microphone wake and how it ended (`audio.keep_wake_clips`);
        a wake PC audio heard too is never kept.
        `songs` holds the songs a chat window handed over (`control`'s `play_song`), played between
        requests; whatever stops the voice (`jarvis hush`, a pause, speech over it) drops them.
        `acknowledgements` are the spoken lines made ahead (`audio.acknowledge`); without them,
        or until they are made, the cues stand in.
        `library` keeps every request, microphone and PC audio alike, from its wake through what
        was transcribed (`audio.keep_request_audio`, ADR 0044).
        """
        super().__init__()
        if clips is not None and isinstance(wake, KeepsDetections):
            wake.keep_audio(clips.peak)
        if library is not None:  # its scores; the library keeps the audio itself
            for detector in (wake, None if pc is None else pc.wake):
                if isinstance(detector, NotesDetections):
                    detector.note_detections()
        self._clips = clips
        self._library = library
        # The recording of each microphone activation whose request has not ended, by wake time.
        self._recordings: dict[float, Recording] = {}
        # The last frames read at the microphone and in PC audio: each activation's lead-in.
        self._mic_ring: collections.deque[NDArray[np.int16]] | None = None
        self._pc_ring: collections.deque[NDArray[np.int16]] | None = None
        if library is not None:
            self._mic_ring = collections.deque(maxlen=LEAD_FRAMES)
            self._pc_ring = collections.deque(maxlen=LEAD_FRAMES)
        self._agent = agent
        self._mic = (
            mic
            if clips is None and library is None
            else TappedMic(mic, clips, self._forget_wake_audio, dictating, self._mic_ring)
        )
        self._wake = wake
        self._vad = vad
        self._speaker = speaker
        self._cfg = cfg
        self._transcribe = transcribe
        self._early = EarlyTranscript(transcribe)
        self._prewarm = prewarm
        self._prime = prime
        self._speech_cached = speech_model_cached
        # The read-ahead begun at a microphone wake word: when that wake was, and what it gave
        # once it ended (`prime`).
        self._read_ahead: tuple[float, list[bool | None]] | None = None
        # The tokens the first model call of the request in flight read: (prompt, reused).
        self._first_call: tuple[int, int] | None = None
        # What the transcription of the request in flight had to work with, for `voice_timing`.
        self._transcription: Transcription | None = None
        self._pc = pc
        self._clock = clock
        self._pc_retry_s = pc_retry_s
        self._dictating = dictating
        self._meeting = meeting
        self._media_playing = media_playing
        self._audit = audit
        self._paused = paused
        self._until_resumed = until_resumed
        self._mic_muted = mic_muted
        self._pc_mute = pc_mute or PcMute(clock=clock)
        self._reopen = reopen
        self._locked = locked
        self._due, self._ran, self._begin = due, ran, begin
        self._schedule_ready = schedule_ready
        self._notices = notices  # the voice service's own lines to say, between requests
        self._songs = songs  # songs from the chat window, played between requests
        self._acks = acknowledgements
        self._screens = None if watching is None else ScreenChecks(watching)
        self._due_failed = False  # the last look at the due jobs failed (logged once)
        self._held: list[tuple[Due, float]] = []  # due jobs waiting for dictation to end, and when
        self._held_notices: list[str] = []  # the service's own lines, waiting the same way
        self._asleep_s = asleep_s
        self._after_sleep = after_sleep
        self._asleep = asleep_s()  # the sleep seen so far
        self._muted = False  # `jarvis hush` came during this request: say nothing more
        self._answered = False  # the last request was the owner's and was answered by voice
        self._said_nothing = False  # the last reply had no words, or the owner asked for quiet
        self._should_stop: Callable[[], bool] = lambda: False
        self._pc_heard: queue.Queue[PcRequest] = queue.Queue(maxsize=MAX_PC_REQUESTS)
        self._pc_queued_at: float | None = None
        self._pc_generation = 0  # advanced when a pause or suspend invalidates captures
        self._pc_woke = threading.Event()
        self._pc_capture_at: float | None = None  # wake already being captured directly
        self._pc_captured_at: float | None = None  # when the last PC capture ended
        self._pc_capture_ended = threading.Event()  # set while no PC capture is going on (#115)
        self._pc_capture_ended.set()
        # The PC audio kept to compare microphone requests with (#86).
        self._pc_echo = None if pc is None else PcEcho(clock)
        self._mic_wake: MicWake | None = None
        # Whether other audio played when the wake word came, for the request it begins (#114).
        self._wake_audio: tuple[float, AudioSample] | None = None
        self._pc_speech: int = 0  # PC speech frames heard while waiting for a follow-up
        self._chiming: threading.Thread | None = None
        self._cue_at: float | None = None  # when the wake chime's player started (`clock`)
        # Listens while Jarvis works or speaks, with the event that ends it (one per watcher).
        self._watcher: tuple[threading.Thread, threading.Event] | None = None
        # `_hearing` is held while the wake watcher holds the speech to hear whether a request
        # follows: the agent waits at its next step meanwhile, so nothing is done under a stop.
        # `_pc_hearing` is the same for PC audio's watcher, while it hears words said over a
        # reply to PC audio (`VoiceSteer`).
        self._watch_lock, self._hearing = threading.Lock(), threading.Lock()
        self._pc_hearing = threading.Lock()
        # How many watchers hold the speech now, and whether one of them took words that steer
        # the request: the last to let it go resumes it, or drops the rest when one did.
        self._holds_lock = threading.Lock()
        self._holds = 0
        self._hush_held = False
        # Words said over the request in flight, waiting for its agent to take them
        # (`Hooks.steer`), under `_steer_lock`; `_steer_added` is set while any wait.
        self._steer_lock = threading.Lock()
        self._steer_added = threading.Event()
        self._steers: list[Steering] = []
        # Whether the request in flight takes words said over it, whose request it is, and
        # whether it came just after PC audio played or over other audio no check could hear
        # (`pc_overlap`, `unchecked_audio`).
        self._steerable = False
        self._steer_origin: Origin | None = None
        self._steer_marks = (False, False)
        self._barged_at: float | None = None  # when the owner spoke over Jarvis
        self._making = False  # an operation is making a sound: listen for the wake word
        self._first_words: float | None = None
        self._saying = ""  # the words passed to the speaker so far, for the chat (`_said`)
        self._answering = False  # the model began writing the answer's words (`Hooks.answering`)
        # The working line (`audio.working_line_s`): said under `_words_lock`, which also guards
        # the first words, so it is never queued after the answer's.
        self._words_lock = threading.Lock()
        self._work_label: str | None = None  # what the request is doing, from its audit events
        self._work_topic = ""  # what the request's first search looked for, said while researching
        # A line about waiting was said, or the owner asked for quiet: the working line is not
        # said.
        self._told = False
        self._progress: list[str] = []  # the working lines said in this request
        self._narrated = 0  # ... of them the model's own (`say_progress`, #120)
        self._progress_at = 0.0  # when the last of them was said (`time.monotonic`)
        self._progress_on = False  # this request may say working lines at all
        self._failed_cue = False  # this request's failure plays the failed cue
        self._failed_cued = False  # ... and it did, so it does not again
        self.state = State.IDLE

    @property
    def state(self) -> State:
        """Where the loop is."""
        return self._state

    @state.setter
    def state(self, state: State) -> None:
        """Move the loop to `state`, and audit the move (`voice_state`), never any words.

        The chat follows the whole spoken process from these: the wake word heard, the words
        being made out, the answer, speech, the follow-up window, and back to idle,
        which ends it however the request ended.
        """
        if state is self._state:
            return
        self._state = state
        statusbell.ring()
        if self._audit is not None:
            origin = self._reply_origin
            self._audit.record(
                "voice_state", state=state.value, **({"origin": origin.value} if origin else {})
            )

    def _mark_idle(self) -> None:
        """Say the loop is idle even if it already was, ending any line an earlier run left."""
        self._state = State.CAPTURE  # any other state, so the move to idle is audited
        self.state = State.IDLE

    def _chime(self, kind: Cue = "listening", started: Callable[[], None] | None = None) -> None:
        try:
            self._speaker.chime(kind, started)
        except Exception:
            log.exception("could not play the chime")

    def _playing_cue(self) -> threading.Thread | None:
        """Return the cue or acknowledgement that is still playing outside the speech queue."""
        chiming = self._chiming
        return chiming if chiming is not None and chiming.is_alive() else None

    def _listening_chime(self) -> None:
        """Play the wake chime and keep when its player started, for `voice_timing`."""

        def started() -> None:
            self._cue_at = self._clock()

        self._chime("listening", started)

    def _hold_speech(self) -> None:
        """Hold the speech while a watcher hears what is said over it (`Speaker.hold`)."""
        with self._holds_lock:
            self._holds += 1
            if self._holds == 1:
                self._speaker.hold()

    def _release_speech(self, *, hush: bool) -> None:
        """Let the speech go once no watcher holds it: on from where it stopped, or dropped.

        With `hush`, what was not heard yet is dropped (`Speaker.hush`) once the last hold ends:
        words that steer the request, or a new request, came over it.
        """
        with self._holds_lock:
            self._holds -= 1
            self._hush_held = self._hush_held or hush
            if self._holds > 0:
                return
            hush, self._hush_held = self._hush_held, False
            if hush:
                self._speaker.hush()
            else:
                self._speaker.resume()

    def _silent(self) -> bool:
        """Whether this request may say nothing more: spoken over, hushed or paused.

        Also while words said over it wait for its agent (`VoiceSteer`): nothing more of the
        answer they came over is said, and a song being made stops, until the agent takes them.
        """
        with self._steer_lock:
            steered = bool(self._steers)
        return self._barged_at is not None or self._muted or self._paused() or steered

    def _stop_songs(self) -> None:
        """Drop the songs from the chat that wait, and count the stop (the owner ended the singing).

        A request in the chat that still writes the next verse is refused it (`SongQueue.put`).
        """
        if self._songs is not None:
            self._songs.stop()

    @property
    def paused(self) -> bool:
        """Whether Jarvis is paused (`jarvis pause`): it holds no microphone and no model."""
        return self._paused()

    @property
    def pc_echo(self) -> PcEcho | None:
        """The PC audio kept to compare microphone requests with; None without PC audio (#86)."""
        return self._pc_echo

    def _pc_off(self) -> bool:
        """Whether PC audio is not listened to now: Jarvis is paused, or the owner muted it."""
        return self._paused() or self._pc_mute.on

    def _echo(self, since: float | None) -> PcEcho | None:
        """The PC audio kept for the echo check of speech since `since` (None: now).

        None without PC audio, and when PC audio was muted at any time since then: what it kept
        misses that time, so the echo check could not clear the speech (#114).
        """
        if self._pc_echo is None or not self._pc_mute.heard_since(since):
            return None
        return self._pc_echo

    def _cancelled(self) -> bool:
        return (
            self._should_stop()
            or self._paused()
            or self._barged_at is not None
            or (self._reply_origin is Origin.PC_AUDIO and self._pc_mute.on)  # muted meanwhile
        )

    def _heard_on_pc(self, wake_at: float) -> bool:
        mic = self._mic_wake
        return (mic is not None and mic.at == wake_at and mic.echoed) or same_wake(
            self._pc_wake_at, wake_at
        )

    def note_pc_wake(self, wake_at: float) -> None:
        """Note PC audio held the wake word at `wake_at`: a microphone wake then is not kept."""
        self._pc_wake_at = wake_at
        self._pc_woke.set()
        mic = self._mic_wake
        if mic is not None and same_wake(mic.at, wake_at):
            mic.echoed = True
        if self._clips is not None:  # a wake PC audio heard too is not kept
            self._clips.drop(functools.partial(same_wake, wake_at))
        if self._library is not None:  # an activation it began is kept, and marked
            for at, recording in list(self._recordings.items()):
                recording.heard_in_pc_audio |= same_wake(wake_at, at)
            self._library.heard_in_pc(functools.partial(same_wake, wake_at))

    def _keep_clip(self, wake_at: float, *, clip: bool = True) -> None:
        """Hold the audio of a microphone wake for its clip, and open its activation's recording.

        Never one while the owner dictates: that audio is dictation. Its clip is held only with
        `clip`, and never for one PC audio heard too; its recording keeps that it was. The
        recording's lead-in is the ring of frames read (`TappedMic`), so Azure's wakes, which
        report no score, are recorded too.
        """
        wake = self._wake
        if (self._clips is None and self._library is None) or self._dictating() is True:
            return
        detection = (
            wake.take_detection() if isinstance(wake, KeepsDetections | NotesDetections) else None
        )
        if self._library is not None:
            self._open_recording(wake_at, detection)
        clips = self._clips
        if clips is None or not clip or detection is None or not detection.frames:
            return
        clips.heard(wake_at, detection)
        # Asked once it is held: a PC wake noted after this drops it itself (`note_pc_wake`).
        if self._heard_on_pc(wake_at):
            self._drop_clip(wake_at)

    def _open_recording(self, wake_at: float, detection: Detection | None) -> None:
        """Start the voice library's recording of the microphone activation at `wake_at`."""
        ring = self._mic_ring
        recording = Recording(
            "mic",
            [] if ring is None else list(ring),
            detection=detection,
            wake_at=wake_at,
            origin=Origin.OWNER_SPEECH.value,
        )
        opened = {**self._recordings, wake_at: recording}
        self._recordings = dict(list(opened.items())[-MAX_OPEN:])

    def _recorded(
        self, wake_at: float, frames: Iterator[NDArray[np.int16]]
    ) -> Iterator[NDArray[np.int16]]:
        """Pass on `frames`, each one read also kept as the activation's request recording.

        A plain loop: closing this closes nothing else.
        """
        recording = self._recordings.get(wake_at)
        for frame in frames:
            if recording is not None:
                recording.request.append(frame)
            yield frame

    def _close_recording(
        self, wake_at: float | None = None, outcome: RequestEnd | None = None
    ) -> None:
        """End the recording of the activation at `wake_at` (None: every one open) and keep it."""
        library = self._library
        if library is None:
            return
        for at in [at for at in self._recordings if wake_at in {None, at}]:
            recording = self._recordings.pop(at, None)
            if recording is None:
                continue
            if outcome is not None:
                recording.outcome = outcome
            recording.heard_in_pc_audio |= self._heard_on_pc(at)
            library.keep(recording)  # written on the library's own thread

    def _drop_recording(self, wake_at: float) -> None:
        """Forget, unwritten, the recording of the activation at `wake_at` (dictation took it)."""
        self._recordings.pop(wake_at, None)

    def _keep_pc_unanswered(self, request: PcRequest) -> None:
        """Keep the recording of a PC-audio request dropped before it was answered."""
        if request.recording is not None and self._library is not None:
            self._library.keep(request.recording)

    def _drop_clip(self, wake_at: float) -> None:
        """Forget, unwritten, the clip of the wake at `wake_at`."""
        if self._clips is not None:
            self._clips.drop(lambda at: at == wake_at)

    def _forget_wake_audio(self) -> None:
        """Drop the audio the detector kept, so that it leads no later wake's clip."""
        if isinstance(self._wake, KeepsDetections):
            self._wake.forget_audio()

    def _note_wake_end(self, outcome: RequestEnd) -> None:
        """Note how the microphone wake whose request is being handled ends, for its clip.

        Its recording in the voice library keeps it as it is: a dropped duplicate is one.
        """
        mic = self._mic_wake
        if mic is None:
            return
        mic.outcome = "no_request" if outcome == "duplicate" else outcome
        recording = self._recordings.get(mic.at)
        if recording is not None:
            recording.outcome = outcome

    def _end_clip(self, outcome: WakeEnd, wake_at: float | None = None) -> None:
        """End the clip of the wake at `wake_at` (None: every clip still open)."""
        if self._clips is not None:
            self._clips.end(outcome, wake_at)

    def _note_activity(self) -> None:
        """Note that something other than idleness happened: a screen check in progress drops."""
        screens = self._screens
        if screens is not None:
            screens.activity += 1
            screens.active_at = self._clock()

    def _slept(self) -> bool:
        """Whether the PC slept since the last frame; if so, start listening afresh."""
        asleep = self._asleep_s()
        slept, self._asleep = asleep - self._asleep, asleep
        if slept < SLEPT_S:
            return False
        log.info("back from sleep after %.0f s: listening afresh", slept)
        self._wake.reset()
        self._mic.drain()  # frames from before the sleep
        self._discard_pc_requests("the PC slept meanwhile")
        self._after_sleep()
        return True

    def _over_audio(self) -> bool:
        """Whether another program plays audio (or that is not known) and that shuts follow-ups."""
        return not self._cfg.follow_up_over_audio and self._media_playing() is not False

    def _using_voxtype(self) -> bool:
        """Whether speech may be the owner's dictation or a meeting's (or that is not known)."""
        return self._dictating() is not False or self._meeting()

    def _ignored_while_dictating(self, what: str) -> bool:
        """Whether the owner's dictation is running, so `what` was said into it, not to Jarvis.

        An answer that is not known counts as no: the wake word is then taken, so a Voxtype whose
        status cannot be read does not leave Jarvis deaf.
        """
        if self._dictating() is not True:
            return False
        self._note_dictation_ignored(what)
        return True

    def _note_dictation_ignored(self, what: str, reason: str = "dictating") -> None:
        log.info("%s was ignored: the owner is dictating", what)
        if self._audit is not None:
            self._audit.record("wake_ignored", reason=reason)

    def _ignored_while_locked(self, what: str) -> bool:
        if not self._locked():
            return False
        log.info("%s was ignored: the screen is locked (audio.listen_when_locked is off)", what)
        return True

    def _discard_pc_requests(self, reason: str, *, keep: bool = True) -> None:
        """Drop every queued PC-audio request; `keep` keeps their recordings as unanswered."""
        self._pc_generation += 1
        self._pc_wake_at = self._pc_queued_at = None
        if self._pc_echo is not None:  # paused or asleep: what it played is over
            self._pc_echo.forget()
        while True:
            try:
                dropped = self._pc_heard.get_nowait()
            except queue.Empty:
                return
            log.info("dropped a PC audio request: %s", reason)
            if dropped.answered is not None:
                dropped.answered.set()
            if keep:
                self._keep_pc_unanswered(dropped)

    def _sample_audio_at_wake(self, wake_at: float) -> AudioSample:
        """Start reading whether other audio plays for the wake word at `wake_at`, once.

        Read at every wake word: with PC audio listened to, the echo check decides (#114), and
        the reading counts only when PC audio is muted before the request ends, so no echo check
        can clear it. The wake word's own reading catches a short clip that has ended by the
        time the request has.
        """
        if self._wake_audio is not None and self._wake_audio[0] == wake_at:
            return self._wake_audio[1]
        sample = AudioSample(self._media_playing)
        self._wake_audio = (wake_at, sample)
        return sample

    def _direct_pc_wake(self, wake_at: float) -> bool:
        return same_wake(self._pc_capture_at, wake_at) or (
            not self._pc_heard.empty() and same_wake(self._pc_queued_at, wake_at)
        )
