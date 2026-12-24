"""The voice loop with scripted fakes: owner requests, failures and PC audio."""

import contextlib
import itertools
import json
import logging
import os
import signal
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast, override

import httpx
import numpy as np
import pytest
from schedule_jobs import JobStore, schedule_program
from scripted_model import ScriptedModel, call, say
from test_sing_psola import Voice as SpeechVoice
from test_sing_score import rows

from jarvis import statusbell
from jarvis.agent import MODEL_MISSING, STOPPED, Steer
from jarvis.agent import Agent as RealAgent
from jarvis.audit import AuditLog
from jarvis.config import AudioConfig, Config, ModelConfig
from jarvis.memory import Conversation, Turn
from jarvis.model import Delta, StrataModel
from jarvis.operations import Lyric, Operation, Registry, Result, Sound
from jarvis.policy import Origin
from jarvis.shortcuts import Reach
from jarvis_host import announce, modes, voice
from jarvis_host.app import no_action_operation
from jarvis_host.audio import FRAME, AudioError, PausableMic
from jarvis_host.audio import stt as audio_stt
from jarvis_host.audio.speechserver import SpeechServerError
from jarvis_host.mutes import PcMute
from jarvis_host.pc.hearing import PcHearing
from jarvis_host.schedule import (
    LATE_S,
    PAUSE_DUE_S,
    BusyError,
    Due,
    Job,
    Outcome,
)
from jarvis_host.session import Session
from jarvis_host.sing import soulx
from jarvis_host.sing.handover import SongQueue
from jarvis_host.sing.ops import SingOps
from jarvis_host.sing.psola import PsolaSinger
from jarvis_host.voice import FRAME_S, RESUME_AFTER_S, PcListener, State, VoiceLoop
from jarvis_host.voice import capture as voice_capture
from jarvis_host.voice import speech as voice_speech

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Iterable, Iterator, Sequence
    from pathlib import Path
    from typing import BinaryIO

    from numpy.typing import NDArray

    from jarvis.agent import Hooks
    from jarvis.model import ChatModel

__all__ = ["schedule_program"]  # it works beside every test here

SILENCE = np.zeros(FRAME, dtype=np.int16)
SPEECH = np.ones(FRAME, dtype=np.int16)
WAKE = np.full(FRAME, 2, dtype=np.int16)
REQUEST = [WAKE, SPEECH, SPEECH, SPEECH, *[SILENCE] * 5]
ANSWER = [SPEECH, SPEECH, *[SILENCE] * 5]
# Follow-up listening is off here, so each scripted request starts with the wake word; the window
# has its own tests below.
CFG = AudioConfig(end_silence_s=0.3, no_speech_timeout_s=1.0, follow_up_s=0)
WAIT_S = 5.0


@dataclass(frozen=True, slots=True)
class Idle:
    """A script step that streams silence until `condition` is true."""

    condition: Callable[[], bool]


type Step = NDArray[np.int16] | Idle | Callable[[], object]


def _steps(steps: Iterable[Step]) -> Iterator[NDArray[np.int16]]:
    """Yield the frames of a script, running its other steps (waits, clock moves) in between."""
    pause = threading.Event()
    for step in steps:
        if isinstance(step, np.ndarray):
            yield step
        elif isinstance(step, Idle):
            for _ in range(int(WAIT_S / 0.002)):
                if step.condition():
                    break
                pause.wait(0.002)
                yield SILENCE
            else:
                pytest.fail("a scripted condition never came true")
        else:
            step()


def until(condition: Callable[[], bool]) -> Callable[[], None]:
    """A script step that waits for `condition`, failing the test when it never comes."""

    def wait() -> None:
        done = threading.Event()
        for _ in range(int(WAIT_S / 0.002)):
            if condition():
                return
            done.wait(0.002)
        pytest.fail("a scripted condition never came true")

    return wait


@dataclass
class Clock:
    now: float = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> Callable[[], None]:
        def step() -> None:
            self.now += seconds

        return step


class Mic:
    """One shared stream: every frames() call carries on where the last one stopped."""

    def __init__(self, *steps: Step) -> None:
        super().__init__()
        self._frames = _steps(steps)
        self.drained = 0

    def frames(self) -> Iterator[NDArray[np.int16]]:
        # A plain loop, not `yield from`: closing one abandoned reader must not end the stream.
        for frame in self._frames:  # ruff: ignore[yield-in-for-loop] - `yield from` would end the stream when a reader closes
            yield frame

    def drain(self) -> None:
        self.drained += 1


class CheckingMic(Mic):
    """Fail if two threads pull frames at the same time; remember who read, in order.

    `overlapped` turns true when a read starts while another is under way, and the stream then
    ends. Each read stays open for a moment, so a second reader is caught, not missed by luck.
    `readers` lists the roles that read, a repeat of the same role left out: "watcher" is the wake
    watcher's thread, "loop" any other.
    """

    def __init__(self, *steps: Step) -> None:
        super().__init__(*steps)
        self._reading = threading.Lock()
        self.watching = threading.Event()
        self.overlapped = False
        self.readers: list[str] = []

    @override
    def frames(self) -> Iterator[NDArray[np.int16]]:
        frames = super().frames()
        pause = threading.Event()
        while True:
            if not self._reading.acquire(blocking=False):
                self.overlapped = True
                return
            try:
                role = "watcher" if threading.current_thread().name == "jarvis-barge-in" else "loop"
                if role == "watcher":
                    self.watching.set()
                if not self.readers or self.readers[-1] != role:
                    self.readers.append(role)
                frame = next(frames, None)
                pause.wait(0.0005)
            finally:
                self._reading.release()
            if frame is None:
                return
            yield frame


class PcAudio:
    """PC audio whose single stream plays a script, then silence until the test ends."""

    def __init__(self, *steps: Step) -> None:
        super().__init__()
        self._frames = _steps(steps)
        self.ended = threading.Event()

    def _session(self) -> Generator[NDArray[np.int16]]:
        for frame in self._frames:  # ruff: ignore[yield-in-for-loop] - `yield from` would end the script when a session closes
            yield frame
        self.ended.set()
        pause = threading.Event()
        while True:
            pause.wait(0.002)
            yield SILENCE

    def sessions(self) -> Generator[Generator[NDArray[np.int16]]]:
        yield self._session()

    def frames(self) -> Iterator[NDArray[np.int16]]:
        yield from self._session()

    def drain(self) -> None:
        pass


@dataclass
class Wake:
    failures: int = 0

    def heard(self, frame: NDArray[np.int16]) -> bool:
        if self.failures:
            self.failures -= 1
            msg = "wake model failed"
            raise RuntimeError(msg)
        return bool(frame[0] == WAKE[0])

    def reset(self) -> None:
        pass


@dataclass
class Vad:
    @staticmethod
    def speech_probability(frame: NDArray[np.int16]) -> float:
        return 1.0 if frame[0] == SPEECH[0] else 0.0

    def reset(self) -> None:
        pass


@dataclass
class Speaker:
    """Speaks at once; `broken` fails each speech the way the real speaker does, at its wait."""

    said: list[str] = field(default_factory=list[str])
    sounds: list[tuple[int, int, str]] = field(default_factory=list[tuple[int, int, str]])
    sound_times: list[int] = field(default_factory=list[int])
    queued_in_order: list[str] = field(default_factory=list[str])  # words, and "sound: <words>"
    chimes: int = 0
    heard_cues: int = 0
    broken: bool = False
    during_chime: Callable[[], object] = lambda: None
    busy: bool = False
    interruptible: bool = True
    hushed: int = 0
    held: int = 0
    resumed: int = 0
    heard: list[str] = field(default_factory=list[str])  # what `take_heard` gives next
    cues: list[str] = field(default_factory=list[str])  # every chime, in order
    first_audio: float | None = None  # what `take_first_audio` gives next
    # What each queued line was told to wait for before it plays (`queue`'s `after`).
    gates: list[Callable[[], object]] = field(default_factory=list[Callable[[], object]])
    _failed: bool = False

    def say(self, text: str) -> None:
        self.queue(text)
        self.wait()

    def queue(
        self, text: str, *, track_reply: bool = False, after: Callable[[], object] | None = None
    ) -> None:
        del track_reply
        if after is not None:
            self.gates.append(after)
        if self.broken:
            self._failed = True
            return
        self.said.append(text)
        self.queued_in_order.append(text)

    def queue_sound(
        self, pcm: bytes, rate: int, lyrics: Sequence[tuple[float, float, str]] = (), times: int = 1
    ) -> None:
        if self.broken:
            self._failed = True
            return
        words = " ".join(text for _start, _end, text in lyrics)
        self.sounds.append((len(pcm), rate, words))
        self.sound_times.append(times)
        self.queued_in_order.append(f"sound: {words}")

    def wait(self) -> None:
        failed, self._failed = self._failed, False
        if failed:
            msg = "no audio output"
            raise AudioError(msg)

    def hush(self) -> None:
        self.hushed += 1

    def hold(self) -> None:
        self.held += 1

    def resume(self) -> None:
        self.resumed += 1

    def take_heard(self) -> list[str]:
        heard, self.heard = self.heard, []
        return heard

    def take_first_audio(self) -> float | None:
        first, self.first_audio = self.first_audio, None
        return first

    def chime(self, kind: str = "listening", started: Callable[[], None] | None = None) -> None:
        self.cues.append(kind)
        if started is not None:
            started()
        if kind == "heard":
            self.heard_cues += 1
            return
        if kind in {"dropped", "failed", "thinking"}:
            return
        self.chimes += 1
        self.during_chime()


@dataclass
class Hearing:
    """Takes every PC frame it is fed; `wants` as `pc_audio_listen`'s while one listens."""

    wants: bool = True
    fed: list[int] = field(default_factory=list[int])
    forgot_after: list[int] = field(default_factory=list[int])  # frames fed before each forget
    recall_dropped_after: list[int] = field(default_factory=list[int])

    def feed(self, frame: NDArray[np.int16]) -> None:
        self.fed.append(int(frame[0]))

    def forget(self) -> None:
        self.forgot_after.append(len(self.fed))

    def forget_recall(self) -> None:
        self.recall_dropped_after.append(len(self.fed))


type Reply = Callable[[str, Hooks, Origin], str]


@dataclass
class Agent:
    reply: Reply = lambda _text, _hooks, _origin: "Done."
    calls: list[tuple[str, Origin]] = field(default_factory=list[tuple[str, Origin]])
    called: threading.Event = field(default_factory=threading.Event)
    steered: list[frozenset[str]] = field(default_factory=list[frozenset[str]])
    scheduled: list[bool] = field(default_factory=list[bool])
    commands: list[Reach] = field(default_factory=list[Reach])
    pc_overlap: list[bool | None] = field(default_factory=list[bool | None])

    def handle(
        self,
        text: str,
        hooks: Hooks,
        origin: Origin = Origin.OWNER_SPEECH,
        *,
        steered_by: Collection[str] = (),
        scheduled: bool = False,
    ) -> str:
        """Answer like the real agent: the reply goes to `hooks.speak` unless cancelled."""
        self.calls.append((text, origin))
        self.steered.append(frozenset(steered_by))
        self.scheduled.append(scheduled)
        self.commands.append(hooks.commands)
        self.pc_overlap.append(hooks.pc_overlap)
        self.called.set()
        reply = self.reply(text, hooks, origin)
        if hooks.speak is not None and reply and not hooks.cancelled():
            hooks.speak(reply)
        return reply


def _loop(
    agent: Agent | RealAgent,
    mic: Mic | _StallingMic,
    speaker: Speaker,
    *,
    heard: str = "pause the music",
    pc: PcAudio | EndingPcAudio | CountingPcAudio | None = None,
    cfg: AudioConfig = CFG,
    clock: Clock | None = None,
    pc_wake: Wake | None = None,
    wake: Wake | None = None,
    dictating: Callable[[], bool | None] = lambda: False,
    meeting: Callable[[], bool] = lambda: False,
    media: Callable[[], bool | None] = lambda: False,
    paused: Callable[[], bool] = lambda: False,
    audit: AuditLog | None = None,
    transcribe: Callable[[NDArray[np.int16]], str] | None = None,
    locked: Callable[[], bool] = lambda: False,
    asleep_s: Callable[[], float] = lambda: 0.0,
    after_sleep: Callable[[], None] = lambda: None,
    due: Callable[[], Sequence[Due]] = tuple,
    ran: Callable[[Job, Outcome], None] = lambda _job, _outcome: None,
    begin: Callable[[Job], bool | None] = lambda _job: True,
    hearing: Hearing | PcHearing | None = None,
    watching: voice.Watching | None = None,
    notices: Callable[[], list[str]] = list,
    songs: SongQueue | None = None,
    prewarm: Callable[[], object] = lambda: None,
    prime: Callable[[], bool | None] = lambda: None,
    speech_model_cached: Callable[[], bool | None] = lambda: None,
    mic_muted: Callable[[], bool] = lambda: False,
    pc_mute: PcMute | None = None,
) -> VoiceLoop:
    listener = None if pc is None else PcListener(pc, pc_wake or Wake(), Vad(), hearing)
    return VoiceLoop(
        agent,
        mic,
        wake or Wake(),
        Vad(),
        speaker,
        cfg,
        transcribe or (lambda _samples: heard),
        prewarm,
        pc=listener,
        prime=prime,
        speech_model_cached=speech_model_cached,
        clock=clock or Clock(),
        pc_retry_s=0,
        dictating=dictating,
        meeting=meeting,
        media_playing=media,
        paused=paused,
        audit=audit,
        locked=locked,
        asleep_s=asleep_s,
        after_sleep=after_sleep,
        due=due,
        ran=ran,
        begin=begin,
        watching=watching,
        notices=notices,
        songs=songs,
        mic_muted=mic_muted,
        pc_mute=pc_mute,
    )


def _run(loop: VoiceLoop) -> None:
    """Run until the mic script ends, then stop the PC watcher too."""
    stop = threading.Event()
    try:
        loop.run(stop.is_set)
    finally:
        stop.set()


def test_an_owner_request_is_answered_and_the_loop_goes_back_to_idle() -> None:
    agent = Agent(lambda _t, _h, _o: "Paused.")
    speaker = Speaker()
    loop = _loop(agent, Mic(*REQUEST), speaker)

    _run(loop)

    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert speaker.said == ["Paused."]
    assert speaker.chimes == 1
    assert loop.state is State.IDLE


@dataclass
class Probabilities:
    """A VAD that rates the frames it is given in order, with one scripted probability each."""

    scores: list[float]
    seen: int = 0

    def speech_probability(self, frame: NDArray[np.int16]) -> float:
        del frame
        score = self.scores[self.seen]
        self.seen += 1
        return score

    def reset(self) -> None:
        pass


def _capture(scores: list[float], cfg: AudioConfig) -> voice.Utterance:
    return voice.capture_utterance(iter([SILENCE] * len(scores)), Probabilities(scores), cfg)


HYSTERESIS = AudioConfig(
    vad_threshold=0.5, vad_neg_threshold=0.35, end_silence_s=0.3, no_speech_timeout_s=1.0
)


def test_speech_goes_on_while_the_probability_stays_above_the_exit_threshold() -> None:
    # Two frames of speech, six that dip between the thresholds (a breath, a trailing syllable),
    # then four of silence: 0.32 s, over the 0.3 s that ends an utterance.
    heard = _capture([0.9] * 2 + [0.4] * 6 + [0.1] * 4 + [0.1], HYSTERESIS)

    assert heard.reason == "end of speech"
    assert heard.samples is not None
    assert len(heard.samples) == 12 * FRAME
    assert heard.speech_s == pytest.approx(2 * voice.FRAME_S)  # only the entry threshold counts


def test_equal_thresholds_end_speech_as_soon_as_it_dips() -> None:
    cfg = HYSTERESIS.model_copy(update={"vad_neg_threshold": 0.5})

    heard = _capture([0.9] * 2 + [0.4] * 6 + [0.1] * 4 + [0.1], cfg)

    assert heard.samples is not None
    assert len(heard.samples) == 6 * FRAME  # the first four dipping frames are the silence


def test_continuous_speech_is_cut_at_the_length_cap() -> None:
    cfg = HYSTERESIS.model_copy(update={"max_utterance_s": 2.0})
    cap_frames = round(cfg.max_utterance_s / voice.FRAME_S)
    scores = Probabilities([0.9] * (cap_frames + 15))
    frames = iter([SILENCE] * len(scores.scores))

    heard = voice.capture_utterance(frames, scores, cfg)

    assert heard.reason == "length cap"
    assert heard.samples is not None
    assert len(heard.samples) == cap_frames * FRAME
    assert scores.seen == cap_frames  # the rest of the stream is left for the loop to read
    assert len(list(frames)) == 15


def test_speech_that_ends_just_under_the_length_cap_is_not_cut() -> None:
    cfg = HYSTERESIS.model_copy(update={"max_utterance_s": 2.0})
    cap_frames = round(cfg.max_utterance_s / voice.FRAME_S)

    heard = _capture([0.9] * (cap_frames - 5) + [0.0] * 4, cfg)

    assert heard.reason == "end of speech"


def test_a_probability_between_the_thresholds_does_not_start_an_utterance() -> None:
    heard = _capture([0.4] * 14, HYSTERESIS)

    assert heard.samples is None
    assert heard.reason == "no speech"


@pytest.mark.parametrize("live", [1, 3])
def test_the_wake_words_own_tail_is_kept_but_not_counted_as_speech(live: int) -> None:
    scores = [0.9] * 3 + [0.9] * live + [0.0] * 5

    heard = voice.capture_utterance(
        iter([SILENCE] * len(scores)), Probabilities(scores), HYSTERESIS, lead_frames=3
    )

    assert heard.samples is not None
    assert len(heard.samples) == (3 + live + 4) * FRAME  # the tail and the request both kept
    assert heard.speech_s == pytest.approx(live * voice.FRAME_S)


def test_the_wake_words_own_tail_alone_starts_no_request() -> None:
    scores = [0.9] * 4 + [0.0] * 8

    heard = voice.capture_utterance(
        iter([SILENCE] * len(scores)), Probabilities(scores), HYSTERESIS, lead_frames=4
    )

    assert heard.samples is None  # still waiting for the request when the stream ended


@pytest.mark.parametrize(("gap", "tail_kept"), [(0, True), (1, True), (2, False), (3, False)])
def test_the_tail_is_kept_only_when_the_request_follows_within_the_pre_roll(
    gap: int, *, tail_kept: bool
) -> None:
    scores = [0.9] * 4 + [0.0] * gap + [0.9] * 3 + [0.0] * 4

    heard = voice.capture_utterance(
        iter([SILENCE] * len(scores)), Probabilities(scores), HYSTERESIS, lead_frames=4
    )

    assert heard.samples is not None
    # Within 160 ms the tail is the request's own start; later, none of it is kept, however
    # far back the lead-in before speech reaches.
    before = 4 + gap if tail_kept else gap
    assert len(heard.samples) == (before + 3 + 4) * FRAME


def test_a_third_of_a_second_before_the_first_speech_is_kept() -> None:
    """Speech starts softly before the voice detector is sure of it: its first sound is kept."""
    scores = [0.0] * 10 + [0.9] * 3 + [0.0] * 4
    frames = [np.full(FRAME, number, dtype=np.int16) for number in range(len(scores))]

    heard = voice.capture_utterance(iter(frames), Probabilities(scores), HYSTERESIS)

    assert heard.samples is not None
    first = int(heard.samples[0])  # the number of the earliest frame kept
    assert (10 - first) * voice.FRAME_S >= 0.3


def test_the_wait_for_a_request_starts_after_the_wake_words_tail() -> None:
    # 12 frames of silence (0.96 s) after the tail is within the 1 s no-speech timeout.
    scores = [0.9] * 4 + [0.0] * 12 + [0.9] * 3 + [0.0] * 4

    heard = voice.capture_utterance(
        iter([SILENCE] * len(scores)), Probabilities(scores), HYSTERESIS, lead_frames=4
    )

    assert heard.speech_s == pytest.approx(3 * voice.FRAME_S)


def test_a_pause_after_the_wake_word_does_not_end_the_request() -> None:
    # The keyword's tail, then a pause longer than the trailing silence that ends a request (the
    # owner draws breath after "Hey Jarvis"), then the request itself.
    scores = [0.9] * 4 + [0.0] * 6 + [0.9] * 3 + [0.0] * 4

    heard = voice.capture_utterance(
        iter([SILENCE] * len(scores)), Probabilities(scores), HYSTERESIS, lead_frames=4
    )

    assert heard.reason == "end of speech"
    assert heard.speech_s == pytest.approx(3 * voice.FRAME_S)
    assert heard.samples is not None
    pre_roll = voice.PRE_ROLL_FRAMES - 1
    assert len(heard.samples) == (pre_roll + 3 + 4) * FRAME  # not the tail: the pause came first


def test_a_click_after_the_wake_word_is_not_a_request() -> None:
    agent = Agent()
    speaker = Speaker()

    def fail(_samples: NDArray[np.int16]) -> str:
        pytest.fail("a click was sent to the transcriber")

    _run(_loop(agent, Mic(WAKE, SPEECH, *[SILENCE] * 5), speaker, transcribe=fail))

    assert agent.calls == []
    assert speaker.said == []  # no apology either: nothing was asked


def test_two_frames_of_speech_after_the_wake_word_are_a_request() -> None:
    agent = Agent()

    _run(_loop(agent, Mic(WAKE, SPEECH, SPEECH, *[SILENCE] * 5), Speaker()))

    assert len(agent.calls) == 1


class LateWake(Wake):
    """A wake word that is heard late (Azure), so the loop is handed frames from its tail."""

    def __init__(self, lead: list[NDArray[np.int16]]) -> None:
        super().__init__()
        self._lead = lead

    def after_wake(self) -> list[NDArray[np.int16]]:
        lead, self._lead = self._lead, []
        return lead


@pytest.mark.parametrize(("live", "calls"), [(1, 0), (2, 1)])
def test_the_minimum_speech_is_asked_of_the_request_not_the_keywords_tail(
    live: int, calls: int
) -> None:
    agent = Agent()
    mic = Mic(WAKE, *[SPEECH] * live, *[SILENCE] * 5)

    _run(_loop(agent, mic, Speaker(), wake=LateWake([SPEECH] * 3)))

    assert len(agent.calls) == calls


def test_a_short_request_heard_before_a_late_wake_word_was_reported_is_kept() -> None:
    # Azure reports the keyword 0.3-0.6 s after it ended: a short "stop" said at once is all in
    # the frames the wake word kept, none of it in the live microphone frames after them.
    agent = Agent()
    mic = Mic(WAKE, *[SILENCE] * 8)

    _run(_loop(agent, mic, Speaker(), wake=LateWake([SPEECH] * 9)))

    assert len(agent.calls) == 1


def test_a_click_after_the_wake_word_in_pc_audio_is_not_a_request() -> None:
    agent = Agent()
    pc = PcAudio(SILENCE, WAKE, SPEECH, *[SILENCE] * 16)
    mic = Mic(Idle(pc.ended.is_set), *[SILENCE] * 3)

    _run(_loop(agent, mic, Speaker(), pc=pc))

    assert agent.calls == []


@pytest.mark.parametrize("pause_frames", [0, 8])
def test_pc_audio_keeps_the_request_after_the_last_syllable_of_the_wake_phrase(
    pause_frames: int,
) -> None:
    command_frame = np.full(FRAME, 3, dtype=np.int16)

    class PcVad(Vad):
        @staticmethod
        @override
        def speech_probability(frame: NDArray[np.int16]) -> float:
            return 1.0 if frame[0] == command_frame[0] else Vad.speech_probability(frame)

    def transcribe(samples: NDArray[np.int16]) -> str:
        return "say meow" if command_frame[0] in samples else ""

    agent = Agent()
    pc = PcAudio(
        WAKE, SPEECH, SPEECH, *[SILENCE] * pause_frames, *[command_frame] * 3, *[SILENCE] * 16
    )
    mic = Mic(Idle(pc.ended.is_set), *[SILENCE] * 3)
    loop = VoiceLoop(
        agent, mic, Wake(), Vad(), Speaker(), CFG, transcribe, pc=PcListener(pc, Wake(), PcVad())
    )

    _run(loop)

    assert agent.calls == [("say meow", Origin.PC_AUDIO)]


def test_a_pc_wake_followed_by_a_click_logs_why_it_was_dropped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="jarvis_host.voice")
    agent = Agent()
    pc = PcAudio(SILENCE, WAKE, SPEECH, *[SILENCE] * 20)
    mic = Mic(Idle(pc.ended.is_set), *[SILENCE] * 3)

    _run(_loop(agent, mic, Speaker(), pc=pc))

    assert agent.calls == []
    assert "dropped a PC audio request: 0.08 s of speech is too little" in caplog.messages


def test_every_pc_frame_the_watcher_reads_is_heard_for_pc_audio_listen() -> None:
    hearing = Hearing()
    pc = PcAudio(SILENCE, WAKE, SPEECH, SPEECH, *[SILENCE] * 5)
    agent = Agent()
    mic = Mic(Idle(lambda: pc.ended.is_set() and agent.called.is_set()), *[SILENCE] * 3)

    _run(_loop(agent, mic, Speaker(), pc=pc, hearing=hearing))

    # The frames a PC request was captured from are heard too.
    assert hearing.fed[:9] == [0, 2, 1, 1, 0, 0, 0, 0, 0]


def test_no_pc_frame_is_heard_while_nothing_listens_or_jarvis_speaks() -> None:
    for hearing, speaker in [(Hearing(wants=False), Speaker()), (Hearing(), Speaker(busy=True))]:
        pc = PcAudio(SILENCE, SPEECH, *[SILENCE] * 3)
        mic = Mic(Idle(pc.ended.is_set), *[SILENCE] * 3)

        _run(_loop(Agent(), mic, speaker, pc=pc, hearing=hearing))

        assert hearing.fed == []


def test_a_pause_drops_what_pc_audio_listen_holds_and_hears_nothing_meanwhile() -> None:
    hearing = Hearing()
    paused = threading.Event()
    pc = PcAudio(SPEECH, paused.set, SPEECH, SPEECH)
    mic = Mic(Idle(lambda: bool(hearing.forgot_after)), *[SILENCE] * 10)

    _run(_loop(Agent(), mic, Speaker(), pc=pc, hearing=hearing, paused=paused.is_set))

    assert hearing.forgot_after == [1]  # once for the pause, not once a frame
    assert hearing.fed == [1]  # the stream closed at the pause: nothing more was read


class EndingPcAudio:
    """PC audio whose one stream plays a script and ends, as a call that is over."""

    def __init__(self, *frames: NDArray[np.int16]) -> None:
        super().__init__()
        self._frames = frames
        self.ended = threading.Event()

    def sessions(self) -> Generator[Generator[NDArray[np.int16]]]:
        yield self._session()
        self.ended.set()
        pause = threading.Event()
        while True:
            pause.wait(0.002)
            yield from ()

    def _session(self) -> Generator[NDArray[np.int16]]:
        yield from self._frames

    def drain(self) -> None:
        pass


def test_the_end_of_a_pc_stream_drops_the_recall_but_not_a_listen_that_runs() -> None:
    hearing = Hearing()
    pc = EndingPcAudio(SPEECH, SPEECH)
    mic = Mic(Idle(pc.ended.is_set), *[SILENCE] * 3)

    _run(_loop(Agent(), mic, Speaker(), pc=pc, hearing=hearing))

    assert hearing.recall_dropped_after[:1] == [2]
    assert hearing.forgot_after == []


def test_a_listen_running_when_the_pc_stream_ends_keeps_what_it_heard() -> None:
    hearing = PcHearing(10, grace_s=0)
    result: list[list[NDArray[np.int16]] | None] = []
    listener = threading.Thread(target=lambda: result.append(hearing.listen(1.0)), daemon=True)
    listener.start()
    until(lambda: hearing.wants and listener.is_alive())()
    pc = EndingPcAudio(SPEECH, SPEECH, SPEECH)
    mic = Mic(Idle(lambda: pc.ended.is_set() and not listener.is_alive()), *[SILENCE] * 3)

    _run(_loop(Agent(), mic, Speaker(), pc=pc, hearing=hearing))

    listener.join(WAIT_S)
    frames = result[0]
    assert frames is not None
    assert len(frames) == 3  # the stream's frames, not None for a pause


def test_a_pc_capture_cut_short_by_a_pause_logs_why_it_was_dropped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="jarvis_host.voice")
    paused = threading.Event()
    agent = Agent()
    pc = PcAudio(WAKE, SPEECH, SPEECH, paused.set, *[SILENCE] * 5)
    dropped = "dropped a PC audio request: Jarvis was paused meanwhile"
    mic = Mic(Idle(lambda: dropped in caplog.messages), *[SILENCE] * 3)

    _run(_loop(agent, mic, Speaker(), pc=pc, paused=paused.is_set))

    assert agent.calls == []


def test_the_pc_queue_keeps_the_earliest_requests_when_full(
    caplog: pytest.LogCaptureFixture,
) -> None:
    loop = _loop(Agent(), Mic(), Speaker(), pc=PcAudio())
    waiting = loop._pc_heard
    for n in range(voice.MAX_PC_REQUESTS):
        waiting.put_nowait(voice.PcRequest(SPEECH, float(n), 0))

    listener = PcListener(PcAudio(), Wake(), Vad())
    loop._capture_pc(listener, iter([SPEECH, SPEECH, *[SILENCE] * 16]), 100.0)

    assert [waiting.get_nowait().wake_at for _ in range(voice.MAX_PC_REQUESTS)] == list(
        range(voice.MAX_PC_REQUESTS)
    )
    assert "dropped a PC audio request: the request queue is full" in caplog.messages


@pytest.mark.parametrize(
    ("muted", "why"), [(False, "Jarvis was paused"), (True, "PC audio was muted")]
)
def test_a_pc_request_queued_as_jarvis_pauses_is_dropped_with_a_log_line(
    caplog: pytest.LogCaptureFixture, muted: bool, why: str
) -> None:
    # Muted: PC audio's switch drops it as a pause does, and leaves the microphone alone.
    caplog.set_level(logging.INFO, logger="jarvis_host.voice")
    agent = Agent()
    holder: list[VoiceLoop] = []
    mute = PcMute()
    pausing = threading.Event()  # until then nothing is asked, or the loop could take it

    def queued() -> bool:
        return bool(holder) and not holder[0]._pc_heard.empty()  # the request is waiting

    def pause() -> None:
        pausing.set()
        until(queued)()
        if muted:
            mute.set(on=True)
        else:
            mic.pause()  # before the loop's next frame, so it never takes the request

    def resume_soon() -> None:
        threading.Thread(target=mic.resume, daemon=True).start()

    script = Capture(SILENCE, pause, resume_soon, *[SILENCE] * 5)
    mic = PausableMic(script)
    pc = PcAudio(until(pausing.is_set), WAKE, SPEECH, SPEECH, *[SILENCE] * 5)
    loop = VoiceLoop(
        agent,
        mic,
        Wake(),
        Vad(),
        Speaker(),
        CFG,
        lambda _samples: "pause the music",
        pc=PcListener(pc, Wake(), Vad()),
        paused=lambda: mic.paused,
        pc_mute=mute,
    )
    holder.append(loop)

    _run(loop)

    assert agent.calls == []
    assert f"dropped a PC audio request: {why} meanwhile" in caplog.messages


def test_a_failing_request_is_apologised_for_and_the_loop_keeps_listening() -> None:
    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        if len(agent.calls) == 1:
            msg = "boom"
            raise RuntimeError(msg)
        return "Skipped."

    agent = Agent(reply)
    speaker = Speaker()

    _run(_loop(agent, Mic(*REQUEST, *REQUEST), speaker))

    assert len(agent.calls) == 2
    assert speaker.said == [voice.SORRY_INTERNAL, "Skipped."]


def test_an_apology_that_cannot_be_spoken_does_not_end_the_loop() -> None:
    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        msg = "boom"
        raise RuntimeError(msg)

    agent = Agent(reply)

    _run(_loop(agent, Mic(*REQUEST, *REQUEST), Speaker(broken=True)))

    assert len(agent.calls) == 2


@pytest.fixture
def answer_is_pc_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    """The answer heard while PC audio spoke is that audio played back through the speakers."""

    def never(_self: VoiceLoop, _samples: object) -> bool:
        return False

    monkeypatch.setattr(VoiceLoop, "_own_voice", never)


def test_a_wake_heard_in_pc_audio_while_capturing_makes_the_request_pc_audio() -> None:
    """Regression: the owner's request was also heard through PC audio and acted on twice."""
    pc_woke = threading.Event()
    holder: list[VoiceLoop] = []
    pc = PcAudio(
        until(lambda: bool(holder) and holder[0].state is State.CAPTURE), WAKE, pc_woke.set
    )
    agent = Agent()
    mic = Mic(WAKE, until(pc_woke.is_set), SPEECH, SPEECH, *[SILENCE] * 5, *[SILENCE] * 5)
    loop = _loop(agent, mic, Speaker(), pc=pc)
    holder.append(loop)

    _run(loop)

    assert agent.calls == [("pause the music", Origin.PC_AUDIO)]
    assert agent.commands == [Reach.ANY]  # PC audio keeps asking for the owner's yes (ADR 0003)


def test_a_new_pc_wake_does_not_erase_the_mic_requests_pc_origin() -> None:
    clock = Clock()
    pc_woke = threading.Event()
    transcribing = threading.Event()
    pc_woke_again = threading.Event()
    holder: list[VoiceLoop] = []
    pc = PcAudio(
        until(lambda: holder[0].state is State.CAPTURE),
        WAKE,
        pc_woke.set,
        until(transcribing.is_set),
        WAKE,
        pc_woke_again.set,
    )
    mic = Mic(WAKE, until(pc_woke.is_set), SPEECH, SPEECH, *[SILENCE] * 6)
    agent = Agent()

    def transcribe(_samples: NDArray[np.int16]) -> str:
        clock.now += 3.0
        transcribing.set()
        until(pc_woke_again.is_set)()
        return "pause the music"

    loop = _loop(agent, mic, Speaker(), pc=pc, clock=clock, transcribe=transcribe)
    holder.append(loop)

    _run(loop)

    assert agent.calls == [("pause the music", Origin.PC_AUDIO)]


def test_the_direct_pc_capture_is_kept_when_the_wake_echoes_into_the_microphone() -> None:
    pc_capturing = threading.Event()
    mic_spoke = threading.Event()
    echo = SPEECH.copy()
    echo[-1] = 3
    pc = PcAudio(
        WAKE,
        SPEECH,
        pc_capturing.set,
        until(mic_spoke.is_set),
        SPEECH,
        *[SILENCE] * 16,
    )
    agent = Agent()
    mic = Mic(
        until(pc_capturing.is_set),
        WAKE,
        echo,
        echo,
        mic_spoke.set,
        *[SILENCE] * 10,
        Idle(agent.called.is_set),
    )
    loop = _loop(
        agent,
        mic,
        Speaker(),
        pc=pc,
        transcribe=lambda samples: "echo" if echo[-1] in samples else "direct",
    )

    _run(loop)

    assert agent.commands == [Reach.ANY]
    assert agent.calls == [("direct", Origin.PC_AUDIO)]


def test_pc_requests_are_taken_even_within_the_old_cooldown() -> None:
    agent = Agent()
    clock = Clock()
    pc_request = [WAKE, SPEECH, SPEECH, *[SILENCE] * 16]
    pc = PcAudio(
        *pc_request,
        Idle(lambda: len(agent.calls) == 1 and holder[0].state is State.IDLE),
        clock.advance(1.0),
        *pc_request,
    )
    holder: list[VoiceLoop] = []
    mic = Mic(Idle(pc.ended.is_set), *[SILENCE] * 3)
    loop = _loop(
        agent,
        mic,
        Speaker(),
        pc=pc,
        clock=clock,
        cfg=CFG,
    )
    holder.append(loop)

    _run(loop)

    assert len(agent.calls) == 2
    assert {origin for _text, origin in agent.calls} == {Origin.PC_AUDIO}


def test_the_pc_watcher_survives_an_error_and_keeps_listening() -> None:
    agent = Agent()
    pc = PcAudio(SILENCE, WAKE, SPEECH, SPEECH, *[SILENCE] * 5)
    mic = Mic(Idle(agent.called.is_set), *[SILENCE] * 3)

    _run(_loop(agent, mic, Speaker(), pc=pc, pc_wake=Wake(failures=1)))

    assert agent.calls == [("pause the music", Origin.PC_AUDIO)]


def test_a_pc_capture_in_progress_waits_for_the_owners_request() -> None:
    clock = Clock()
    pc_woke = threading.Event()
    pc_done = threading.Event()
    agent = Agent()
    pc = PcAudio(
        WAKE,
        SPEECH,
        pc_woke.set,
        until(agent.called.is_set),
        SPEECH,
        *[SILENCE] * 16,
        pc_done.set,
    )
    mic = Mic(
        until(pc_woke.is_set), clock.advance(3.0), *REQUEST, until(pc_done.is_set), *[SILENCE] * 3
    )
    loop = _loop(agent, mic, Speaker(), pc=pc, clock=clock)

    _run(loop)

    assert agent.calls == [
        ("pause the music", Origin.OWNER_SPEECH),
        ("pause the music", Origin.PC_AUDIO),
    ]


def test_no_reply_is_spoken_once_jarvis_is_stopping() -> None:
    stop = threading.Event()
    cancelled: list[bool] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        stop.set()
        cancelled.append(hooks.cancelled())
        return "Paused."

    speaker = Speaker()
    loop = _loop(Agent(reply), Mic(*REQUEST), speaker)

    loop.run(stop.is_set)

    assert cancelled == [True]
    assert speaker.said == []


def test_the_sound_levels_of_each_request_are_logged_as_numbers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvis_host.voice")
    agent = Agent()

    _run(_loop(agent, Mic(*REQUEST), Speaker()))

    assert len(agent.calls) == 1
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("levels: ")]
    assert len(lines) == 1
    assert "dBFS" in lines[0]
    assert all(
        record.levelno == logging.DEBUG
        for record in caplog.records
        if record.getMessage().startswith("levels: ")
    )


def test_the_timing_of_each_request_is_logged_for_debugging_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvis_host.voice")

    _run(_loop(Agent(), Mic(*REQUEST), Speaker()))

    timings = [r for r in caplog.records if r.getMessage().startswith("timing: ")]
    assert len(timings) == 1
    assert timings[0].levelno == logging.DEBUG


def test_owner_utterances_are_kept_privately_when_debugging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "utterances"
    monkeypatch.setenv("JARVIS_DEBUG_AUDIO_DIR", str(folder))

    _run(_loop(Agent(), Mic(*REQUEST, *REQUEST), Speaker()))

    kept = list(folder.iterdir())
    assert len(kept) == 2
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert {stat.S_IMODE(path.stat().st_mode) for path in kept} == {0o600}


def test_the_audit_names_the_microphone_wav_on_the_request_that_used_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "utterances"
    monkeypatch.setenv("JARVIS_DEBUG_AUDIO_DIR", str(folder))
    audit = AuditLog(None)
    model = ScriptedModel([say("Heard you.")])
    agent = RealAgent(model, Registry([no_action_operation()]), "system", audit, {})

    _run(_loop(agent, Mic(*REQUEST), Speaker(), audit=audit, heard="Say something short"))

    (wav,) = folder.iterdir()
    (request,) = (event for event in audit.events if event["event"] == "request")
    assert request["input_recording"] == wav.name


def test_a_debug_folder_that_cannot_be_written_does_not_stop_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    monkeypatch.setenv("JARVIS_DEBUG_AUDIO_DIR", str(blocker))
    agent = Agent()

    _run(_loop(agent, Mic(*REQUEST), Speaker()))

    assert len(agent.calls) == 1


def test_a_failed_wav_write_leaves_no_recording_to_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "utterances"
    monkeypatch.setenv("JARVIS_DEBUG_AUDIO_DIR", str(folder))

    def interrupted(target: BinaryIO, _samples: NDArray[np.int16]) -> None:
        target.write(b"part of the WAV")
        msg = "write failed"
        raise OSError(msg)

    monkeypatch.setattr(voice_capture, "write_wav", interrupted)
    agent = Agent()

    _run(_loop(agent, Mic(*REQUEST), Speaker()))

    assert len(agent.calls) == 1
    assert not list(folder.iterdir())


def test_pc_audio_is_never_kept_when_debugging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "utterances"
    monkeypatch.setenv("JARVIS_DEBUG_AUDIO_DIR", str(folder))
    agent = Agent()
    pc = PcAudio(WAKE, SPEECH, SPEECH, *[SILENCE] * 5)
    mic = Mic(Idle(agent.called.is_set), *[SILENCE] * 3)

    _run(_loop(agent, mic, Speaker(), pc=pc))

    assert agent.calls == [("pause the music", Origin.PC_AUDIO)]
    assert not folder.exists() or not list(folder.iterdir())


def test_the_wake_chime_plays_while_the_request_is_already_being_heard() -> None:
    """Words said right after the wake word were lost while the chime played and was drained."""
    capturing = threading.Event()
    speaker = Speaker(during_chime=until(capturing.is_set))
    drains_before_capture: list[int] = []

    def first_capture_frame() -> None:
        drains_before_capture.append(mic.drained)
        capturing.set()

    agent = Agent()
    mic = Mic(WAKE, first_capture_frame, *REQUEST[1:])

    _run(_loop(agent, mic, speaker))

    assert drains_before_capture == [0]
    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]


def test_a_pc_wake_during_a_pc_capture_still_marks_the_mic_request_as_pc_audio() -> None:
    """PC audio: "Hey Jarvis ... (3 s) ... Hey Jarvis, play X"; the mic hears the second wake."""
    clock = Clock()
    pc_woke = threading.Event()
    pc_second = threading.Event()
    holder: list[VoiceLoop] = []
    agent = Agent()
    pc = PcAudio(
        WAKE,
        SPEECH,
        pc_woke.set,
        until(lambda: bool(holder) and holder[0].state is State.CAPTURE),
        WAKE,  # the same wake word the mic is hearing through the speakers right now
        pc_second.set,
        SPEECH,
        SPEECH,
        *[SILENCE] * 5,
    )
    mic = Mic(
        until(pc_woke.is_set),
        clock.advance(3.0),
        WAKE,
        until(pc_second.is_set),
        SPEECH,
        SPEECH,
        *[SILENCE] * 5,
        *[SILENCE] * 5,
    )
    loop = _loop(agent, mic, Speaker(), pc=pc, clock=clock)
    holder.append(loop)

    _run(loop)

    assert agent.calls[0][1].value == "pc_audio", agent.calls


def test_pc_requests_said_while_busy_are_answered_in_order() -> None:
    queued = threading.Event()

    def reply(text: str, _hooks: Hooks, _origin: Origin) -> str:
        if text == "first":
            assert queued.wait(WAIT_S)
        return "Done."

    def request(marker: int) -> list[NDArray[np.int16]]:
        speech = SPEECH.copy()
        speech[1:] = marker
        return [WAKE, speech, speech, *[SILENCE] * 16]

    agent = Agent(reply)
    pc = PcAudio(*request(3), Idle(agent.called.is_set), *request(4), *request(5), queued.set)
    mic = Mic(Idle(pc.ended.is_set), *[SILENCE] * 30)
    words = {3: "first", 4: "second", 5: "third"}
    loop = _loop(agent, mic, Speaker(), pc=pc, transcribe=lambda pcm: words[int(pcm.max())])

    _run(loop)

    assert agent.calls == [
        ("first", Origin.PC_AUDIO),
        ("second", Origin.PC_AUDIO),
        ("third", Origin.PC_AUDIO),
    ]


@dataclass
class WindowWake:
    """Like the real wake model: fires on the third of three wake frames; reset clears them."""

    seen: list[int] = field(default_factory=list[int])

    def heard(self, frame: NDArray[np.int16]) -> bool:
        self.seen = [*self.seen[-2:], int(frame[0])]
        return self.seen == [3, 4, 5]

    def reset(self) -> None:
        self.seen = []


def test_a_pc_wake_heard_after_the_mics_still_marks_the_request_pc_audio() -> None:
    """The PC stream finishes the second wake word two frames after the mic does.

    With every PC output listened to (`pc_audio_apps` empty) a PC capture gives way to the
    microphone's request, so there is one request to mark. With named apps the capture runs on and
    is answered after it (`test_a_pc_capture_in_progress_waits_for_the_owners_request`): two
    requests, and whether the second is served before the script ends is a race.
    """
    first, second, third = (np.full(FRAME, value, dtype=np.int16) for value in (3, 4, 5))
    clock = Clock()
    pc_woke = threading.Event()
    pc_second = threading.Event()
    holder: list[VoiceLoop] = []
    agent = Agent()
    pc = PcAudio(
        first,
        second,
        third,
        SPEECH,
        pc_woke.set,
        first,
        until(lambda: bool(holder) and holder[0].state is State.CAPTURE),
        second,
        third,
        pc_second.set,
        SPEECH,
        SPEECH,
        *[SILENCE] * 5,
    )
    mic = Mic(
        until(pc_woke.is_set),
        clock.advance(3.0),
        WAKE,
        until(pc_second.is_set),
        SPEECH,
        SPEECH,
        *[SILENCE] * 10,
    )
    loop = VoiceLoop(
        agent,
        mic,
        Wake(),
        Vad(),
        Speaker(),
        CFG.model_copy(update={"pc_audio_apps": []}),
        lambda _samples: "pause the music",
        pc=PcListener(pc, WindowWake(), Vad()),
        clock=clock,
        pc_retry_s=0,
    )
    holder.append(loop)

    _run(loop)

    assert [origin for _text, origin in agent.calls] == [Origin.PC_AUDIO]


@dataclass
class Playing(Speaker):
    """A speaker whose first `holds` speeches keep playing until spoken over or `release`d.

    A speech after them has played as soon as it is queued: the agent waits for its reply to be
    heard by `busy` (`Hooks.until_heard`), as the real speaker's turns false once it played.
    """

    holds: int = 1
    release: threading.Event = field(default_factory=threading.Event)
    play_s: float = WAIT_S  # how long a held speech plays when nobody speaks over it
    queued: list[str] = field(default_factory=list[str])
    on_hush: Callable[[], object] = lambda: None
    _over: threading.Event = field(default_factory=threading.Event)

    @override
    def queue(
        self, text: str, *, track_reply: bool = False, after: Callable[[], object] | None = None
    ) -> None:
        super().queue(text, track_reply=track_reply, after=after)
        self.queued.append(text)
        self.busy = self.busy or self.holds > 0

    @override
    def wait(self) -> None:
        if self.busy and self.holds > 0:
            self.holds -= 1
            for _ in range(int(self.play_s / 0.002)):
                if self._over.is_set() or self.release.is_set():
                    break
                self._over.wait(0.002)
            else:
                if self.play_s >= WAIT_S:
                    pytest.fail("the speech was never spoken over")
        self.busy = False
        self._over.clear()
        super().wait()

    @override
    def hush(self) -> None:
        super().hush()
        self.on_hush()
        if self.busy:
            self.holds = max(0, self.holds - 1)  # the speech spoken over is over
        self.busy = False
        self._over.set()


@pytest.mark.parametrize(
    ("settings", "accepts"),
    [({}, True), ({"pc_audio_apps": []}, False), ({"barge_in": False}, False)],
)
def test_only_selected_pc_apps_can_interrupt_a_reply_to_pc_audio(
    settings: dict[str, object], accepts: bool
) -> None:
    speaker = Playing()
    agent = Agent(lambda _text, _hooks, _origin: "Here's the answer.")
    pc_request = [WAKE, SPEECH, SPEECH, *[SILENCE] * 16]
    pc = PcAudio(
        *pc_request,
        until(lambda: speaker.busy),
        *pc_request,
        *[SILENCE] * 16,
        speaker.release.set,
    )
    calls = 1 if settings.get("pc_audio_apps") == [] else 2
    mic = Mic(Idle(lambda: pc.ended.is_set() and len(agent.calls) == calls), *[SILENCE] * 5)
    cfg = CFG.model_copy(update=settings)

    _run(_loop(agent, mic, speaker, pc=pc, cfg=cfg))

    assert [origin for _text, origin in agent.calls] == [Origin.PC_AUDIO] * calls
    assert speaker.hushed == int(accepts)


@pytest.mark.parametrize("settings", [{}, {"pc_audio_apps": []}])
def test_a_wake_word_in_pc_audio_never_interrupts_a_reply_to_the_owner(
    settings: dict[str, object],
) -> None:
    speaker = Playing()
    agent = Agent(lambda _text, _hooks, _origin: "Here's the answer.")
    pc = PcAudio(
        until(lambda: speaker.busy), WAKE, SPEECH, SPEECH, *[SILENCE] * 16, speaker.release.set
    )
    mic = Mic(*REQUEST, Idle(speaker.release.is_set), *[SILENCE] * 5)

    _run(_loop(agent, mic, speaker, pc=pc, cfg=CFG.model_copy(update=settings)))

    origins = [Origin.OWNER_SPEECH]
    if settings.get("pc_audio_apps") != []:
        origins.append(Origin.PC_AUDIO)
    assert [origin for _text, origin in agent.calls] == origins
    assert speaker.hushed == 0


@pytest.mark.parametrize("pc_first", [True, False])
def test_a_pc_wake_echo_in_the_mic_does_not_interrupt_an_owner_reply(pc_first: bool) -> None:
    speaker = Playing()
    agent = Agent()
    pc_woke, mic_woke = threading.Event(), threading.Event()

    class MicWake(Wake):
        @override
        def heard(self, frame: NDArray[np.int16]) -> bool:
            heard = super().heard(frame)
            if heard and speaker.busy:
                mic_woke.set()
            return heard

    pc = PcAudio(until(lambda: speaker.busy if pc_first else mic_woke.is_set()), WAKE, pc_woke.set)
    mic = Mic(
        *REQUEST,
        Idle(lambda: pc_woke.is_set() if pc_first else speaker.busy),
        WAKE,
        until(pc_woke.is_set),
        speaker.release.set,
        *REQUEST[1:],
    )
    cfg = CFG.model_copy(update={"pc_audio_apps": []})

    _run(_loop(agent, mic, speaker, pc=pc, cfg=cfg, wake=MicWake()))

    assert [origin for _text, origin in agent.calls] == [Origin.OWNER_SPEECH]
    assert speaker.hushed == 0


def _replies(*texts: str) -> tuple[Reply, list[Hooks]]:
    """An agent reply per request, keeping each request's hooks."""
    seen: list[Hooks] = []
    remaining = list(texts)

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        seen.append(hooks)
        return remaining.pop(0)

    return reply, seen


@pytest.mark.parametrize("pc_audio_enabled", [False, True])
def test_the_wake_word_while_jarvis_speaks_stops_it_and_takes_the_new_request(
    pc_audio_enabled: bool,
) -> None:
    reply, hooks = _replies("Here is a long answer.", "Skipped.")
    agent = Agent(reply)
    cancelled_after: list[bool] = []
    speaker = Playing(on_hush=lambda: cancelled_after.append(hooks[0].cancelled()))
    mic = Mic(
        *REQUEST,
        until(lambda: speaker.busy),
        SILENCE,
        WAKE,
        SPEECH,
        SPEECH,
        SPEECH,
        *[SILENCE] * 5,
    )

    _run(_loop(agent, mic, speaker, pc=PcAudio() if pc_audio_enabled else None))

    assert speaker.hushed == 1
    assert cancelled_after == [True]  # the first request was told to stop
    assert len(agent.calls) == 2
    assert speaker.said == ["Here is a long answer.", "Skipped."]
    assert speaker.chimes == 2  # the new request is greeted like any other


@pytest.mark.parametrize("preamble", ["", "Give me a moment."])
def test_the_wake_word_while_jarvis_is_working_steers_the_request(preamble: str) -> None:
    # Owner, 2026-12-03: words said over Jarvis's work steer the request in flight, in the same
    # turn, instead of ending it and starting a new one (they did until then).
    working, interrupted = threading.Event(), threading.Event()
    requests = iter(("look this up", "never mind"))
    seen: list[list[dict[str, Any]]] = []

    class Model:
        @staticmethod
        def is_loaded() -> bool:
            return True

        @staticmethod
        def chat(
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
            *,
            on_delta: Callable[[Delta], None] | None = None,
            **_options: object,
        ) -> dict[str, Any]:
            del tools
            seen.append(list(messages))
            if working.is_set():
                return say("Okay.")
            if preamble and on_delta is not None:
                on_delta(Delta(text=f"{preamble} I can"))
            working.set()
            assert interrupted.wait(1)
            return say("The old answer.")  # the final text came back without a streaming delta

    class QuickSpeaker(Speaker):
        @override
        def hush(self) -> None:
            super().hush()
            interrupted.set()

    audit = AuditLog(None)
    agent = RealAgent(Model(), Registry([no_action_operation()]), "system", audit, {})
    speaker = QuickSpeaker()
    mic = Mic(*REQUEST, until(working.is_set), WAKE, *REQUEST[1:])

    _run(_loop(agent, mic, speaker, transcribe=lambda _samples: next(requests)))

    assert speaker.said == ([preamble, "Okay."] if preamble else ["Okay."])
    assert [e["text"] for e in audit.events if e["event"] == "request"] == ["look this up"]
    steered = [(e["text"], e["origin"]) for e in audit.events if e["event"] == "steered"]
    assert steered == [("never mind", "owner_speech")]
    replies = [e for e in audit.events if e["event"] == "reply"]
    assert [(e["text"], e.get("stopped")) for e in replies] == [("Okay.", None)]
    said_over = "(The owner adds, while you work on this request:) never mind"
    assert said_over in [str(m.get("content")) for m in seen[-1]]


def test_no_frame_is_read_twice_when_the_wake_word_over_work_steers_it() -> None:
    working = threading.Event()
    requests = iter(("look this up", "never mind"))
    steers: list[str | Steer] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        working.set()
        until(hooks.steering)()  # held while the owner is heard, then steered
        steers.extend(hooks.steer())
        return "Okay."

    agent, speaker = Agent(reply), Speaker()
    mic = CheckingMic(*REQUEST, until(working.is_set), WAKE, *REQUEST[1:])

    _run(_loop(agent, mic, speaker, transcribe=lambda _samples: next(requests)))

    assert not mic.overlapped
    assert mic.readers[:2] == ["loop", "watcher"]  # the watcher read during the work
    assert [text for text, _origin in agent.calls] == ["look this up"]
    assert steers == [Steer("never mind", Origin.OWNER_SPEECH)]
    assert speaker.said == ["Okay."]
    assert (speaker.held, speaker.resumed, speaker.hushed) == (1, 0, 1)


def test_no_frame_is_read_twice_while_a_wake_alone_holds_the_work_and_hands_the_mic_back() -> None:
    working = threading.Event()
    requests = iter(("look this up", "and this"))

    def reply(text: str, _hooks: Hooks, _origin: Origin) -> str:
        if text == "and this":
            return "Second."
        working.set()
        until(lambda: speaker.resumed == 1)()  # the wake word alone: held, then let go
        return "First."

    agent, speaker = Agent(reply), Speaker()
    # The watcher hears out the silence after the wake word; the next request is said once the
    # loop has the microphone back (`drain` runs as it takes it).
    mic = CheckingMic(
        *REQUEST,
        until(working.is_set),
        WAKE,
        *[SILENCE] * 30,
        Idle(lambda: mic.drained >= 1),
        *REQUEST,
    )

    _run(_loop(agent, mic, speaker, transcribe=lambda _samples: next(requests)))

    assert not mic.overlapped
    assert mic.readers == ["loop", "watcher", "loop"]
    assert (speaker.held, speaker.resumed, speaker.hushed) == (1, 1, 0)
    assert [text for text, _origin in agent.calls] == ["look this up", "and this"]
    assert speaker.said == ["First.", "Second."]


def test_no_frame_is_read_twice_when_the_loop_takes_the_mic_back_from_the_watcher() -> None:
    requests = iter(("look this up", "and this"))

    def reply(text: str, _hooks: Hooks, _origin: Origin) -> str:
        if text == "look this up":
            until(mic.watching.is_set)()  # the watcher is reading while the work goes on
            return "First."
        return "Second."

    agent, speaker = Agent(reply), Speaker()
    mic = CheckingMic(*REQUEST, Idle(lambda: mic.drained >= 1), *REQUEST)

    _run(_loop(agent, mic, speaker, transcribe=lambda _samples: next(requests)))

    assert not mic.overlapped
    assert mic.readers == ["loop", "watcher", "loop"]
    assert speaker.said == ["First.", "Second."]
    assert speaker.hushed == 0


def test_a_microphone_fake_fails_when_two_threads_read_it_at_once() -> None:
    release = threading.Event()
    mic = CheckingMic(until(release.is_set), SILENCE)
    reader = threading.Thread(target=lambda: next(mic.frames(), None))
    reader.start()
    until(lambda: mic.readers == ["loop"])()  # the first read is open, waiting in its script
    next(mic.frames(), None)  # a second reader arrives
    release.set()
    reader.join()

    assert mic.overlapped


@dataclass
class BargeWake(Wake):
    """Hears the wake frame only at the lower score a barge-in needs, and keeps one miss."""

    miss: str | None = None
    over_speech: int = 0

    @override
    def heard(self, frame: NDArray[np.int16]) -> bool:
        return False if frame[0] == WAKE[0] and self.over_speech else super().heard(frame)

    def heard_over_speech(self, frame: NDArray[np.int16]) -> bool:
        self.over_speech += 1
        return bool(frame[0] == WAKE[0])

    def closest_miss(self) -> str | None:
        miss, self.miss = self.miss, None
        return miss


def test_the_wake_word_over_jarvis_s_speech_is_held_to_the_barge_in_score() -> None:
    reply, _ = _replies("Here is a long answer.", "Skipped.")
    speaker = Playing()
    wake = BargeWake()
    mic = Mic(*REQUEST, until(lambda: speaker.busy), SILENCE, WAKE, *REQUEST[1:])

    _run(_loop(Agent(reply), mic, speaker, wake=wake))

    assert speaker.hushed == 1  # only the lower score heard it
    assert wake.over_speech > 0


def test_a_wake_score_that_fell_short_over_jarvis_s_speech_is_logged_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(
        logging.DEBUG, logger="jarvis_host.voice"
    )  # a measurement: INFO leaves it out (#126)
    speaker = Playing(play_s=0.05)
    wake = BargeWake(miss="yo_jarvis score 0.42 (threshold 0.50)")

    _run(
        _loop(Agent(lambda _t, _h, _o: "Here is a long answer."), Mic(*REQUEST), speaker, wake=wake)
    )

    assert (
        "no wake word while speaking; the closest was yo_jarvis score 0.42 (threshold 0.50)"
        in caplog.text
    )


def test_the_owner_can_switch_speaking_over_jarvis_off() -> None:
    agent = Agent(lambda _t, _h, _o: "Here is a long answer.")
    speaker = Playing(play_s=0.05)
    mic = Mic(*REQUEST, WAKE)  # with nobody listening, the wake is only heard after the speech

    _run(_loop(agent, mic, speaker, cfg=CFG.model_copy(update={"barge_in": False})))

    assert speaker.hushed == 0


def test_a_sentence_that_would_wake_jarvis_itself_is_not_spoken_over() -> None:
    agent = Agent(lambda _t, _h, _o: "Hey, Jarvis here.")
    speaker = Playing(interruptible=False)
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, speaker.release.set, SILENCE)

    _run(_loop(agent, mic, speaker))

    assert speaker.hushed == 0
    assert len(agent.calls) == 1  # the wake frame went to the watcher, which ignored it


def test_a_wake_word_over_jarvis_with_no_request_after_it_resumes_the_reply() -> None:
    went_on: list[bool] = []
    speaker = Playing()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Here is a long answer.")
        until(lambda: speaker.held == 1)()
        went_on.append(not hooks.cancelled())  # waits until the owner was heard out
        return ""

    # Nothing said for RESUME_AFTER_S after the wake word, though the owner's own setting
    # would wait longer for a request: the reply goes on.
    cfg = CFG.model_copy(update={"no_speech_timeout_s": 4.0})
    quiet = [SILENCE] * (round(RESUME_AFTER_S / FRAME_S) + 1)
    mic = Mic(
        *REQUEST,
        until(lambda: speaker.busy),
        WAKE,
        *quiet,
        until(lambda: speaker.resumed == 1),
        speaker.release.set,
        SILENCE,
    )

    _run(_loop(Agent(reply), mic, speaker, cfg=cfg))

    assert (speaker.held, speaker.resumed, speaker.hushed) == (1, 1, 0)
    assert went_on == [True]
    assert speaker.chimes == 2  # the wake word over the reply is greeted as any other


def test_words_said_over_held_speech_steer_the_reply_before_the_agent_goes_on() -> None:
    # Owner, 2026-12-03: they steer the request in flight; until then they ended it.
    went_on: list[bool] = []
    requests = iter(("tell me a story", "never mind"))
    speaker = Playing()
    speaker.on_hush = speaker.release.set  # hushed before its wait began: no later one waits

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Once upon a time.")
        until(lambda: speaker.held == 1)()
        went_on.append(not hooks.cancelled())  # waits while the words are heard out
        went_on.append(hooks.steering())  # ... which then wait to steer it
        return "Okay." if hooks.steer() else "The end."

    agent = Agent(reply)
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:])

    _run(_loop(agent, mic, speaker, transcribe=lambda _samples: next(requests)))

    assert went_on == [True, True]
    assert [text for text, _origin in agent.calls] == ["tell me a story"]
    assert (speaker.held, speaker.resumed, speaker.hushed) == (1, 0, 1)
    assert speaker.said == ["Once upon a time.", "Okay."]


# Practices audit V-03 step 1: with `audio.barge_in_mode = "speech"`, speaking over Jarvis holds it
# as the wake word does; the words heard are the start of the request, and the model decides.
SPOKEN_OVER = [SPEECH] * (round(voice.BARGE_SPEECH_S / FRAME_S) + 4)


def test_speech_over_jarvis_holds_it_and_steers_the_request_in_speech_mode() -> None:
    requests = iter(("tell me a story", "wait, a shorter one"))
    speaker = Playing()
    speaker.on_hush = speaker.release.set
    heard: list[int] = []
    steers: list[str | Steer] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Once upon a time.")
        until(lambda: speaker.held == 1)()
        assert not hooks.cancelled()  # the words said over it steer it (owner, 2026-12-03)
        steers.extend(hooks.steer())
        return "Okay."

    def transcribe(samples: NDArray[np.int16]) -> str:
        heard.append(len(samples))
        return next(requests)

    cfg = CFG.model_copy(update={"barge_in_mode": "speech"})
    mic = Mic(*REQUEST, until(lambda: speaker.busy), *SPOKEN_OVER, *[SILENCE] * 6)

    _run(_loop(Agent(reply), mic, speaker, cfg=cfg, transcribe=transcribe))

    assert (speaker.held, speaker.resumed, speaker.hushed) == (1, 0, 1)
    assert speaker.said == ["Once upon a time.", "Okay."]
    assert steers == [Steer("wait, a shorter one", Origin.OWNER_SPEECH)]
    assert heard[1] >= len(SPOKEN_OVER) * FRAME  # what held it is the start of the words


def test_a_short_sound_over_jarvis_does_not_hold_it_in_speech_mode() -> None:
    speaker = Playing(play_s=0.3)
    cfg = CFG.model_copy(update={"barge_in_mode": "speech"})
    short = [SPEECH] * (round(voice.BARGE_SPEECH_S / FRAME_S) - 2)
    mic = Mic(*REQUEST, until(lambda: speaker.busy), *short, *[SILENCE] * 6)

    _run(_loop(Agent(lambda _t, _h, _o: "Here is the answer."), mic, speaker, cfg=cfg))

    assert (speaker.held, speaker.hushed) == (0, 0)


def test_speech_over_jarvis_broken_by_silence_does_not_hold_it_in_speech_mode() -> None:
    speaker = Playing(play_s=0.3)
    cfg = CFG.model_copy(update={"barge_in_mode": "speech"})
    needed = round(voice.BARGE_SPEECH_S / FRAME_S)
    broken = [*[SPEECH] * (needed - 1), SILENCE] * 3  # more speech than a run, never one
    mic = Mic(*REQUEST, until(lambda: speaker.busy), *broken, *[SILENCE] * 6)

    _run(_loop(Agent(lambda _t, _h, _o: "Here is the answer."), mic, speaker, cfg=cfg))

    assert (speaker.held, speaker.hushed) == (0, 0)


def test_speech_between_two_sentences_starts_a_new_run_in_speech_mode() -> None:
    speaker = Playing(play_s=0.2)
    cfg = CFG.model_copy(update={"barge_in_mode": "speech"})
    needed = round(voice.BARGE_SPEECH_S / FRAME_S)
    between: list[bool] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("One.")
        until(lambda: bool(between))()  # the owner spoke on after the first sentence ended
        hooks.speak("Two.")
        return ""

    mic = Mic(
        *REQUEST,
        until(lambda: speaker.busy),
        *[SPEECH] * (needed - 1),  # over the first sentence: one frame short of a run
        lambda: setattr(speaker, "busy", False),  # the first sentence has been said
        SPEECH,  # while Jarvis does not speak: not over it
        lambda: between.append(True),
        until(lambda: speaker.busy),
        SPEECH,  # over the second sentence: a run only if the first one had carried on
        *[SILENCE] * 6,
    )

    _run(_loop(Agent(reply), mic, speaker, cfg=cfg))

    assert (speaker.held, speaker.hushed) == (0, 0)
    assert speaker.said == ["One.", "Two."]


def test_speech_over_jarvis_while_other_audio_plays_does_not_hold_it_in_speech_mode() -> None:
    speaker = Playing(play_s=0.3)
    cfg = CFG.model_copy(update={"barge_in_mode": "speech"})
    mic = Mic(*REQUEST, until(lambda: speaker.busy), *SPOKEN_OVER, *[SILENCE] * 6)

    _run(
        _loop(
            Agent(lambda _t, _h, _o: "Here is the answer."),
            mic,
            speaker,
            cfg=cfg,
            media=lambda: True,
        )
    )

    assert (speaker.held, speaker.hushed) == (0, 0)


def test_a_muted_microphone_hears_no_wake_word() -> None:
    agent = Agent()

    _run(_loop(agent, Mic(*REQUEST, *REQUEST), Speaker(), mic_muted=lambda: True))

    assert agent.calls == []


def test_a_pc_audio_request_in_flight_ends_when_pc_audio_is_muted() -> None:
    mute = PcMute()
    seen: list[bool] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        mute.set(on=True)  # the owner mutes PC audio while its request runs
        seen.append(hooks.cancelled())
        return "Done."

    agent = Agent(reply)

    _run(
        _loop(
            agent,
            Mic(Idle(lambda: bool(agent.calls))),
            Speaker(),
            pc=PcAudio(*REQUEST),
            pc_mute=mute,
        )
    )

    assert seen == [True]


def test_a_request_the_microphone_was_muted_during_is_dropped() -> None:
    muted = [False]
    agent = Agent()
    mic = Mic(WAKE, SPEECH, SPEECH, lambda: muted.__setitem__(0, True), *[SILENCE] * 5)

    _run(_loop(agent, mic, Speaker(), mic_muted=lambda: muted[0]))

    assert agent.calls == []


class ReadPcAudio(PcAudio):
    """PC audio that counts the frames the watcher read from it."""

    def __init__(self, *steps: Step) -> None:
        super().__init__(*steps)
        self.read = 0

    @override
    def sessions(self) -> Generator[Generator[NDArray[np.int16]]]:
        for session in super().sessions():
            yield self._counted(session)

    def _counted(self, frames: Generator[NDArray[np.int16]]) -> Generator[NDArray[np.int16]]:
        for frame in frames:
            self.read += 1
            yield frame


def test_muted_pc_audio_is_not_read_until_it_is_unmuted() -> None:
    agent = Agent()
    clock = Clock()
    mute = PcMute(on=True, clock=clock)
    pc = ReadPcAudio(*REQUEST)
    read_while_muted: list[int] = []

    def unmute() -> None:
        threading.Event().wait(0.2)  # time the watcher would take to read the whole script
        read_while_muted.append(pc.read)
        mute.set(on=False)

    mic = Mic(SILENCE, unmute, Idle(lambda: bool(agent.calls)))

    _run(_loop(agent, mic, Speaker(), pc=pc, pc_mute=mute, clock=clock))

    assert read_while_muted == [0]
    assert agent.calls == [("pause the music", Origin.PC_AUDIO)]


def _serious_press(pressed: list[str]) -> Operation:
    def run(_args: dict[str, Any]) -> Result:
        pressed.append("pressed")
        return Result("pressed")

    return Operation(
        "press",
        "press",
        {"type": "object", "properties": {}},
        run,
        serious=lambda _args: "it presses",
        spoken_summary=lambda _args: "press it",
    )


@pytest.mark.parametrize("muted", [False, True], ids=["not listened to", "muted"])
@pytest.mark.parametrize("media", [True, None, False])
def test_a_serious_call_runs_whatever_plays_while_no_pc_audio_is_heard(
    media: bool | None, muted: bool
) -> None:
    # ADR 0056: with no echo check to run, a microphone request is the owner's. The real agent.
    audit = AuditLog(None)
    pressed: list[str] = []
    model = ScriptedModel([call("press"), say("Done.")])
    agent = RealAgent(
        model, Registry([_serious_press(pressed), no_action_operation()]), "system", audit, {}
    )

    _run(
        _loop(
            agent,
            Mic(*REQUEST),
            Speaker(),
            pc=PcAudio() if muted else None,
            pc_mute=PcMute(on=muted),
            audit=audit,
            media=lambda: media,
        )
    )

    assert pressed == ["pressed"]
    assert not [e for e in audit.events if e["event"] == "tool_rejected"]


def test_speech_over_jarvis_does_nothing_in_wake_mode() -> None:
    speaker = Playing(play_s=0.3)
    mic = Mic(*REQUEST, until(lambda: speaker.busy), *SPOKEN_OVER, *[SILENCE] * 6)

    _run(_loop(Agent(lambda _t, _h, _o: "Here is the answer."), mic, speaker))

    assert (speaker.held, speaker.hushed) == (0, 0)


def test_speech_over_jarvis_with_no_request_after_it_resumes_the_reply_in_speech_mode() -> None:
    went_on: list[bool] = []
    speaker = Playing()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Here is a long answer.")
        until(lambda: speaker.held == 1)()
        went_on.append(not hooks.cancelled())
        return ""

    cfg = CFG.model_copy(update={"barge_in_mode": "speech", "no_speech_timeout_s": 4.0})
    quiet = [SILENCE] * (round(RESUME_AFTER_S / FRAME_S) + 1)
    just_over = [SPEECH] * round(voice.BARGE_SPEECH_S / FRAME_S)
    mic = Mic(
        *REQUEST,
        until(lambda: speaker.busy),
        *just_over,
        *quiet,
        until(lambda: speaker.resumed == 1),
        speaker.release.set,
        SILENCE,
    )

    _run(_loop(Agent(reply), mic, speaker, cfg=cfg))

    assert (speaker.held, speaker.resumed, speaker.hushed) == (1, 1, 0)
    assert went_on == [True]


def _shared_turns(path: Path) -> list[Turn]:
    """Return the turns of the one conversation as the chat window would read them."""
    conversation = Conversation(100_000)
    conversation.load(path)
    return conversation.turns


def _play_on_pc(loop: VoiceLoop) -> None:
    """Have PC audio play a sound now, as its watcher would hear it."""
    assert loop.pc_echo is not None
    loop.pc_echo.feed(np.full(FRAME, 5000, dtype=np.int16))


def test_a_reply_ended_by_a_request_of_its_own_only_shares_what_started_playing(
    tmp_path: Path,
) -> None:
    # Words said over the reply once PC audio played (`pc_overlap`, #86) are a
    # request of their own, so they keep that mark; the reply they ended is cut to what was heard.
    whole = "First point. Second point. Third point."
    path = tmp_path / "conversation.json"
    audit = AuditLog(None)
    model = ScriptedModel([say(whole), say("Okay.")])
    agent = RealAgent(
        model,
        Registry([no_action_operation()]),
        "system",
        audit,
        {},
        shared=Session(path, "voice"),
    )
    speaker = Playing()
    while_playing: list[str] = []

    def interrupt() -> None:
        while_playing.extend(turn.reply for turn in _shared_turns(path))
        speaker.heard.append("First point.")
        _play_on_pc(loop)

    mic = Mic(
        *REQUEST,
        until(lambda: speaker.busy),
        interrupt,
        WAKE,
        *REQUEST[1:],
    )
    requests = iter(("tell me three points", "that's enough"))
    loop = _loop(agent, mic, speaker, transcribe=lambda _samples: next(requests), pc=PcAudio())
    _run(loop)

    cut = f"First point. {STOPPED}"
    assert while_playing == []
    assert [turn.reply for turn in _shared_turns(path)] == [cut, "Okay."]
    assert [e["text"] for e in audit.events if e["event"] == "reply"] == [whole, "Okay."]
    assert [e["heard"] for e in audit.events if e["event"] == "reply_cut"] == ["First point."]
    assert any(cut in str(message.get("content")) for message in model.seen[1])
    assert not any("Second point." in str(message) for message in model.seen[1])


def test_how_long_hearing_over_held_speech_took_is_logged_for_debugging_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvis_host.voice")
    requests = iter(("tell me a story", "never mind"))
    speaker = Playing()
    speaker.on_hush = speaker.release.set

    def reply(text: str, hooks: Hooks, _origin: Origin) -> str:
        if text == "never mind":
            return "Okay."
        assert hooks.speak is not None
        hooks.speak("Once upon a time.")
        until(lambda: speaker.held == 1)()
        return ""

    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:])

    _run(_loop(Agent(reply), mic, speaker, transcribe=lambda _samples: next(requests)))

    held = [r for r in caplog.records if r.getMessage().startswith("heard over the held speech")]
    assert len(held) == 1
    assert held[0].levelno == logging.DEBUG


def test_a_request_too_short_to_keep_over_held_speech_resumes_the_reply() -> None:
    speaker = Playing()
    agent = Agent(lambda _t, _h, _o: "Here is a long answer.")
    mic = Mic(
        *REQUEST,
        until(lambda: speaker.busy),
        WAKE,
        SPEECH,  # one frame: a click or a cough, not a request
        *[SILENCE] * 5,
        until(lambda: speaker.resumed == 1),
        speaker.release.set,
        SILENCE,
    )

    _run(_loop(agent, mic, speaker))

    assert (speaker.held, speaker.resumed, speaker.hushed) == (1, 1, 0)
    assert len(agent.calls) == 1


def test_dictation_started_over_held_speech_ends_the_reply_without_a_request() -> None:
    speaker = Playing()
    agent = Agent(lambda _t, _h, _o: "Here is a long answer.")
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:])

    _run(_loop(agent, mic, speaker, dictating=lambda: speaker.held > 0))

    assert (speaker.held, speaker.resumed, speaker.hushed) == (1, 0, 1)
    assert len(agent.calls) == 1  # what was said went into the dictation


def test_streamed_parts_of_a_reply_are_queued_sentence_by_sentence() -> None:
    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("**First** part. Second part!")
        return ""

    speaker = Speaker()
    _run(_loop(Agent(reply), Mic(*REQUEST), speaker))

    assert speaker.said == ["First part.", "Second part!"]


@dataclass
class NotingWake(Wake):
    fired: threading.Event = field(default_factory=threading.Event)

    @override
    def heard(self, frame: NDArray[np.int16]) -> bool:
        found = super().heard(frame)
        if found:
            self.fired.set()
        return found


def test_a_pc_wake_echo_over_an_announcement_keeps_its_pc_audio_origin() -> None:
    reply, _ = _replies("Here is a long answer.", "Skipped.")
    agent = Agent(reply)
    speaker = Playing()
    pc_wake = NotingWake()
    pc = PcAudio(Idle(lambda: speaker.busy), WAKE)
    mic = Mic(SILENCE, until(pc_wake.fired.is_set), WAKE, *REQUEST[1:])
    cfg = CFG.model_copy(update={"listen_to_pc": True, "pc_audio_apps": []})
    jobs = DueJobs([Due(_job(3, "do", "say the forecast"), 0.0)])

    _run(_loop(agent, mic, speaker, pc=pc, cfg=cfg, pc_wake=pc_wake, due=jobs))

    assert agent.scheduled == [True, False]
    assert [origin for _text, origin in agent.calls] == [Origin.OWNER_SPEECH, Origin.PC_AUDIO]


def test_jarvis_own_voice_is_drained_after_speech_but_not_after_a_barge_in() -> None:
    plain = Mic(*REQUEST)
    _run(_loop(Agent(lambda _t, _h, _o: "Paused."), plain, Speaker()))
    reply, _ = _replies("Here is a long answer.", "Skipped.")
    speaker = Playing()
    barged = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:])
    _run(_loop(Agent(reply), barged, speaker))

    # Once after the speech and once as the loop goes back to waiting. With a barge-in there are
    # two speeches but the first is not drained, so the owner's words after the wake are kept.
    assert plain.drained == 2
    assert barged.drained == 2


@pytest.mark.parametrize("muted", [False, True], ids=["not listened to", "muted"])
def test_words_over_a_reply_steer_it_whatever_plays_while_no_pc_audio_is_heard(
    muted: bool,
) -> None:
    # ADR 0056: other audio that began after the request makes its words no request of their own.
    playing = [False]
    steers: list[object] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        playing[0] = True
        hooks.speak("Here is a long answer.")
        until(hooks.steering)()
        steers.extend(hooks.steer())
        return ""

    speaker = Playing()
    agent = Agent(reply)
    _run(
        _loop(
            agent,
            Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:]),
            speaker,
            pc=PcAudio() if muted else None,
            pc_mute=PcMute(on=muted),
            media=lambda: playing[0],
        )
    )

    assert len(agent.calls) == 1
    assert len(steers) == 1


def test_a_request_pc_audio_was_muted_for_a_moment_during_is_the_owners_unmarked() -> None:
    # The echo check's PC audio misses the muted part, so none runs (ADR 0056).
    clock = Clock()
    mute = PcMute(clock=clock)

    def blink() -> None:
        _play_on_pc(loop)
        mute.set(on=True)
        mute.set(on=False)

    agent = Agent()
    mic = Mic(WAKE, SPEECH, blink, SPEECH, SPEECH, *[SILENCE] * 5)
    loop = _loop(agent, mic, Speaker(), pc=PcAudio(), clock=clock, pc_mute=mute)
    _run(loop)

    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert agent.pc_overlap == [None]


@pytest.mark.parametrize("steers", [True, False])
def test_nothing_more_of_the_answer_is_said_once_the_owner_spoke_over_jarvis(
    *, steers: bool
) -> None:
    # The words steer the request, or, said once PC audio played (which the request was not made
    # over), they end it and are answered on their own (`pc_overlap` stays theirs, #86).
    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        if hooks.speak is None:
            return ""
        if not steers:
            _play_on_pc(loop)
        hooks.speak("Here is a long answer.")
        until(hooks.steering if steers else hooks.cancelled)()
        hooks.waking()  # a line that comes after the words over it must not be spoken
        hooks.speak("And more.")
        hooks.steer()  # taken once the old answer is over
        return ""

    calls: list[int] = []

    def counted(text: str, hooks: Hooks, origin: Origin) -> str:
        calls.append(1)
        return reply(text, hooks, origin) if len(calls) == 1 else ""

    speaker = Playing()
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:])
    loop = _loop(Agent(counted), mic, speaker, pc=PcAudio())
    _run(loop)

    assert speaker.said == ["Here is a long answer."]
    assert len(calls) == (1 if steers else 2)


def test_dropping_unheard_words_puts_the_loop_back_to_thinking() -> None:
    states: list[State] = []
    loops: list[VoiceLoop] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Let me look.")
        hooks.hush()
        states.append(loops[0].state)
        return ""

    loop = _loop(Agent(reply), Mic(*REQUEST), Speaker())
    loops.append(loop)
    _run(loop)

    assert states == [State.THINK]


# Follow-up requests (#11): after a spoken reply, `follow_up_s` of speech needs no wake word.
# No barge-in watcher: its thread reads the same microphone while the agent works, and on a busy
# machine it can take a script's frames before the window opens.
FOLLOW_UP = CFG.model_copy(update={"follow_up_s": 1.0, "barge_in": False})
FOLLOW_UP_REQUEST = [SPEECH, SPEECH, SPEECH, SPEECH, *[SILENCE] * 5]  # 0.32 s of speech
WINDOW_FRAMES = 13  # 1.0 s of 80 ms frames: the window ends after the 13th silent frame
# A request whose capture uses up every frame (0.3 s of trailing silence is 4 frames), so the
# window starts at the next frame.
EXACT_REQUEST = [WAKE, SPEECH, SPEECH, SPEECH, *[SILENCE] * 4]


def _texts(*texts: str) -> Callable[[NDArray[np.int16]], str]:
    """A transcriber that hears `texts` in turn, then the last one again."""
    heard = list(texts) or ["pause the music"]

    def transcribe(_samples: NDArray[np.int16]) -> str:
        return heard.pop(0) if len(heard) > 1 else heard[0]

    return transcribe


def _follow_loop(
    agent: Agent,
    mic: Mic,
    speaker: Speaker,
    *texts: str,
    cfg: AudioConfig = FOLLOW_UP,
    dictating: Callable[[], bool | None] = lambda: False,
    meeting: Callable[[], bool] = lambda: False,
    paused: Callable[[], bool] = lambda: False,
    media: Callable[[], bool | None] = lambda: False,
    mic_muted: Callable[[], bool] = lambda: False,
) -> VoiceLoop:
    return _loop(
        agent,
        mic,
        speaker,
        cfg=cfg,
        dictating=dictating,
        meeting=meeting,
        media=media,
        paused=paused,
        transcribe=_texts(*texts),
        mic_muted=mic_muted,
    )


def test_follow_up_listening_is_on_by_default_for_six_seconds() -> None:
    """The owner wants it on (#11, 2026-11-21); 0 turns it off."""
    assert AudioConfig().follow_up_s == pytest.approx(6.0)
    agent = Agent()
    cfg = FOLLOW_UP.model_copy(update={"follow_up_s": AudioConfig().follow_up_s})

    _run(_follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), Speaker(), "a", "b", cfg=cfg))

    assert [text for text, _ in agent.calls] == ["a", "b"]


def test_a_window_of_0_turns_follow_up_listening_off() -> None:
    agent = Agent()

    _run(_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), Speaker()))

    assert len(agent.calls) == 1


def _counting(text: str, transcribed: list[int]) -> Callable[[NDArray[np.int16]], str]:
    def transcribe(samples: NDArray[np.int16]) -> str:
        transcribed.append(len(samples))
        return text

    return transcribe


@pytest.mark.parametrize("frames", [1, 2, 3])
def test_too_little_speech_in_the_window_is_dropped_untranscribed(frames: int) -> None:
    """A cough, a click or one word from the room is not a request."""
    agent = Agent()
    speaker = Speaker()
    transcribed: list[int] = []
    states: list[State] = []
    mic = Mic(
        *EXACT_REQUEST,
        *[SPEECH] * frames,
        *[SILENCE] * WINDOW_FRAMES,
        lambda: states.append(loop.state),
        *FOLLOW_UP_REQUEST,
    )
    loop = _loop(agent, mic, speaker, cfg=FOLLOW_UP, transcribe=_counting("okay", transcribed))

    _run(loop)

    assert len(agent.calls) == 1
    assert len(transcribed) == 1
    assert speaker.said == ["Done."]
    assert states == [State.IDLE]


def test_the_window_listens_on_after_too_little_speech() -> None:
    agent = Agent()
    transcribed: list[int] = []
    mic = Mic(*EXACT_REQUEST, SPEECH, *[SILENCE] * 5, *FOLLOW_UP_REQUEST)

    _run(_loop(agent, mic, Speaker(), cfg=FOLLOW_UP, transcribe=_counting("a", transcribed)))

    assert len(agent.calls) == 2
    assert len(transcribed) == 2


def test_the_window_keeps_its_length_across_too_little_speech() -> None:
    """Speech dropped as too short does not restart the window's time."""
    agent = Agent()
    mic = Mic(*EXACT_REQUEST, SPEECH, *[SILENCE] * (WINDOW_FRAMES - 1), *FOLLOW_UP_REQUEST)

    _run(_follow_loop(agent, mic, Speaker()))

    assert len(agent.calls) == 1


def test_speech_right_after_a_reply_is_the_next_request_without_the_wake_word() -> None:
    agent = Agent()
    speaker = Speaker()
    mic = Mic(*REQUEST, *FOLLOW_UP_REQUEST)

    _run(_follow_loop(agent, mic, speaker, "pause the music", "and turn it down"))

    assert agent.calls == [
        ("pause the music", Origin.OWNER_SPEECH),
        ("and turn it down", Origin.OWNER_SPEECH),
    ]
    assert speaker.said == ["Done.", "Done."]
    assert speaker.chimes == 1  # only the wake word is greeted


def test_only_a_request_after_the_wake_word_takes_any_plain_command() -> None:
    """A word to the room or over Jarvis's own speech must not pause the music (GP-5)."""
    agent = Agent()

    _run(_follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), Speaker(), "pause", "stop"))

    assert agent.commands == [Reach.ANY, Reach.MULTI_WORD]


def test_a_request_that_began_over_jarvis_s_speech_takes_no_plain_command() -> None:
    reply, _ = _replies("Here is a long answer.", "Skipped.")
    agent = Agent(reply)
    speaker = Playing()
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:])

    _run(_loop(agent, mic, speaker))

    assert agent.commands == [Reach.ANY, Reach.NONE]


def test_a_follow_up_opens_another_window() -> None:
    agent = Agent()

    _run(
        _follow_loop(
            agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST, *FOLLOW_UP_REQUEST), Speaker(), "a", "b", "c"
        )
    )

    assert [text for text, _ in agent.calls] == ["a", "b", "c"]


def test_a_request_answered_with_silence_opens_no_follow_up_window() -> None:
    """Told to be quiet, Jarvis says nothing and stops listening without the wake word."""
    agent = Agent(lambda _t, _h, _o: "")

    _run(_follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), Speaker(), "be quiet", "b"))

    assert [text for text, _ in agent.calls] == ["be quiet"]


def test_quiet_asked_for_after_words_were_spoken_still_opens_no_follow_up_window() -> None:
    """Regression: words spoken before the quiet call made the silent reply look answered."""

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Understood.")
        hooks.hush()
        hooks.quiet()
        return ""

    agent = Agent(reply)
    speaker = Speaker()

    _run(_follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), speaker, "be quiet", "b"))

    assert [text for text, _ in agent.calls] == ["be quiet"]
    assert speaker.said == ["Understood."]


def test_a_hushed_reply_opens_no_follow_up_window() -> None:
    """`jarvisctl hush` ends the exchange: speech right after it needs the wake word again."""
    agent = Agent()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        loop.hush()  # `jarvisctl hush` from the control thread
        return "Done."

    agent.reply = reply
    loop = _follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), Speaker(), "a", "b")

    _run(loop)

    assert [text for text, _ in agent.calls] == ["a"]


def test_a_reply_ended_by_a_pause_opens_no_follow_up_window_even_if_it_is_lifted_at_once() -> None:
    """The pause is lifted by the time the loop looks for the next request; the reply stays over."""
    agent = Agent()
    loop = _loop(
        agent,
        Mic(*REQUEST, *FOLLOW_UP_REQUEST),
        Speaker(),
        cfg=FOLLOW_UP,
        paused=lambda: loop.state is State.THINK,  # paused while the agent works, not after
        transcribe=_texts("a", "b"),
    )

    _run(loop)

    assert [text for text, _ in agent.calls] == ["a"]


def test_silence_through_the_window_goes_back_to_waiting_for_the_wake_word() -> None:
    agent = Agent()
    states: list[State] = []
    mic = Mic(
        *EXACT_REQUEST,
        *[SILENCE] * WINDOW_FRAMES,
        lambda: states.append(loop.state),
        *FOLLOW_UP_REQUEST,
    )
    loop = _follow_loop(agent, mic, Speaker())

    _run(loop)

    assert len(agent.calls) == 1
    assert states == [State.IDLE]


def test_speech_just_inside_the_window_is_taken() -> None:
    agent = Agent()
    mic = Mic(*EXACT_REQUEST, *[SILENCE] * (WINDOW_FRAMES - 1), *FOLLOW_UP_REQUEST)

    _run(_follow_loop(agent, mic, Speaker()))

    assert len(agent.calls) == 2


def test_the_loop_is_in_its_follow_up_state_while_the_window_is_open() -> None:
    states: list[State] = []
    mic = Mic(*REQUEST, SILENCE, lambda: states.append(loop.state), *[SILENCE] * WINDOW_FRAMES)
    loop = _follow_loop(Agent(), mic, Speaker())

    _run(loop)

    assert states == [State.FOLLOW_UP]


def test_the_wake_word_inside_the_window_starts_one_request() -> None:
    agent = Agent()
    speaker = Speaker()

    _run(_follow_loop(agent, Mic(*REQUEST, SILENCE, *REQUEST), speaker, "a", "b"))

    assert [text for text, _ in agent.calls] == ["a", "b"]
    assert speaker.chimes == 2  # greeted like any wake


def test_no_window_opens_while_the_owner_is_dictating() -> None:
    agent = Agent()
    # The owner starts dictating once the request is taken: a wake word said into dictation is
    # ignored, so it cannot be dictating from the start.

    _run(
        _follow_loop(
            agent,
            Mic(*REQUEST, *FOLLOW_UP_REQUEST),
            Speaker(),
            dictating=lambda: bool(agent.calls),
        )
    )

    assert len(agent.calls) == 1


def test_speech_in_the_window_is_dropped_when_dictation_started_meanwhile() -> None:
    agent = Agent()
    dictating = [False]
    mic = Mic(*REQUEST, SPEECH, lambda: dictating.__setitem__(0, True), *FOLLOW_UP_REQUEST[1:])

    _run(_follow_loop(agent, mic, Speaker(), dictating=lambda: dictating[0]))

    assert len(agent.calls) == 1


def test_no_window_opens_after_a_reply_that_ends_in_a_pause() -> None:
    # A regression guard for the whole loop: `_next_request` already ends on a pause, so this
    # does not isolate the guard inside `_follow_up`.
    paused = [False]
    states: list[State] = []

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        paused[0] = True  # `jarvisctl pause` while the reply streams
        return "Done."

    agent = Agent(reply)
    mic = Mic(*REQUEST, SILENCE, lambda: states.append(loop.state), *FOLLOW_UP_REQUEST)
    loop = _follow_loop(agent, mic, Speaker(), paused=lambda: paused[0])

    _run(loop)

    assert len(agent.calls) == 1
    assert State.FOLLOW_UP not in states


def test_speech_in_the_window_is_dropped_when_jarvis_was_paused_meanwhile() -> None:
    agent = Agent()
    paused = [False]
    mic = Mic(*REQUEST, SPEECH, lambda: paused.__setitem__(0, True), *FOLLOW_UP_REQUEST[1:])

    _run(_follow_loop(agent, mic, Speaker(), paused=lambda: paused[0]))

    assert len(agent.calls) == 1


def test_a_pause_in_the_open_window_takes_no_request_and_listening_resumes() -> None:
    # The real microphone ends the window at the pause (a `MicPausedError` at its next frame);
    # what was said before the resume is not heard, and a wake word after it is.
    agent = Agent()

    def resume_soon() -> None:
        def later() -> None:
            until(lambda: loop.state is State.IDLE)()
            assert mic.resume()

        threading.Thread(target=later, daemon=True).start()

    def pause() -> None:
        mic.pause()

    script = Capture(*REQUEST, SILENCE, pause, resume_soon, *FOLLOW_UP_REQUEST, *REQUEST)
    mic = PausableMic(script)
    loop = VoiceLoop(
        agent,
        mic,
        Wake(),
        Vad(),
        Speaker(),
        FOLLOW_UP,
        _texts("a", "b", "c"),
        paused=lambda: mic.paused,
    )
    stop = threading.Event()

    def stop_after_answers() -> None:
        until(lambda: len(agent.calls) == 2 and loop.state is State.IDLE)()
        stop.set()

    threading.Thread(target=stop_after_answers, daemon=True).start()
    try:
        loop.run(stop.is_set)
    except AudioError:
        pass  # the script ended
    finally:
        stop.set()

    assert [text for text, _ in agent.calls] == ["a", "b"]  # the wake word's request, not "speech"


def test_an_unclear_follow_up_is_dropped_without_an_apology() -> None:
    agent = Agent()
    speaker = Speaker()

    _run(_follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), speaker, "pause the music", ""))

    assert len(agent.calls) == 1
    assert speaker.said == ["Done."]


def test_no_window_follows_a_request_heard_in_pc_audio() -> None:
    agent = Agent()
    pc = PcAudio(*REQUEST)
    mic = Mic(Idle(lambda: len(agent.calls) == 1), *FOLLOW_UP_REQUEST)

    _run(_loop(agent, mic, Speaker(), pc=pc, cfg=FOLLOW_UP, clock=Clock()))

    assert [origin for _, origin in agent.calls] == [Origin.PC_AUDIO]


def test_no_window_opens_once_jarvis_is_stopping() -> None:
    agent = Agent()
    stop = threading.Event()
    loop = _follow_loop(agent, Mic(*REQUEST, stop.set, *FOLLOW_UP_REQUEST), Speaker())

    loop.run(stop.is_set)

    assert len(agent.calls) == 1


def test_a_wake_without_a_request_opens_no_window() -> None:
    agent = Agent()

    _run(_follow_loop(agent, Mic(WAKE, *[SILENCE] * 14, *FOLLOW_UP_REQUEST), Speaker()))

    assert agent.calls == []


def test_the_window_does_not_even_open_while_the_owner_is_dictating() -> None:
    states: list[State] = []
    agent = Agent()
    mic = Mic(*EXACT_REQUEST, SILENCE, lambda: states.append(loop.state), SILENCE)
    loop = _follow_loop(agent, mic, Speaker(), dictating=lambda: bool(agent.calls))

    _run(loop)

    assert agent.calls  # the request was taken, then dictation began
    assert states == [State.IDLE]


def test_speech_in_the_window_is_dropped_when_jarvis_starts_stopping() -> None:
    agent = Agent()
    stop = threading.Event()
    loop = _follow_loop(agent, Mic(*EXACT_REQUEST, SPEECH, SPEECH, stop.set, SPEECH), Speaker())

    loop.run(stop.is_set)

    assert len(agent.calls) == 1


def test_a_follow_up_is_dropped_when_pc_audio_held_speech_in_the_window() -> None:
    """A voice on a call reaching the mic must not become a request without the wake word."""
    holder: list[VoiceLoop] = []
    pc_spoke = threading.Event()
    agent = Agent()
    pc = PcAudio(
        until(lambda: bool(holder) and holder[0].state is State.FOLLOW_UP),
        SPEECH,
        SPEECH,
        pc_spoke.set,
    )
    mic = Mic(*EXACT_REQUEST, until(pc_spoke.is_set), *FOLLOW_UP_REQUEST)
    loop = _loop(agent, mic, Speaker(), pc=pc, cfg=FOLLOW_UP, transcribe=_texts("a", "b"))
    holder.append(loop)

    _run(loop)

    assert [text for text, _ in agent.calls] == ["a"]


def test_a_follow_up_is_taken_when_pc_audio_was_quiet() -> None:
    agent = Agent()
    pc = PcAudio(SILENCE)
    mic = Mic(*EXACT_REQUEST, until(pc.ended.is_set), *FOLLOW_UP_REQUEST)

    _run(_loop(agent, mic, Speaker(), pc=pc, cfg=FOLLOW_UP, transcribe=_texts("a", "b")))

    assert [text for text, _ in agent.calls] == ["a", "b"]


class Capture:
    """A capture process stand-in that plays one shared script and ends when stopped."""

    def __init__(self, *steps: Step) -> None:
        super().__init__()
        self._frames = _steps(steps)
        self._ended = threading.Event()
        self.starts = 0
        self.stops = 0

    @property
    def pid(self) -> int | None:
        return None

    def start(self) -> None:
        self.starts += 1
        self._ended = threading.Event()

    def stop(self) -> None:
        self.stops += 1
        self._ended.set()

    def end(self) -> None:
        """End on its own, the way `pw-record` does when PipeWire restarts."""
        self._ended.set()

    def drain(self) -> None:
        pass

    def frames(self) -> Iterator[NDArray[np.int16]]:
        ended = self._ended
        while not ended.is_set():  # a stopped capture reads nothing more from the script
            frame = next(self._frames, None)
            if frame is None:
                return
            yield frame
        msg = "the microphone stream ended"
        raise AudioError(msg)


def test_a_pause_ends_the_request_in_flight_silently_and_listening_resumes() -> None:
    agent = Agent()
    speaker = Speaker()
    resumed = threading.Event()

    def resume_soon() -> None:
        def later() -> None:
            until(lambda: loop.state is State.IDLE)()
            assert mic.resume()
            resumed.set()

        threading.Thread(target=later, daemon=True).start()

    def pause() -> None:
        mic.pause()  # the mic made below; a bound method taken now would be unset

    script = Capture(WAKE, SPEECH, pause, resume_soon, SPEECH, *REQUEST)
    mic = PausableMic(script)
    loop = VoiceLoop(
        agent,
        mic,
        Wake(),
        Vad(),
        speaker,
        CFG,
        lambda _samples: "pause the music",
        paused=lambda: mic.paused,
    )
    stop = threading.Event()

    def stop_after_answer() -> None:
        until(lambda: bool(agent.calls) and loop.state is State.IDLE)()
        stop.set()

    threading.Thread(target=stop_after_answer, daemon=True).start()
    try:
        loop.run(stop.is_set)
    except AudioError:
        pass  # the script ended
    finally:
        stop.set()

    assert resumed.is_set()
    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert speaker.said == ["Done."]  # no apology for the request the pause ended
    assert script.stops == 1
    assert script.starts == 1


def test_hush_silences_the_rest_of_a_streamed_reply_but_the_request_carries_on() -> None:
    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("One.")
        loop.hush()  # `jarvisctl hush` from the control thread
        hooks.speak("Two.")
        return "Three."

    agent = Agent(reply)
    speaker = Speaker()
    loop = _loop(agent, Mic(*REQUEST, *REQUEST), speaker)

    _run(loop)

    assert len(agent.calls) == 2  # the hushed request ran to its end
    assert speaker.said == ["One.", "One."]  # each request is hushed after its first sentence
    assert speaker.hushed >= 2


def test_a_hush_lasts_only_for_the_request_it_came_in() -> None:
    hushed = [False]

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        if not hushed[0]:
            hushed[0] = True
            loop.hush()
            return "Hushed."
        return "Heard."

    agent = Agent(reply)
    speaker = Speaker()
    loop = _loop(agent, Mic(*REQUEST, *REQUEST), speaker)

    _run(loop)

    assert speaker.said == ["Heard."]


def test_a_paused_loop_says_nothing_more() -> None:
    paused = [False]

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("One.")
        paused[0] = True  # `jarvisctl pause` while the reply streams
        hooks.speak("Two.")
        return "Three."

    agent = Agent(reply)
    speaker = Speaker()
    loop = VoiceLoop(
        agent,
        Mic(*REQUEST),
        Wake(),
        Vad(),
        speaker,
        CFG,
        lambda _samples: "pause the music",
        paused=lambda: paused[0],
    )

    _run(loop)

    assert speaker.said == ["One."]


SONG = Sound(b"\x01\x00" * 2400, 24000, (Lyric(0.0, 0.05, "la"), Lyric(0.05, 0.1, "la")))


def test_a_song_plays_through_the_speaker_after_the_words_before_it() -> None:
    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        assert hooks.play is not None
        hooks.speak("Here goes.")
        hooks.play(SONG)
        return ""

    speaker = Speaker()
    loop = _loop(Agent(reply), Mic(*REQUEST), speaker)

    _run(loop)

    assert speaker.queued_in_order == ["Here goes.", "sound: la la"]
    assert speaker.sounds == [(len(SONG.pcm), SONG.rate, "la la")]


def test_a_song_asked_for_several_times_is_queued_with_its_count() -> None:
    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.play is not None
        hooks.play(replace(SONG, times=4))
        return ""

    speaker = Speaker()
    loop = _loop(Agent(reply), Mic(*REQUEST), speaker)

    _run(loop)

    assert speaker.sounds == [(len(SONG.pcm), SONG.rate, "la la")]
    assert speaker.sound_times == [4]


def test_a_song_is_not_played_after_a_hush_or_while_paused() -> None:
    paused = [False]

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.play is not None
        if len(agent.calls) == 1:
            loop.hush()  # `jarvisctl hush` while the song is being made
        else:
            paused[0] = True  # `jarvisctl pause`
        hooks.play(SONG)
        return ""

    agent = Agent(reply)
    speaker = Speaker()
    loop = _loop(agent, Mic(*REQUEST, *REQUEST), speaker, paused=lambda: paused[0])

    _run(loop)

    assert len(agent.calls) == 2
    assert not speaker.sounds


def test_a_song_the_chat_handed_over_is_played_between_requests_without_a_chime() -> None:
    songs = SongQueue()
    songs.put(SONG)
    speaker = Speaker()
    audit = AuditLog(None)

    _run(_loop(Agent(), Mic(*[SILENCE] * 4), speaker, songs=songs, audit=audit))

    assert speaker.sounds == [(len(SONG.pcm), SONG.rate, "la la")]
    assert speaker.chimes == 0
    assert not speaker.said
    states = [e["state"] for e in audit.events if e["event"] == "voice_state"]
    assert "speak" in states
    assert "follow-up" not in states  # no window opens after a song: it was no request's reply
    assert not songs.waiting


def test_songs_the_chat_handed_over_play_one_after_the_other() -> None:
    songs = SongQueue()
    songs.put(SONG)
    songs.put(replace(SONG, times=3))
    speaker = Speaker()

    _run(_loop(Agent(), Mic(*[SILENCE] * 4), speaker, songs=songs))

    assert speaker.sound_times == [1, 3]


def test_a_song_the_chat_handed_over_waits_while_the_owner_dictates() -> None:
    songs = SongQueue()
    songs.put(SONG)
    speaker = Speaker()
    busy = {"dictating": True}
    mic = Mic(
        *[SILENCE] * 5,
        lambda: _nothing_played(speaker),
        lambda: busy.update({"dictating": False}),
        *[SILENCE] * 3,
    )

    _run(_loop(Agent(), mic, speaker, songs=songs, dictating=lambda: busy["dictating"]))

    assert len(speaker.sounds) == 1


def test_a_song_the_chat_handed_over_waits_while_a_meeting_runs() -> None:
    songs = SongQueue()
    songs.put(SONG)
    speaker = Speaker()

    _run(_loop(Agent(), Mic(*[SILENCE] * 3), speaker, songs=songs, meeting=lambda: True))

    assert not speaker.sounds
    assert songs.waiting


def test_a_song_the_chat_handed_over_is_not_played_while_paused() -> None:
    songs = SongQueue()
    songs.put(SONG)
    speaker = Speaker()

    _run(_loop(Agent(), Mic(*[SILENCE] * 3), speaker, songs=songs, paused=lambda: True))

    assert not speaker.sounds


def test_a_request_is_served_before_the_song_that_waited_behind_it() -> None:
    songs = SongQueue()
    speaker = Speaker()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        songs.put(SONG)  # the chat hands one over while the request is being served
        return "Paused."

    mic = Mic(*REQUEST, until(lambda: "Paused." in speaker.queued_in_order), *[SILENCE] * 3)
    _run(_loop(Agent(reply), mic, speaker, songs=songs))

    assert speaker.queued_in_order == ["Paused.", "sound: la la"]


def test_a_hush_drops_the_songs_waiting_and_is_counted() -> None:
    songs = SongQueue()
    speaker = Speaker()
    loop = _loop(Agent(), Mic(*[SILENCE] * 3), speaker, songs=songs)
    songs.put(SONG)

    loop.hush()  # `jarvisctl hush`, and a pause (which hushes first)
    _run(loop)

    assert not speaker.sounds
    assert songs.stops == 1


def test_speaking_over_jarvis_drops_the_songs_waiting() -> None:
    songs = SongQueue()
    reply, _ = _replies("Here is a long answer.", "Skipped.")
    speaker = Playing()
    mic = Mic(
        *REQUEST,
        until(lambda: speaker.busy),
        lambda: songs.put(SONG),  # the chat hands one over while Jarvis speaks
        WAKE,
        *REQUEST[1:],
    )

    _run(_loop(Agent(reply), mic, speaker, songs=songs))

    assert not speaker.sounds
    assert songs.stops == 1  # the chat's next verse is refused: the owner took over


def _nothing_played(speaker: Speaker) -> None:
    assert speaker.sounds == []


class _SingsOnce:
    """A model that asks to sing once, then says "Okay." to everything."""

    def __init__(self) -> None:
        super().__init__()
        self._turn = 0

    def chat(
        self,
        _messages: list[dict[str, Any]],
        _tools: list[dict[str, Any]],
        *,
        on_delta: Callable[[Delta], None] | None = None,
        **_options: object,
    ) -> dict[str, Any]:
        self._turn += 1
        if self._turn == 1:
            arguments = json.dumps({"song": "", "notes": rows("la C4 1, la E4 1, _ 0.5, lo G4 2")})
            call = {
                "id": "c1",
                "type": "function",
                "function": {"name": "sing", "arguments": arguments},
            }
            return {"role": "assistant", "content": "", "tool_calls": [call]}
        if on_delta is not None:
            on_delta(Delta(text="Okay."))
        return {"role": "assistant", "content": "Okay."}

    @staticmethod
    def is_loaded() -> bool | None:
        return True


def _singing_agent(tmp_path: Path, audit: AuditLog) -> tuple[RealAgent, Path]:
    """The real agent and `sing`, with SoulX-Singer as a program that sleeps until it is killed.

    Returns the agent and the file the program writes its process id to once it runs.
    """
    found = soulx.files(tmp_path)
    found.model.parent.mkdir(parents=True)
    found.model.write_bytes(b"")
    found.binary.parent.mkdir()
    pid_file = tmp_path / "pid"
    found.binary.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 60\n", encoding="ascii")
    found.binary.chmod(0o755)
    singer = soulx.SoulxSinger(
        found, PsolaSinger(SpeechVoice()), timeout_s=10.0, check=lambda _found: None
    )
    (sing,) = SingOps(lambda: singer).operations()
    model = cast("ChatModel", _SingsOnce())
    return RealAgent(model, Registry([sing, no_action_operation()]), "system", audit, {}), pid_file


def _gone(pid_file: Path) -> bool:
    try:
        os.kill(int(pid_file.read_text(encoding="ascii")), 0)
    except ProcessLookupError:
        return True
    return False


def _kill(pid_file: Path) -> None:
    with contextlib.suppress(OSError, ValueError):
        os.kill(int(pid_file.read_text(encoding="ascii")), signal.SIGKILL)


def test_a_hush_while_a_song_is_made_stops_making_it_and_nothing_plays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    audit = AuditLog(None)
    agent, pid_file = _singing_agent(tmp_path, audit)
    speaker = Speaker()
    loop = _loop(agent, Mic(*REQUEST), speaker)
    hushed_at: list[float] = []

    def hush_once_it_runs() -> None:
        until(pid_file.exists)()
        hushed_at.append(time.monotonic())
        loop.hush()  # `jarvisctl hush` while SoulX-Singer runs

    threading.Thread(target=hush_once_it_runs, daemon=True).start()
    try:
        _run(loop)

        assert hushed_at
        assert time.monotonic() - hushed_at[0] < 3.0  # not left to run out its time
        assert _gone(pid_file)
        assert not list((tmp_path / "run" / "jarvis").iterdir())
        assert not speaker.sounds
        assert [e["op"] for e in audit.events if e["event"] == "tool_stopped"] == ["sing"]
    finally:
        _kill(pid_file)


def test_the_wake_word_while_a_song_is_made_stops_it_and_steers_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    audit = AuditLog(None)
    agent, pid_file = _singing_agent(tmp_path, audit)
    speaker = Speaker()  # nothing is playing while the song is made
    mic = Mic(*REQUEST, until(pid_file.exists), SILENCE, WAKE, *REQUEST[1:])
    heard = iter(["sing me something", "never mind"])
    loop = _loop(agent, mic, speaker, transcribe=lambda _samples: next(heard))
    try:
        _run(loop)

        assert _gone(pid_file)
        assert not speaker.sounds
        assert [e["op"] for e in audit.events if e["event"] == "tool_stopped"] == ["sing"]
        requests = [e["text"] for e in audit.events if e["event"] == "request"]
        assert requests == ["sing me something"]  # spoken over: the words steer it
        assert [e["text"] for e in audit.events if e["event"] == "steered"] == ["never mind"]
    finally:
        _kill(pid_file)


def _reopening_loop(
    agent: Agent, mic: PausableMic, reopened: list[State]
) -> tuple[VoiceLoop, Callable[[], bool]]:
    holder: list[VoiceLoop] = []

    def reopen() -> bool:
        reopened.append(holder[0].state)
        return mic.recover()

    loop = VoiceLoop(
        agent,
        mic,
        Wake(),
        Vad(),
        Speaker(),
        CFG,
        lambda _samples: "pause the music",
        paused=lambda: mic.paused,
        until_resumed=mic.wait_resumed,
        reopen=reopen,
    )
    holder.append(loop)
    return loop, reopen


def _no_waits(_event: threading.Event, _seconds: float) -> bool:
    return False


def test_a_microphone_that_ends_on_its_own_is_reopened_and_requests_are_heard_again() -> None:
    # PipeWire restarting ends `pw-record`; on 2026-11-21 that ended `jarvisctl run` with an error.
    agent = Agent()
    reopened: list[State] = []

    def end() -> None:
        script.end()

    script = Capture(SILENCE, end, SILENCE, *REQUEST)
    mic = PausableMic(script, wait=_no_waits)
    loop, _ = _reopening_loop(agent, mic, reopened)

    _run(loop)  # the script's end ends the loop

    assert reopened == [State.NO_MIC]  # the bar shows Jarvis unavailable meanwhile
    assert script.starts == 1  # the reopen started a new capture
    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert loop.state is State.IDLE


def test_a_reopen_refused_by_a_stopped_microphone_ends_the_loop() -> None:
    agent = Agent()

    def end() -> None:
        script.end()  # the capture made below; a bound method taken now would be unset

    script = Capture(SILENCE, end, SILENCE)
    mic = PausableMic(script, wait=_no_waits)
    reopened: list[State] = []
    loop, _ = _reopening_loop(agent, mic, reopened)
    mic.stop()  # `jarvisctl stop`: the reader ends and the reopen answers False

    loop.run(lambda: False)  # returns instead of reopening for ever

    assert reopened == [State.NO_MIC]
    assert script.starts == 0
    assert loop.state is State.IDLE


def test_a_microphone_ended_by_stopping_jarvis_is_not_reopened() -> None:
    reopened: list[State] = []
    stopping = [False]

    def stop() -> None:
        stopping[0] = True
        mic.stop()

    script = Capture(SILENCE, stop, SILENCE)
    mic = PausableMic(script, wait=_no_waits)
    loop, _ = _reopening_loop(Agent(), mic, reopened)

    loop.run(lambda: stopping[0])

    assert reopened == []


def test_without_a_reopen_an_ended_microphone_still_ends_the_loop() -> None:
    def end() -> None:
        script.end()  # the capture made below; a bound method taken now would be unset

    script = Capture(SILENCE, end, SILENCE)
    loop = VoiceLoop(Agent(), script, Wake(), Vad(), Speaker(), CFG, lambda _s: "")

    with pytest.raises(AudioError):
        loop.run(lambda: False)


def test_a_wake_word_is_ignored_while_the_screen_is_locked() -> None:
    agent = Agent()
    asked: list[bool] = []

    def locked() -> bool:
        asked.append(True)
        return True

    _run(_loop(agent, Mic(*REQUEST), Speaker(), locked=locked))

    assert asked == [True]  # asked once, when the wake word came, not per frame
    assert agent.calls == []


def test_a_wake_word_is_answered_while_unlocked() -> None:
    agent = Agent()

    _run(_loop(agent, Mic(*REQUEST), Speaker(), locked=lambda: False))

    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]


def test_a_pc_request_is_ignored_while_the_screen_is_locked() -> None:
    agent = Agent()
    asked: list[bool] = []

    def locked() -> bool:
        asked.append(True)
        return True

    pc = PcAudio(SILENCE, WAKE, SPEECH, SPEECH, *[SILENCE] * 5)
    mic = Mic(Idle(lambda: bool(asked)), *[SILENCE] * 3)

    _run(_loop(agent, mic, Speaker(), pc=pc, locked=locked))

    assert agent.calls == []


def test_after_a_suspend_the_loop_listens_afresh_and_says_so() -> None:
    agent = Agent()
    asleep = [0.0]
    woke: list[bool] = []

    def suspend() -> None:
        asleep[0] += 600.0  # ten minutes asleep: the boot clock ran on, the monotonic did not

    drained: list[int] = []
    mic = Mic(SILENCE, suspend, SILENCE, SILENCE, lambda: drained.append(mic.drained), *REQUEST)
    loop = _loop(
        agent, mic, Speaker(), asleep_s=lambda: asleep[0], after_sleep=lambda: woke.append(True)
    )

    _run(loop)

    assert woke == [True]
    assert drained == [1]  # frames from before the sleep were dropped
    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]


def test_no_suspend_is_seen_when_the_clocks_agree() -> None:
    woke: list[bool] = []
    asleep = [0.0]

    def drift() -> None:
        asleep[0] += 0.5  # clock noise, not a sleep

    _run(
        _loop(
            Agent(),
            Mic(SILENCE, drift, SILENCE, *REQUEST),
            Speaker(),
            asleep_s=lambda: asleep[0],
            after_sleep=lambda: woke.append(True),
        )
    )

    assert woke == []


def test_the_lock_screen_is_asked_about_only_once_a_follow_up_is_heard() -> None:
    asked: list[bool] = []

    def locked() -> bool:
        asked.append(True)
        return False

    _run(_loop(Agent(), Mic(*REQUEST), Speaker(), locked=locked))  # no follow-up window here

    assert asked == [True]  # the wake word's question only


def test_no_follow_up_is_taken_once_the_screen_locked() -> None:
    agent = Agent()

    def locked() -> bool:
        return bool(agent.calls)  # the screen locked while Jarvis answered

    mic = Mic(*REQUEST, *FOLLOW_UP_REQUEST)
    loop = _loop(agent, mic, Speaker(), cfg=FOLLOW_UP, transcribe=_texts("a", "b"), locked=locked)

    _run(loop)

    assert [text for text, _ in agent.calls] == ["a"]


def test_a_request_spoken_over_jarvis_at_the_lock_screen_is_ignored() -> None:
    reply, _ = _replies("Here is a long answer.", "Skipped.")
    agent = Agent(reply)
    speaker = Playing()
    mic = Mic(*REQUEST, until(lambda: speaker.busy), SILENCE, WAKE, *REQUEST[1:])

    _run(_loop(agent, mic, speaker, locked=lambda: bool(agent.calls)))

    assert speaker.hushed == 1  # the wake word still stops the speech
    assert len(agent.calls) == 1  # but starts no request


def test_a_microphone_lost_mid_request_ends_it_without_an_apology() -> None:
    # Saying sorry to a microphone that is gone helps nobody; the loop reopens it next.
    agent = Agent()
    speaker = Speaker()

    def end() -> None:
        script.end()

    script = Capture(WAKE, SPEECH, end, SILENCE, *REQUEST)
    mic = PausableMic(script, wait=_no_waits)
    loop = VoiceLoop(
        agent,
        mic,
        Wake(),
        Vad(),
        speaker,
        CFG,
        lambda _samples: "pause the music",
        reopen=mic.recover,
    )

    _run(loop)

    assert speaker.said == ["Done."]  # the second request's answer, and no apology
    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]


def test_a_wake_word_said_while_the_owner_dictates_starts_no_request() -> None:
    agent = Agent()
    speaker = Speaker()
    audit = AuditLog(None)

    def fail(_samples: NDArray[np.int16]) -> str:
        pytest.fail("dictation was sent to the transcriber")

    _run(_loop(agent, Mic(*REQUEST), speaker, dictating=lambda: True, audit=audit, transcribe=fail))

    assert agent.calls == []
    assert speaker.chimes == 0
    assert speaker.said == []
    assert [(e["event"], e["reason"]) for e in audit.events if e["event"] != "voice_state"] == [
        ("wake_ignored", "dictating")
    ]


def test_dictation_that_starts_mid_request_drops_it_without_a_word() -> None:
    # The owner starts their own dictation while Jarvis is capturing: what is said from here on
    # is going into it. Jarvis lets go of its capture; the conftest guard fails the test should
    # it run `voxtype` to stop or start anything, and the loop has no other way to reach it.
    agent = Agent()
    speaker = Speaker()
    audit = AuditLog(None)
    dictating = [False]

    def fail(_samples: NDArray[np.int16]) -> str:
        pytest.fail("dictation was sent to the transcriber")

    mic = Mic(WAKE, SPEECH, lambda: dictating.__setitem__(0, True), *REQUEST[2:])

    _run(
        _loop(
            agent,
            mic,
            speaker,
            dictating=lambda: dictating[0],
            audit=audit,
            transcribe=fail,
        )
    )

    assert agent.calls == []
    assert speaker.said == []
    assert [(e["event"], e["reason"]) for e in audit.events if e["event"] != "voice_state"] == [
        ("wake_ignored", "dictation started mid-request")
    ]


class CountingMic(Mic):
    """A `Mic` that counts the frames handed out."""

    def __init__(self, *steps: Step) -> None:
        super().__init__(*steps)
        self.read = 0

    @override
    def frames(self) -> Iterator[NDArray[np.int16]]:
        for frame in super().frames():
            self.read += 1
            yield frame


def test_the_capture_stops_at_the_frame_where_dictation_starts() -> None:
    # The capture would run on through the speech and the silence after it; it must stop at once.
    # The loop goes on listening afterwards, so the frame count is read when dictation is looked at.
    first_dictated_frame = 4
    mic = CountingMic(WAKE, *[SPEECH] * 20, *[SILENCE] * 5)
    looked_at: list[int] = []

    def dictating() -> bool:
        looked_at.append(mic.read)
        return mic.read >= first_dictated_frame

    _run(_loop(Agent(), mic, Speaker(), dictating=dictating, audit=AuditLog(None)))

    # The wake word, then one look per frame of the capture up to the one that showed it.
    assert looked_at == [1, 2, 3, 4]


def test_dictation_over_before_the_capture_ends_still_drops_the_request() -> None:
    # Dictation that is on only for the look after the last frame (never during the capture) is
    # still seen: the post-capture re-check cuts the request, as the speech may have gone into it.
    agent = Agent()
    mic = CountingMic(WAKE, SPEECH, SPEECH, SPEECH, *[SILENCE] * 5)
    looked_at: list[int] = []

    def dictating() -> bool:
        repeat = bool(looked_at) and looked_at[-1] == mic.read
        looked_at.append(mic.read)
        return repeat  # true only for a look that follows no new frame: the re-check

    _run(_loop(agent, mic, Speaker(), dictating=dictating, audit=AuditLog(None)))

    assert agent.calls == []


def test_a_request_is_taken_again_after_dictation_that_cut_one_short() -> None:
    agent = Agent()
    audit = AuditLog(None)
    dictating = [False]
    mic = Mic(
        WAKE,
        SPEECH,
        lambda: dictating.__setitem__(0, True),
        *REQUEST[2:],
        lambda: dictating.__setitem__(0, False),
        *REQUEST,
    )

    _run(_loop(agent, mic, Speaker(), dictating=lambda: dictating[0], audit=audit))

    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert _events_but_moves(audit) == ["wake_ignored", "voice_timing"]


def test_a_wake_word_is_taken_again_once_the_dictation_is_over() -> None:
    agent = Agent()
    audit = AuditLog(None)
    dictating = [True]
    mic = Mic(*REQUEST, lambda: dictating.__setitem__(0, False), *REQUEST)

    _run(_loop(agent, mic, Speaker(), dictating=lambda: dictating[0], audit=audit))

    assert len(agent.calls) == 1
    assert _events_but_moves(audit) == ["wake_ignored", "voice_timing"]


def test_a_wake_word_is_taken_while_the_status_is_unknown() -> None:
    # Voxtype's status cannot be read (an older Voxtype, no daemon to ask): Jarvis stays usable.
    agent = Agent()

    _run(_loop(agent, Mic(*REQUEST), Speaker(), dictating=lambda: None))

    assert len(agent.calls) == 1


def test_a_wake_word_is_taken_while_a_meeting_runs() -> None:
    agent = Agent()

    _run(_loop(agent, Mic(*REQUEST), Speaker(), meeting=lambda: True))

    assert len(agent.calls) == 1


def test_a_wake_word_said_over_jarvis_while_the_owner_dictates_starts_no_request() -> None:
    reply, _ = _replies("Here is a long answer.", "Skipped.")
    agent = Agent(reply)
    speaker = Playing()
    audit = AuditLog(None)
    mic = Mic(*REQUEST, until(lambda: speaker.busy), SILENCE, WAKE, *REQUEST[1:])

    _run(_loop(agent, mic, speaker, dictating=lambda: bool(agent.calls), audit=audit))

    assert len(agent.calls) == 1
    assert _events_but_moves(audit) == ["wake_ignored", "voice_timing"]


def test_no_window_opens_while_a_meeting_runs() -> None:
    agent = Agent()

    _run(_follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), Speaker(), meeting=lambda: True))

    assert len(agent.calls) == 1


def test_speech_in_the_window_is_dropped_when_a_meeting_started_meanwhile() -> None:
    agent = Agent()
    meeting = [False]
    mic = Mic(*REQUEST, SPEECH, lambda: meeting.__setitem__(0, True), *FOLLOW_UP_REQUEST[1:])

    _run(_follow_loop(agent, mic, Speaker(), meeting=lambda: meeting[0]))

    assert len(agent.calls) == 1


def test_no_window_opens_while_the_microphone_is_muted() -> None:
    muted = [False]

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        muted[0] = True  # the owner mutes the microphone while Jarvis answers
        return "Done."

    agent = Agent(reply)

    _run(
        _follow_loop(
            agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), Speaker(), mic_muted=lambda: muted[0]
        )
    )

    assert len(agent.calls) == 1


def test_no_window_opens_while_other_audio_plays() -> None:
    """Lyrics, a video or a call are not the owner's next request."""
    agent = Agent()

    _run(_follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), Speaker(), media=lambda: True))

    assert len(agent.calls) == 1


def test_the_owner_can_keep_the_window_while_other_audio_plays() -> None:
    agent = Agent()
    cfg = FOLLOW_UP.model_copy(update={"follow_up_over_audio": True})
    mic = Mic(*REQUEST, *FOLLOW_UP_REQUEST)

    _run(_follow_loop(agent, mic, Speaker(), cfg=cfg, media=lambda: True))

    assert len(agent.calls) == 2


def test_no_window_opens_while_it_cannot_be_told_whether_audio_plays() -> None:
    agent = Agent()

    _run(_follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), Speaker(), media=lambda: None))

    assert len(agent.calls) == 1


def test_speech_in_the_window_is_dropped_when_audio_started_meanwhile() -> None:
    agent = Agent()
    playing = [False]
    mic = Mic(*REQUEST, SPEECH, lambda: playing.__setitem__(0, True), *FOLLOW_UP_REQUEST[1:])

    _run(_follow_loop(agent, mic, Speaker(), media=lambda: playing[0]))

    assert len(agent.calls) == 1


def test_no_window_opens_while_the_status_is_unknown() -> None:
    agent = Agent()

    _run(_follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), Speaker(), dictating=lambda: None))

    assert len(agent.calls) == 1


# --- session transitions the loop meets (docs/playbook/session-transitions.md) -----------------


def test_a_wake_word_ignored_at_the_lock_screen_is_taken_after_the_unlock(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="jarvis_host.voice")
    agent = Agent()
    speaker = Speaker()
    locked = [True]
    mic = Mic(*REQUEST, SILENCE, lambda: locked.__setitem__(0, False), SILENCE, *REQUEST)

    _run(_loop(agent, mic, speaker, locked=lambda: locked[0]))

    assert "the wake word was ignored: the screen is locked" in caplog.text
    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]  # only the second wake word
    assert speaker.said == ["Done."]
    assert speaker.chimes == 1


def _lost_mic_loop(
    agent: Agent,
    script: Capture,
    speaker: Speaker,
    *,
    clock: Callable[[], float] | None = None,
    asleep_s: Callable[[], float] = lambda: 0.0,
    after_sleep: Callable[[], None] = lambda: None,
) -> tuple[VoiceLoop, list[State]]:
    """A loop on a microphone that reopens when its capture ends, with the states it reopened in."""
    reopened: list[State] = []
    mic = PausableMic(script, wait=_no_waits)

    def reopen() -> bool:
        reopened.append(loop.state)
        return mic.recover()

    loop = VoiceLoop(
        agent,
        mic,
        Wake(),
        Vad(),
        speaker,
        CFG,
        lambda _samples: "stop process 42",
        clock=clock or Clock(),
        reopen=reopen,
        asleep_s=asleep_s,
        after_sleep=after_sleep,
    )
    return loop, reopened


def test_a_suspend_while_a_request_is_in_flight_is_noticed_once_it_is_answered() -> None:
    asleep = [0.0]
    woke: list[bool] = []
    slept_before: list[int] = []

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        slept_before.append(len(woke))
        if len(slept_before) == 1:
            asleep[0] += 600.0  # the PC suspends while the agent works
        return "Done."

    speaker = Speaker()
    mic = Mic(*REQUEST, SILENCE, SILENCE, *REQUEST)
    loop = _loop(
        Agent(reply),
        mic,
        speaker,
        asleep_s=lambda: asleep[0],
        after_sleep=lambda: woke.append(True),
    )

    _run(loop)

    assert speaker.said == ["Done.", "Done."]  # the request in flight is answered, not dropped
    assert woke == [True]
    assert slept_before == [0, 1]  # the loop listened afresh before the second request


@pytest.mark.parametrize("frame_between", [True, False], ids=["a frame between", "none between"])
def test_a_microphone_lost_right_after_a_suspend_is_reopened_and_listening_is_afresh(
    *, frame_between: bool
) -> None:
    # PipeWire often restarts on resume: the capture that ended may be the first thing seen.
    asleep = [0.0]
    woke: list[bool] = []
    agent = Agent()

    def suspend() -> None:
        asleep[0] += 600.0

    def end() -> None:
        script.end()

    script = Capture(
        SILENCE,
        suspend,
        *([SILENCE] if frame_between else []),
        end,
        SILENCE,
        SILENCE,
        *REQUEST,
    )
    speaker = Speaker()
    loop, reopened = _lost_mic_loop(
        agent,
        script,
        speaker,
        asleep_s=lambda: asleep[0],
        after_sleep=lambda: woke.append(True),
    )

    _run(loop)

    assert reopened == [State.NO_MIC]
    assert woke == [True]  # once, whichever came first
    assert speaker.said == ["Done."]  # a request after both is heard
    assert loop.state is State.IDLE


def test_a_follow_up_window_open_across_a_suspend_is_over_when_the_pc_wakes() -> None:
    # The window counts audio frames, which stand still while the PC sleeps.
    asleep = [0.0]
    woke: list[bool] = []

    def suspend() -> None:
        asleep[0] += 600.0

    agent = Agent()
    mic = Mic(*EXACT_REQUEST, *[SILENCE] * 3, suspend, *FOLLOW_UP_REQUEST)
    loop = _loop(
        agent,
        mic,
        Speaker(),
        cfg=FOLLOW_UP,
        transcribe=_texts("a", "b"),
        asleep_s=lambda: asleep[0],
        after_sleep=lambda: woke.append(True),
    )

    _run(loop)

    assert [text for text, _ in agent.calls] == ["a"]  # nothing said after waking is a request
    assert woke == [True]
    assert loop.state is State.IDLE


def test_follow_up_speech_heard_before_a_suspend_is_not_taken_when_the_pc_wakes() -> None:
    # Ending the stream returns the speech kept so far; a half-heard request must not be answered.
    asleep = [0.0]

    def suspend() -> None:
        asleep[0] += 600.0

    agent = Agent()
    mic = Mic(*EXACT_REQUEST, SPEECH, SPEECH, SPEECH, SPEECH, suspend, SPEECH)
    loop = _loop(
        agent,
        mic,
        Speaker(),
        cfg=FOLLOW_UP,
        transcribe=_texts("a", "b"),
        asleep_s=lambda: asleep[0],
    )

    _run(loop)

    assert [text for text, _ in agent.calls] == ["a"]


def _request_open_across_a_suspend(
    before: list[NDArray[np.int16]], after: list[NDArray[np.int16]]
) -> tuple[Agent, Speaker, list[bool], VoiceLoop]:
    """A wake word, `before`, a suspend, `after`, then one whole request."""
    asleep = [0.0]
    woke: list[bool] = []

    def suspend() -> None:
        asleep[0] += 600.0

    agent = Agent()
    speaker = Speaker()
    mic = Mic(WAKE, *before, suspend, *after, *REQUEST)
    loop = _loop(
        agent, mic, speaker, asleep_s=lambda: asleep[0], after_sleep=lambda: woke.append(True)
    )
    return agent, speaker, woke, loop


def test_a_request_spoken_after_the_pc_woke_is_not_one_for_a_wake_word_heard_before_the_sleep() -> (
    None
):
    agent, speaker, woke, loop = _request_open_across_a_suspend(
        [], [SPEECH, SPEECH, SPEECH, *[SILENCE] * 5]
    )

    _run(loop)

    assert woke == [True]
    assert [text for text, _ in agent.calls] == ["pause the music"]  # only the request after it
    assert speaker.chimes == 2
    assert loop.state is State.IDLE


def test_a_request_begun_before_a_suspend_is_dropped_when_the_pc_wakes() -> None:
    # Ending the stream returns the speech kept so far; a half-heard request must not be answered.
    agent, speaker, woke, loop = _request_open_across_a_suspend([SPEECH, SPEECH, SPEECH], [SPEECH])

    _run(loop)

    assert woke == [True]
    assert [text for text, _ in agent.calls] == ["pause the music"]
    assert speaker.chimes == 2
    assert loop.state is State.IDLE


def _strata_without_its_file(tmp_path: Path, naps: list[float]) -> StrataModel:
    return StrataModel(
        ModelConfig(base_url=Config().model_base_url()),
        "key",
        transport=httpx.MockTransport(_refuse),
        sleep=naps.append,
        model_file=tmp_path / "gone.gguf",
    )


def _refuse(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def test_a_spoken_request_with_the_model_drive_missing_is_apologised_for_at_once_by_voice(
    tmp_path: Path,
) -> None:
    # systemd skipped Strata (`ConditionPathExists=`): the real agent says why; the loop speaks it.
    naps: list[float] = []
    model = _strata_without_its_file(tmp_path, naps)
    agent = RealAgent(model, Registry([no_action_operation()]), "system", AuditLog(None), {})
    speaker = Speaker()
    loop = VoiceLoop(
        agent, Mic(*REQUEST), Wake(), Vad(), speaker, CFG, lambda _samples: "stop process 42"
    )

    _run(loop)

    assert " ".join(speaker.said) == MODEL_MISSING  # heard in full, and no second apology
    assert naps == []  # no waiting for a server that is not coming
    assert loop.state is State.IDLE


def _job(ident: int, action: str, text: str) -> Job:
    return Job(ident, cast("Any", action), text, "none", "", (), 0, 1000.0)


@dataclass
class DueJobs:
    """The jobs file's due jobs: given once, at the first look after `ready` turns true."""

    items: list[Due]
    ready: Callable[[], bool] = lambda: True
    looks: int = 0

    def __call__(self) -> list[Due]:
        self.looks += 1
        if not self.ready():
            return []
        items, self.items = self.items, []
        return items


def test_a_due_reminder_is_said_after_a_chime_and_audited() -> None:
    agent = Agent()
    speaker = Speaker()
    audit = AuditLog(None)
    jobs = DueJobs([Due(_job(3, "remind", "take the bread out"), 5.0)])

    _run(_loop(agent, Mic(*[SILENCE] * 3), speaker, audit=audit, due=jobs))

    assert speaker.chimes == 1
    assert speaker.said == ["Reminder: take the bread out"]
    assert agent.calls == []
    assert [
        (e["event"], e["id"], e["action"]) for e in audit.events if e["event"] != "voice_state"
    ] == [("schedule_due", 3, "remind")]


def test_a_due_reminder_is_published_for_text_front_ends_as_well_as_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = announce.Hub()
    monkeypatch.setattr(announce, "HUB", hub)
    speaker = Speaker()
    jobs = DueJobs([Due(_job(3, "remind", "take the bread out"), 5.0)])

    _run(_loop(Agent(), Mic(*[SILENCE] * 3), speaker, due=jobs))

    assert speaker.said == ["Reminder: take the bread out"]
    assert [(a.kind, a.text) for a in hub.recent()] == [
        ("reminder", "Reminder: take the bread out")
    ]


def test_a_notice_of_the_service_is_said_after_a_chime_and_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The model server it gave up on: the owner must hear it, not only an open window.
    hub = announce.Hub()
    monkeypatch.setattr(announce, "HUB", hub)
    speaker = Speaker()
    waiting = ["The model server keeps failing to start."]

    def notices() -> list[str]:
        taken, waiting[:] = list(waiting), []
        return taken

    _run(_loop(Agent(), Mic(*[SILENCE] * 3), speaker, notices=notices))

    assert speaker.chimes == 1
    assert speaker.said == ["The model server keeps failing to start."]
    assert [(a.kind, a.text) for a in hub.recent()] == [
        ("service", "The model server keeps failing to start.")
    ]


def test_a_notice_of_the_service_waits_while_the_owner_dictates() -> None:
    # Held like a reminder (VC-1): not said over dictation or a meeting, but kept, and said once
    # it is over.
    speaker = Speaker()
    waiting = ["The model server keeps failing to start."]
    busy = {"dictating": True}

    def notices() -> list[str]:
        taken, waiting[:] = list(waiting), []
        return taken

    mic = Mic(
        *[SILENCE] * 5,
        lambda: _nothing_said(speaker),
        lambda: busy.update({"dictating": False}),
        *[SILENCE] * 3,
    )
    _run(_loop(Agent(), mic, speaker, notices=notices, dictating=lambda: busy["dictating"]))

    assert speaker.said == ["The model server keeps failing to start."]


def test_a_notice_of_the_service_waits_while_a_meeting_runs() -> None:
    speaker = Speaker()
    waiting = ["The model server keeps failing to start."]

    def notices() -> list[str]:
        taken, waiting[:] = list(waiting), []
        return taken

    _run(_loop(Agent(), Mic(*[SILENCE] * 3), speaker, notices=notices, meeting=lambda: True))

    assert speaker.said == []


def _nothing_said(speaker: Speaker) -> None:
    assert speaker.said == []


def test_the_reply_to_a_scheduled_request_is_published_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = announce.Hub()
    monkeypatch.setattr(announce, "HUB", hub)
    jobs = DueJobs([Due(_job(2, "do", "pause the music"), 1.0)])

    _run(_loop(Agent(lambda _t, _h, _o: "Paused."), Mic(SILENCE), Speaker(), due=jobs))

    assert [(a.kind, a.text) for a in hub.recent()] == [("schedule", "Paused.")]


def test_a_request_the_owner_makes_is_not_published(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = announce.Hub()
    monkeypatch.setattr(announce, "HUB", hub)

    _run(_loop(Agent(lambda _t, _h, _o: "Hello."), Mic(*[SPEECH] * 3, SILENCE), Speaker()))

    assert hub.recent() == []


def test_a_late_reminder_says_how_late_it_is() -> None:
    speaker = Speaker()
    jobs = DueJobs([Due(_job(1, "remind", "call the garage"), 25 * 60.0)])

    _run(_loop(Agent(), Mic(SILENCE), speaker, due=jobs))

    assert speaker.said == ["This reminder was due 25 minutes ago: call the garage"]


def test_a_due_request_goes_to_the_agent_as_the_owners_and_its_reply_is_spoken() -> None:
    agent = Agent(lambda _t, _h, _o: "Paused.")
    speaker = Speaker()
    jobs = DueJobs([Due(_job(2, "do", "pause the music"), 1.0)])

    _run(_loop(agent, Mic(SILENCE), speaker, due=jobs))

    assert len(agent.calls) == 1
    text, origin = agent.calls[0]
    assert text.endswith("pause the music")
    assert origin is Origin.OWNER_SPEECH
    assert speaker.said == ["Paused."]
    assert speaker.chimes == 0


@dataclass
class Runs:
    """What the loop kept of how each job ran, in order: (job id, outcome)."""

    kept: list[tuple[int, str]] = field(default_factory=list[tuple[int, str]])
    broken: bool = False

    def __call__(self, job: Job, outcome: Outcome) -> None:
        if self.broken:
            msg = "the jobs file is gone"
            raise OSError(msg)
        self.kept.append((job.id, outcome))


def test_a_due_request_keeps_started_then_how_the_agent_said_it_ended() -> None:
    def declined(_text: str, hooks: Hooks, _origin: Origin) -> str:
        hooks.finished("stopped")
        return "Stopped."

    runs = Runs()
    due = DueJobs([Due(_job(2, "do", "pause the music"), 1.0)])

    _run(_loop(Agent(declined), Mic(SILENCE), Speaker(), due=due, ran=runs))

    assert runs.kept == [(2, "started"), (2, "stopped")]


def test_a_due_reminder_said_keeps_completed_and_a_missed_job_keeps_missed() -> None:
    runs = Runs()
    due = DueJobs([Due(_job(3, "remind", "stretch"), 1.0), Due(_job(4, "do", "x"), 3600.0)])

    _run(_loop(Agent(), Mic(SILENCE), Speaker(), due=due, ran=runs))

    assert runs.kept == [(3, "started"), (3, "completed"), (4, "missed")]


def test_a_due_request_that_fails_keeps_failed() -> None:
    def broken(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        msg = "the agent broke"
        raise RuntimeError(msg)

    runs = Runs()
    due = DueJobs([Due(_job(2, "do", "pause the music"), 1.0)])

    _run(_loop(Agent(broken), Mic(SILENCE), Speaker(), due=due, ran=runs))

    assert runs.kept == [(2, "started"), (2, "failed")]


def test_a_result_that_cannot_be_kept_does_not_stop_the_reminder() -> None:
    speaker = Speaker()
    due = DueJobs([Due(_job(3, "remind", "stretch"), 1.0)])

    _run(_loop(Agent(), Mic(SILENCE), speaker, due=due, ran=Runs(broken=True)))

    assert any("stretch" in line for line in speaker.said)


def test_a_due_request_added_beside_outside_text_runs_with_that_text_counted() -> None:
    agent = Agent()
    audit = AuditLog(None)
    job = replace(_job(2, "do", "pause the music"), outside=("web",))

    _run(_loop(agent, Mic(SILENCE), Speaker(), audit=audit, due=DueJobs([Due(job, 1.0)])))

    assert agent.calls[0][1] is Origin.OWNER_SPEECH
    assert agent.steered == [frozenset({"web"})]
    assert agent.scheduled == [True]  # its words are the model's, not the owner's own
    assert agent.commands == [Reach.NONE]  # model-written words take no plain command
    due = next(e for e in audit.events if e["event"] == "schedule_due")
    assert (due["foreign"], due["outside"]) == (False, ["web"])


def test_a_due_request_first_heard_in_pc_audio_runs_as_pc_audio() -> None:
    agent = Agent()
    job = replace(_job(2, "do", "pause the music"), foreign=True)

    _run(_loop(agent, Mic(SILENCE), Speaker(), due=DueJobs([Due(job, 1.0)])))

    assert agent.calls[0][1] is Origin.PC_AUDIO


def test_a_due_request_the_owner_alone_asked_for_runs_as_theirs() -> None:
    agent = Agent()

    _run(_loop(agent, Mic(SILENCE), Speaker(), due=DueJobs([Due(_job(2, "do", "x"), 1.0)])))

    assert agent.steered == [frozenset()]


def test_a_job_that_came_too_late_is_not_done_but_audited_as_missed() -> None:
    agent = Agent()
    speaker = Speaker()
    audit = AuditLog(None)
    jobs = DueJobs(
        [
            Due(_job(4, "do", "pause the music"), 3600.0),
            Due(_job(5, "remind", "stretch"), 7 * 3600.0),
        ]
    )

    _run(_loop(agent, Mic(SILENCE), speaker, audit=audit, due=jobs))

    assert agent.calls == []
    # Each is said, so that the owner knows, and neither is done.
    assert speaker.said == [
        "A scheduled request came too late to run, so it was not done: pause the music",
        "This reminder may have been missed: stretch",
    ]
    assert [
        (e["event"], e["id"], e["late_s"]) for e in audit.events if e["event"] != "voice_state"
    ] == [
        ("schedule_missed", 4, 3600),
        ("schedule_missed", 5, 7 * 3600),
    ]


def test_a_repeating_reminder_that_came_too_late_is_not_told_of() -> None:
    speaker = Speaker()  # its next one comes soon enough
    job = replace(_job(5, "remind", "stretch"), repeat="every", every=30)

    _run(_loop(Agent(), Mic(SILENCE), speaker, due=DueJobs([Due(job, 3600.0)])))

    assert speaker.said == []


def test_due_jobs_wait_while_the_owner_dictates_or_a_meeting_runs() -> None:
    speaker = Speaker()
    dictating = threading.Event()
    dictating.set()
    meeting = threading.Event()
    jobs = DueJobs([Due(_job(1, "remind", "stretch"), 0.0)])
    mic = Mic(
        *[SILENCE] * 3,
        dictating.clear,
        meeting.set,
        *[SILENCE] * 3,
        lambda: _no_word_yet(speaker),
        meeting.clear,
        *[SILENCE] * 3,
    )

    _run(_loop(Agent(), mic, speaker, dictating=dictating.is_set, meeting=meeting.is_set, due=jobs))

    assert speaker.said == ["Reminder: stretch"]


def test_a_request_held_back_by_dictation_for_too_long_is_missed() -> None:
    agent = Agent()
    audit = AuditLog(None)
    clock = Clock()
    dictating = threading.Event()
    dictating.set()
    jobs = DueJobs([Due(_job(6, "do", "pause the music"), 60.0)])
    mic = Mic(SILENCE, clock.advance(15 * 60), dictating.clear, *[SILENCE] * 3)

    _run(
        _loop(agent, mic, Speaker(), clock=clock, dictating=dictating.is_set, audit=audit, due=jobs)
    )

    assert agent.calls == []
    assert [(e["event"], e["late_s"]) for e in audit.events if e["event"] != "voice_state"] == [
        ("schedule_missed", 16 * 60)
    ]


def _no_word_yet(speaker: Speaker) -> None:
    assert speaker.said == []


def test_no_follow_up_is_taken_after_a_reminder() -> None:
    # Nobody asked for the reminder: speech right after it is not taken as a request.
    agent = Agent()
    speaker = Speaker()
    cfg = CFG.model_copy(update={"follow_up_s": 2.0})
    jobs = DueJobs([Due(_job(1, "remind", "stretch"), 0.0)])

    _run(_loop(agent, Mic(SILENCE, *ANSWER, *[SILENCE] * 5), speaker, cfg=cfg, due=jobs))

    assert agent.calls == []
    assert speaker.said == ["Reminder: stretch"]


def test_a_jobs_file_that_cannot_be_read_is_logged_once_and_listening_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent = Agent()

    def broken() -> list[Due]:
        msg = "permission denied"
        raise OSError(msg)

    with caplog.at_level(logging.ERROR, logger="jarvis_host.voice"):
        _run(_loop(agent, Mic(*[SILENCE] * 3, *REQUEST), Speaker(), due=broken))

    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert len([r for r in caplog.records if "scheduled requests" in r.getMessage()]) == 1


def test_playback_and_capture_are_busy_for_updates() -> None:
    idle_checks: list[bool] = []

    def probe() -> None:
        with modes.voice_idle() as idle:
            idle_checks.append(idle)

    class ProbingSpeaker(Speaker):
        @override
        def wait(self) -> None:
            probe()
            super().wait()

    speaker = ProbingSpeaker()
    _run(_loop(Agent(), Mic(WAKE, probe, *REQUEST[1:]), speaker))

    assert speaker.said
    assert idle_checks
    assert not any(idle_checks)
    with modes.voice_idle() as idle:
        assert idle


# Screen watches


@dataclass
class Screens:
    """The screen watches as the loop sees them: due once, then their lines are given."""

    lines: list[str] = field(default_factory=list[str])
    written: list[str] = field(default_factory=list[str])  # the lines as they read; else `lines`
    due: bool = True
    checks: int = 0
    broken: bool = False
    asked: int = 0
    stops: list[object] = field(default_factory=list[object])
    written_lines: list[str] = field(default_factory=list[str])
    meanwhile: Callable[[], object] = lambda: None  # what happens while a check runs

    def ready(self) -> bool:
        self.asked += 1
        return self.due

    def check_due(self, stop: Callable[[], bool]) -> list[str]:
        self.meanwhile()
        self.checks += 1
        self.due = False
        self.stops.append(stop)
        if self.broken:
            msg = "the model server is down"
            raise RuntimeError(msg)
        lines, self.lines = self.lines, []
        self.written_lines, self.written = self.written or lines, []
        return lines


def test_a_watch_line_is_said_after_a_chime_when_the_loop_is_idle() -> None:
    speaker = Speaker()
    screens = Screens(["Heads up: the build finished."])
    mic = Mic(SILENCE, Idle(lambda: bool(speaker.said)), SILENCE)

    _run(_loop(Agent(), mic, speaker, watching=screens))

    assert screens.checks == 1  # one check, however many frames passed
    assert speaker.said == ["Heads up: the build finished."]
    assert speaker.chimes == 1


def test_a_watch_line_is_published_for_text_front_ends_as_it_reads_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = announce.Hub()
    monkeypatch.setattr(announce, "HUB", hub)
    speaker = Speaker()
    screens = Screens(
        ["Heads up: the editor stopped responding."],
        written=["Heads up: code (PID 4242) stopped responding 31 seconds ago."],
    )
    mic = Mic(SILENCE, Idle(lambda: bool(speaker.said)), SILENCE)

    _run(_loop(Agent(), mic, speaker, watching=screens))

    assert speaker.said == ["Heads up: the editor stopped responding."]
    assert [(a.kind, a.text) for a in hub.recent()] == [
        ("watch", "Heads up: code (PID 4242) stopped responding 31 seconds ago.")
    ]


def test_no_check_is_made_while_jarvis_speaks_is_paused_or_the_owner_dictates() -> None:
    screens = Screens(["Heads up: x."])
    speaker = Speaker()
    speaker.busy = True
    dictating = threading.Event()
    dictating.set()
    paused = threading.Event()
    paused.set()
    mic = Mic(*[SILENCE] * 10)

    _run(
        _loop(
            Agent(),
            mic,
            speaker,
            watching=screens,
            dictating=dictating.is_set,
            paused=paused.is_set,
        )
    )

    assert (screens.checks, speaker.said) == (0, [])


@pytest.mark.parametrize("quiet", ["busy", "paused", "dictating", "meeting", "locked"])
def test_a_check_waits_for_each_of_them_alone(quiet: str) -> None:
    screens = Screens(["Heads up: x."])
    speaker = Speaker()
    flags = {"busy": False, "paused": False, "dictating": False, "meeting": False, "locked": False}
    flags[quiet] = True
    speaker.busy = flags["busy"]
    clock = Clock()
    mic = Mic(
        *[SILENCE] * 6,
        lambda: flags.update({quiet: False}),
        clock.advance(10),  # past the few seconds the lock's answer is kept
        lambda: setattr(speaker, "busy", False),
        Idle(lambda: bool(speaker.said)),
    )

    _run(
        _loop(
            Agent(),
            mic,
            speaker,
            watching=screens,
            paused=lambda: flags["paused"],
            dictating=lambda: flags["dictating"],
            meeting=lambda: flags["meeting"],
            locked=lambda: flags["locked"],
            clock=clock,
        )
    )

    assert screens.checks == 1
    assert speaker.said == ["Heads up: x."]


def test_a_check_that_fails_is_logged_and_the_loop_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    screens = Screens(broken=True)
    speaker = Speaker()
    mic = Mic(*[SILENCE] * 5)

    with caplog.at_level(logging.ERROR):
        _run(_loop(Agent(), mic, speaker, watching=screens))

    assert screens.checks == 1
    for thread in threading.enumerate():  # the check logs on its own thread
        if thread.name == "jarvis-screen-watch":
            thread.join(5)
    assert "check failed" in caplog.text
    assert speaker.said == []


def test_lines_made_while_the_owner_dictates_wait_until_it_is_over() -> None:
    dictating = threading.Event()
    screens = Screens(["Heads up: x."], meanwhile=dictating.set)  # before its line is there
    speaker = Speaker()
    mic = Mic(
        SILENCE,
        Idle(lambda: screens.checks == 1),
        *[SILENCE] * 5,
        lambda: _no_word_yet(speaker),
        dictating.clear,
        Idle(lambda: bool(speaker.said)),
    )

    _run(_loop(Agent(), mic, speaker, watching=screens, dictating=dictating.is_set))

    assert speaker.said == ["Heads up: x."]


def test_nothing_due_and_nothing_to_say_asks_nothing_per_frame() -> None:
    # The lock check starts a program: it must not run on every audio frame.
    screens = Screens(due=False)
    asked: list[str] = []

    def probe(name: str, answer: bool | None) -> Callable[[], bool | None]:
        def ask() -> bool | None:
            asked.append(name)
            return answer

        return ask

    _run(
        _loop(
            Agent(),
            Mic(*[SILENCE] * 50),
            Speaker(),
            watching=screens,
            locked=cast("Callable[[], bool]", probe("locked", False)),
            dictating=probe("dictating", False),
            meeting=cast("Callable[[], bool]", probe("meeting", False)),
        )
    )

    assert asked == []
    assert screens.checks == 0


def test_the_lock_is_asked_once_per_few_seconds_while_a_check_is_waited_for() -> None:
    screens = Screens()
    locks: list[int] = []
    flags = {"locked": True}

    def locked() -> bool:
        locks.append(1)
        return flags["locked"]

    clock = Clock()
    mic = Mic(
        *[SILENCE] * 30,  # locked all this time: asked once, not 30 times
        lambda: flags.update({"locked": False}),
        clock.advance(6),
        Idle(lambda: screens.checks == 1),
    )

    _run(_loop(Agent(), mic, Speaker(), watching=screens, locked=locked, clock=clock))

    assert len(locks) == 2  # once while locked, once after the answer went stale


def test_the_lock_is_asked_less_often_while_the_screen_stays_locked() -> None:
    # A watch due while the owner is away must not start the lock query every few seconds
    # for the whole night: the answer is kept longer each time it is still "locked".
    screens = Screens()
    locks: list[int] = []
    flags = {"locked": True}

    def locked() -> bool:
        locks.append(1)
        return flags["locked"]

    clock = Clock()
    steps: list[Step] = []
    for _ in range(720):  # an hour, five seconds at a time
        steps += [SILENCE, clock.advance(5)]
    mic = Mic(
        *steps,
        lambda: flags.update({"locked": False}),
        clock.advance(voice.SCREEN_LOCK_MAX_S),
        Idle(lambda: screens.checks == 1),
    )

    _run(_loop(Agent(), mic, Speaker(), watching=screens, locked=locked, clock=clock))

    assert len(locks) <= 3600 / voice.SCREEN_LOCK_MAX_S + 10  # not 720
    assert screens.checks == 1  # once unlocked, the check still runs


def test_no_check_starts_within_a_few_seconds_of_a_request() -> None:
    screens = Screens()
    speaker = Speaker()
    clock = Clock()
    jobs = DueJobs([Due(_job(1, "remind", "stretch"), 0.0)])
    mic = Mic(
        *[SILENCE] * 10,
        lambda: _no_check_yet(screens),
        clock.advance(11),
        Idle(lambda: screens.checks == 1),
    )

    _run(_loop(Agent(), mic, speaker, watching=screens, due=jobs, clock=clock))

    assert speaker.said[:1] == ["Reminder: stretch"]


def _no_check_yet(screens: Screens) -> None:
    assert screens.checks == 0


def test_a_check_under_way_is_dropped_when_a_request_begins() -> None:
    dropped = threading.Event()
    started = threading.Event()

    class Waiting(Screens):
        @override
        def check_due(self, stop: Callable[[], bool]) -> list[str]:
            self.checks += 1
            self.due = False
            started.set()
            for _ in range(2000):
                if stop():
                    dropped.set()
                    return []
                threading.Event().wait(0.002)
            return []

    screens = Waiting()
    jobs = DueJobs([Due(_job(1, "remind", "stretch"), 0.0)], ready=started.is_set)
    speaker = Speaker()
    mic = Mic(SILENCE, Idle(dropped.is_set))

    _run(_loop(Agent(), mic, speaker, watching=screens, due=jobs))

    assert dropped.is_set()
    assert speaker.said == ["Reminder: stretch"]


def test_a_check_is_dropped_when_the_wake_word_is_heard() -> None:
    dropped = threading.Event()
    started = threading.Event()

    class Waiting(Screens):
        @override
        def check_due(self, stop: Callable[[], bool]) -> list[str]:
            self.checks += 1
            self.due = False
            started.set()
            for _ in range(2000):
                if stop():
                    dropped.set()
                    return []
                threading.Event().wait(0.002)
            return []

    screens = Waiting()
    mic = Mic(*[SILENCE] * 3, Idle(started.is_set), *REQUEST, Idle(dropped.is_set))

    _run(_loop(Agent(), mic, Speaker(), watching=screens))

    assert dropped.is_set()


# A long wait is said once (`audio.working_line_s`): what Jarvis is doing, never over the answer.
LONG_WAIT = CFG.model_copy(update={"working_line_s": 0.05})
BEYOND_THE_LINE_S = 0.25  # the request keeps on this long after the line is due


def test_a_long_wait_says_what_jarvis_is_doing_before_the_answer() -> None:
    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.recorded is not None
        hooks.recorded({"event": "tool_call", "op": "web_search"})
        until(lambda: bool(speaker.said))()  # the answer is ready only after the line was said
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=LONG_WAIT))

    assert speaker.said == ["Searching the web.", "Done."]


def test_the_working_line_is_suppressed_when_the_owner_asked_for_silence() -> None:
    speaker = Speaker()
    loop = _loop(Agent(), Mic(), speaker)
    loop.state = State.THINK

    loop._asked_quiet()
    loop._say_working()

    assert speaker.said == []


def test_a_quick_reply_gets_no_working_line() -> None:
    speaker = Speaker()
    patient = CFG.model_copy(update={"working_line_s": 30.0})

    _run(_loop(Agent(lambda _t, _h, _o: "Paused."), Mic(*REQUEST), speaker, cfg=patient))

    assert speaker.said == ["Paused."]


def test_the_working_line_is_said_once_however_long_the_wait() -> None:
    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.recorded is not None
        hooks.recorded({"event": "model_call"})
        until(lambda: bool(speaker.said))()
        threading.Event().wait(BEYOND_THE_LINE_S)
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=LONG_WAIT))

    assert speaker.said == ["Still thinking.", "Done."]


def test_the_working_line_is_not_said_over_words_already_on_their_way() -> None:
    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Here is the first part.")
        threading.Event().wait(BEYOND_THE_LINE_S)
        return ""  # the reply was all said through `speak`

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=LONG_WAIT))

    assert speaker.said == ["Here is the first part."]


def test_the_working_line_is_not_said_after_a_line_about_the_model_waking() -> None:
    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        hooks.waking()
        threading.Event().wait(BEYOND_THE_LINE_S)
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=LONG_WAIT))

    assert speaker.said == [voice.WAKING, "Done."]


def test_the_working_line_can_be_turned_off() -> None:
    speaker = Speaker()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        threading.Event().wait(BEYOND_THE_LINE_S)
        return "Done."

    off = CFG.model_copy(update={"working_line_s": 0})
    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=off))

    assert speaker.said == ["Done."]


def test_a_request_that_runs_on_its_own_gets_no_working_line() -> None:
    speaker = Speaker()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        threading.Event().wait(BEYOND_THE_LINE_S)
        return ""

    loop = _loop(Agent(reply), Mic(), speaker, cfg=LONG_WAIT)

    loop._think("remind me", Origin.OWNER_SPEECH, scheduled=True)

    assert speaker.said == []


def test_the_working_line_timer_ends_with_the_request() -> None:
    speaker = Speaker()
    patient = CFG.model_copy(update={"working_line_s": 30.0})

    _run(_loop(Agent(lambda _t, _h, _o: "Done."), Mic(*REQUEST), speaker, cfg=patient))

    assert not [t for t in threading.enumerate() if t.name == "jarvis-working-line"]


def test_the_working_line_is_not_said_after_the_owner_hushed_the_request() -> None:
    speaker = Speaker()
    loops: list[VoiceLoop] = []

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        loops[0].hush()
        threading.Event().wait(BEYOND_THE_LINE_S)
        return ""

    loop = _loop(Agent(reply), Mic(*REQUEST), speaker, cfg=LONG_WAIT)
    loops.append(loop)
    _run(loop)

    assert speaker.said == []


def test_the_working_line_is_not_said_while_paused() -> None:
    speaker = Speaker()
    paused = threading.Event()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        paused.set()
        threading.Event().wait(BEYOND_THE_LINE_S)
        return ""

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=LONG_WAIT, paused=paused.is_set))

    assert speaker.said == []


def test_the_working_line_is_not_said_once_the_owner_spoke_over_the_thinking() -> None:
    speaker = Speaker()
    patient = CFG.model_copy(update={"working_line_s": 0.4})
    calls: list[int] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        calls.append(1)
        until(hooks.steering)()  # the owner spoke over it while it thought
        threading.Event().wait(0.6)  # the line would be due now
        return "Done." if hooks.steer() else ""

    agent = Agent(reply)
    mic = Mic(*REQUEST, until(agent.called.is_set), WAKE, *REQUEST[1:])
    _run(_loop(agent, mic, speaker, cfg=patient))

    assert len(calls) == 1
    assert speaker.said == ["Done."]


def test_a_request_heard_in_pc_audio_gets_no_working_line() -> None:
    speaker = Speaker()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        threading.Event().wait(BEYOND_THE_LINE_S)
        return ""

    loop = _loop(Agent(reply), Mic(), speaker, cfg=LONG_WAIT)

    loop._think("pause the music", Origin.PC_AUDIO)

    assert speaker.said == []


class _StallingMic:
    """A microphone whose first capture stalls (an `AudioError`), then gives silence."""

    def __init__(self) -> None:
        super().__init__()
        self.opened = 0

    def frames(self) -> Iterator[NDArray[np.int16]]:
        self.opened += 1
        if self.opened == 1:
            msg = "no audio from the microphone for 5 s"
            raise AudioError(msg)
        yield from ()

    def drain(self) -> None:
        pass


def test_a_barge_in_watcher_that_died_is_started_again() -> None:
    # A stalled capture ended the watcher; the next watch of the same request must start a new
    # one, or speaking over Jarvis is dead until the request ends (VB-6).
    mic = _StallingMic()
    loop = _loop(Agent(), mic, Speaker(busy=True))
    loop._watch()
    first = loop._watcher
    assert first is not None
    first[0].join(WAIT_S)
    assert not first[0].is_alive()

    loop._watch()
    second = loop._watcher

    assert second is not None
    assert second[0] is not first[0]
    second[1].set()
    second[0].join(WAIT_S)
    assert mic.opened == 2


def test_a_hush_mid_reply_remembers_and_shares_only_what_was_heard(tmp_path: Path) -> None:
    # ADR 0008: only what the owner heard is kept. A `jarvisctl hush` cuts the reply as speaking
    # over it does (VB-4).
    path = tmp_path / "conversation.json"
    model = ScriptedModel([say("First point. Second point. Third point."), say("Okay.")])
    agent = RealAgent(
        model,
        Registry([no_action_operation()]),
        "system",
        AuditLog(None),
        {},
        shared=Session(path, "voice"),
    )
    speaker = Playing()
    loops: list[VoiceLoop] = []

    def hush_key() -> None:
        speaker.heard.append("First point.")  # one sentence began to play
        loops[0].hush()  # what `jarvisctl hush` does through the control socket

    mic = Mic(*REQUEST, until(lambda: speaker.busy), hush_key, *[REQUEST[-1]] * 3)
    loops.append(_loop(agent, mic, speaker))
    _run(loops[0])

    assert [turn.reply for turn in _shared_turns(path)] == [f"First point. {STOPPED}"]


class CountingPcAudio:
    """PC audio that opens a stream whenever asked, and says how many are open and were opened."""

    def __init__(self) -> None:
        super().__init__()
        self.opened = 0
        self.open = 0

    def sessions(self) -> Generator[Generator[NDArray[np.int16]]]:
        while True:
            self.opened += 1
            yield self._session()

    def _session(self) -> Generator[NDArray[np.int16]]:
        self.open += 1
        try:
            pause = threading.Event()
            while True:
                pause.wait(0.002)
                yield SILENCE
        finally:
            self.open -= 1

    def drain(self) -> None:
        pass


def test_a_pause_closes_the_pc_audio_streams_until_resume() -> None:
    # `jarvisctl pause` lets go of the microphone; PC audio must let go too, and look for no new
    # streams, until resume (VB-2).
    pc = CountingPcAudio()
    paused = threading.Event()
    seen: dict[str, int] = {}

    def note_paused() -> None:
        seen["open"], seen["opened"] = pc.open, pc.opened

    mic = Mic(
        Idle(lambda: pc.open == 1),
        paused.set,
        Idle(lambda: pc.open == 0),
        *[SILENCE] * 20,
        note_paused,
        paused.clear,
        Idle(lambda: pc.open == 1),
    )

    _run(_loop(Agent(), mic, Speaker(), pc=pc, paused=paused.is_set))

    assert seen == {"open": 0, "opened": 1}  # closed, and no stream looked for while paused
    assert pc.opened == 2  # opened again after the resume


def test_a_repeating_job_held_through_dictation_is_given_once() -> None:
    speaker = Speaker()
    dictating = threading.Event()
    dictating.set()
    every = replace(_job(5, "remind", "stretch"), repeat="every", every=5)
    takes = [[Due(replace(every, next=n * 300.0), 0.0)] for n in range(3)]

    def due() -> list[Due]:
        return takes.pop(0) if takes else []

    mic = Mic(*[SILENCE] * 3, dictating.clear, *[SILENCE] * 3)

    _run(_loop(Agent(), mic, speaker, dictating=dictating.is_set, due=due))

    assert speaker.said == ["Reminder: stretch"]


def test_how_late_a_due_request_is_counts_from_when_it_is_run() -> None:
    clock = Clock()
    agent = Agent(lambda _t, _h, _o: clock.advance(LATE_S)() or "Done.")
    audit = AuditLog(None)
    due = DueJobs([Due(_job(1, "do", "first"), 1.0), Due(_job(2, "do", "second"), 1.0)])

    _run(_loop(agent, Mic(SILENCE), Speaker(), clock=clock, audit=audit, due=due))

    (asked,) = agent.calls  # the second came too late once the first had run
    assert asked[0].endswith(" first")
    assert [
        (e["event"], e["id"]) for e in audit.events if str(e["event"]).startswith("schedule")
    ] == [
        ("schedule_due", 1),
        ("schedule_missed", 2),
    ]


def test_a_reminder_due_as_jarvis_stops_is_left_for_the_next_service_to_tell_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = Runs()
    due = DueJobs([Due(_job(3, "remind", "stretch"), 1.0)])
    loop = _loop(Agent(), Mic(SILENCE), Speaker(), due=due, ran=runs)
    stop = threading.Event()
    real_say = loop._say  # the stop lands as it is said

    def say(words: str) -> None:
        stop.set()
        real_say(words)

    monkeypatch.setattr(loop, "_say", say)
    loop.run(stop.is_set)

    assert runs.kept == [(3, "started")]


def test_a_job_given_again_while_it_is_held_is_missed_once() -> None:
    # The answer with a job was lost, so it is asked for again; dictation holds both.
    clock = Clock()
    speaker = Speaker()
    audit = AuditLog(None)
    dictating = threading.Event()
    dictating.set()
    request = _job(6, "do", "pause the music")
    takes = [[Due(request, 0.0)], [Due(request, 1.0)]]

    def due() -> list[Due]:
        return takes.pop(0) if takes else []

    mic = Mic(*[SILENCE] * 3, clock.advance(LATE_S + 1), dictating.clear, *[SILENCE] * 3)

    _run(
        _loop(Agent(), mic, speaker, clock=clock, dictating=dictating.is_set, audit=audit, due=due)
    )

    assert takes == []
    assert [e["event"] for e in audit.events if e["event"] != "voice_state"] == ["schedule_missed"]
    assert len(speaker.said) == 1


@pytest.mark.parametrize("late_s", [0.0, 7 * 3600.0])
def test_a_job_that_may_have_run_is_not_run_but_said_to_be_perhaps_missed(late_s: float) -> None:
    agent = Agent()
    speaker = Speaker()
    runs = Runs()
    jobs = [_job(6, "do", "pause the music"), _job(7, "remind", "stretch")]
    due = DueJobs([Due(job, late_s) for job in jobs])

    _run(_loop(agent, Mic(SILENCE), speaker, due=due, begin=lambda _j: None, ran=runs))

    assert agent.calls == []
    assert speaker.said == [
        "This scheduled request may not have been done: pause the music",
        "This reminder may have been missed: stretch",
    ]
    assert runs.kept == []  # `begin` noted it, so that it is not done when the clock goes back


@pytest.mark.parametrize("reply_s", [0.0, 0.2], ids=["reply at once", "slow reply"])
def test_a_job_whose_file_is_busy_is_tried_again_and_the_voice_listens_meanwhile(
    reply_s: float,
) -> None:
    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        threading.Event().wait(reply_s)
        return "Done."

    clock = Clock()
    agent = Agent(reply)
    audit = AuditLog(None)
    jobs = [_job(6, "do", "close the blinds"), _job(7, "remind", "stretch")]
    due = DueJobs([Due(job, 1.0) for job in jobs])
    tries: list[int] = []

    def begin(job: Job) -> bool:
        tries.append(job.id)
        if len(tries) == 1:
            raise BusyError("in use")
        return True

    mic = Mic(
        SILENCE,
        lambda: _tried(tries, [6]),  # the other one is not tried either
        *REQUEST,
        *[SILENCE] * 3,
        lambda: _tried(tries, [6]),
        clock.advance(PAUSE_DUE_S),
        *[SILENCE] * 3,
    )
    speaker = Speaker()

    # With barge-in on, the wake watcher would read the microphone while a slow reply is made.
    cfg = CFG.model_copy(update={"barge_in": False})
    _run(_loop(agent, mic, speaker, cfg=cfg, clock=clock, audit=audit, due=due, begin=begin))

    assert tries == [6, 6, 7]
    assert [text.rsplit(maxsplit=3)[-3:] for text, _ in agent.calls] == [
        ["pause", "the", "music"],
        ["close", "the", "blinds"],
    ]
    assert speaker.said[-1] == "Reminder: stretch"
    assert not any("may" in said for said in speaker.said)
    late = {e["id"]: e["late_s"] for e in audit.events if e["event"] == "schedule_due"}
    assert late == {6: 1 + PAUSE_DUE_S, 7: 1 + PAUSE_DUE_S}


def _tried(tries: list[int], what: list[int]) -> None:
    assert tries == what


@dataclass
class _Jobs:
    """The real jobs file, and a voice service that is started on it."""

    path: Path
    now: float = 1_790_000_000.0
    asked: list[str] = field(default_factory=list[str])  # of the agent, by the last service

    def store(self) -> JobStore:
        return JobStore(self.path, lambda: self.now, lambda: self.now)  # nobody sets the clock

    def run(
        self,
        *mic: Step,
        dictating: bool = False,
        paused: Callable[[], bool] = lambda: False,
        speaker: Speaker | None = None,
        agent: Agent | None = None,
        stop: Callable[[], bool] = lambda: False,
    ) -> list[str]:
        """Return what a service says until it is stopped."""
        speaker, agent, store = speaker or Speaker(), agent or Agent(), self.store()
        _loop(
            agent,
            Mic(*(mic or [SILENCE] * 3)),
            speaker,
            due=store.take_due,
            begin=store.begin,
            ran=store.note,
            dictating=lambda: dictating,
            paused=paused,
        ).run(stop)
        self.asked = [text for text, _ in agent.calls]
        return speaker.said


class _EndingSpeaker(Speaker):
    """Sets `ends` as it says its first words."""

    def __init__(self, ends: threading.Event) -> None:
        super().__init__()
        self.ends = ends

    @override
    def queue(self, text: str, *args: Any, **kwargs: Any) -> Any:
        self.ends.set()
        return super().queue(text, *args, **kwargs)


def _three_due(tmp_path: Path) -> _Jobs:
    jobs = _Jobs(tmp_path / "jobs.json")
    for text, action in (("stretch", "remind"), ("tea", "remind"), ("pause the music", "do")):
        jobs.store().add({"text": text, "in_minutes": 5, "action": action})
        jobs.now += 0.01  # so that they come in this order
    jobs.now += 5 * 60
    return jobs


def test_a_stop_leaves_the_jobs_it_kept_from_starting_to_the_next_service(tmp_path: Path) -> None:
    jobs = _three_due(tmp_path)
    stop = threading.Event()

    jobs.run(speaker=_EndingSpeaker(stop), stop=stop.is_set)
    assert jobs.asked == []
    jobs.now += 5

    assert jobs.run() == [
        "This reminder may have been missed: stretch",  # the stop cut it off
        "Reminder: tea",
        "Done.",
    ]
    assert len(jobs.asked) == 1
    assert jobs.run() == []


def test_a_pause_keeps_the_jobs_it_held_back_until_it_is_over(tmp_path: Path) -> None:
    jobs = _three_due(tmp_path)
    paused = threading.Event()
    speaker = _EndingSpeaker(paused)

    def resume() -> None:
        assert not any("tea" in line for line in speaker.said)
        speaker.ends = threading.Event()  # only the first words were paused
        paused.clear()

    said = jobs.run(*[SILENCE] * 2, resume, *[SILENCE] * 3, paused=paused.is_set, speaker=speaker)

    assert said[-2:] == ["Reminder: tea", "Done."]
    assert len(jobs.asked) == 1


@pytest.mark.parametrize("done", [False, True])
def test_a_request_that_a_stop_cuts_off_is_told_of_by_the_next_service(
    tmp_path: Path, *, done: bool
) -> None:
    jobs = _Jobs(tmp_path / "jobs.json")
    jobs.store().add({"text": "pause the music", "in_minutes": 5, "action": "do"})
    jobs.now += 5 * 60
    stop = threading.Event()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        stop.set()
        hooks.finished("completed" if done else "stopped")
        return ""

    jobs.run(agent=Agent(reply), stop=stop.is_set)
    assert len(jobs.asked) == 1

    told = ["This scheduled request may not have been done: pause the music"]
    assert jobs.run() == ([] if done else told)
    assert jobs.asked == []
    assert jobs.run() == []


@pytest.mark.parametrize("repeat", ["none", "every"])
@pytest.mark.parametrize("ends", [False, True])
def test_a_request_that_a_pause_cuts_off_is_told_of_once_after_it(
    tmp_path: Path, repeat: str, *, ends: bool
) -> None:
    jobs = _Jobs(tmp_path / "jobs.json")
    every = {"every_minutes": 5} if repeat == "every" else {}
    jobs.store().add(
        {"text": "stretch", "in_minutes": 5, "action": "do", "repeat": repeat, **every}
    )
    jobs.now += 5 * 60
    paused = threading.Event()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        if len(jobs_asked) > 1:
            return "Done."
        paused.set()
        hooks.finished("stopped")
        return ""

    agent = Agent(reply)
    jobs_asked = agent.calls

    def resume() -> None:
        if repeat == "every":
            jobs.now += 5 * 60  # it came again meanwhile
        paused.clear()

    told = ["This scheduled request may not have been done: stretch"]
    again = ["Done."] if repeat == "every" else []
    mic = [SILENCE] if ends else [SILENCE, resume, *[SILENCE] * 3]
    said = jobs.run(*mic, agent=agent, paused=paused.is_set)

    assert said == ([] if ends else told + again)
    if ends:
        assert jobs.run() == told
    assert jobs.run() == []


def test_a_reminder_held_as_the_service_ends_is_said_by_the_next(tmp_path: Path) -> None:
    jobs = _Jobs(tmp_path / "jobs.json")
    jobs.store().add({"text": "stretch", "in_minutes": 5})
    jobs.now += 5 * 60

    assert jobs.run(dictating=True) == []
    jobs.now += 5
    assert jobs.run() == ["Reminder: stretch"]
    assert jobs.run() == []


@pytest.mark.parametrize(
    ("action", "said"),
    [
        ("do", "This scheduled request may not have been done: stretch"),
        ("remind", "This reminder may have been missed: stretch"),
    ],
)
def test_a_job_that_a_crash_cut_off_is_said_once_and_not_done(
    tmp_path: Path, action: str, said: str
) -> None:
    jobs = _Jobs(tmp_path / "jobs.json")
    store = jobs.store()
    store.add({"text": "stretch", "in_minutes": 5, "action": action})
    jobs.now += 5 * 60
    (due,) = store.take_due()
    assert store.begin(due.job)  # and then the PC went off

    assert jobs.run() == [said]
    assert jobs.asked == []
    assert jobs.run() == []


def test_a_cancelled_request_is_not_done_when_the_file_cannot_say_so(tmp_path: Path) -> None:
    jobs = _Jobs(tmp_path / "jobs.json")
    store = jobs.store()
    store.add({"text": "pause the music", "in_minutes": 5, "action": "do"})
    jobs.now += 5 * 60
    taken = store.take_due()
    jobs.store().cancel(1)
    jobs.path.chmod(0o644)

    speaker, agent = Speaker(), Agent()
    due = DueJobs(taken)
    _run(_loop(agent, Mic(SILENCE), speaker, due=due, begin=store.begin, ran=store.note))

    assert agent.calls == []
    assert speaker.said == ["This scheduled request may not have been done: pause the music"]


def test_two_held_jobs_that_share_a_number_are_both_given() -> None:
    # The jobs file was removed meanwhile, so the numbers began at 1 again.
    speaker = Speaker()
    dictating = threading.Event()
    dictating.set()
    takes = [[Due(_job(1, "remind", "tea"), 0.0)], [Due(_job(1, "remind", "milk"), 0.0)]]

    def due() -> list[Due]:
        return takes.pop(0) if takes else []

    mic = Mic(*[SILENCE] * 3, dictating.clear, *[SILENCE] * 3)

    _run(_loop(Agent(), mic, speaker, dictating=dictating.is_set, due=due))

    assert speaker.said == ["Reminder: tea", "Reminder: milk"]


def test_a_held_job_cancelled_meanwhile_is_not_given() -> None:
    speaker = Speaker()
    runs = Runs()
    dictating = threading.Event()
    dictating.set()
    takes = [[Due(_job(5, "remind", "stretch"), 0.0)]]

    def due() -> list[Due]:
        return takes.pop(0) if takes else []

    mic = Mic(*[SILENCE] * 3, dictating.clear, *[SILENCE] * 3)

    _run(
        _loop(
            Agent(),
            mic,
            speaker,
            dictating=dictating.is_set,
            due=due,
            begin=lambda _j: False,
            ran=runs,
        )
    )

    assert speaker.said == []
    assert runs.kept == []  # not noted as started, nor as anything else


GREETING = CFG.model_copy(update={"wake_greeting_s": 0.4})


def test_a_wake_word_alone_is_greeted_aloud_and_the_request_after_it_is_taken() -> None:
    # Owner, 2026-12-01: too little was said aloud when Jarvis heard its name.
    agent = Agent()
    speaker = Speaker()
    mic = Mic(WAKE, *[SILENCE] * 7, SPEECH, SPEECH, SPEECH, *[SILENCE] * 5)

    _run(_loop(agent, mic, speaker, cfg=GREETING))

    assert speaker.said[0] in voice.GREETINGS
    assert [text for text, _ in agent.calls] == ["pause the music"]
    # Jarvis's own greeting is drained before the request is heard: once more than a request
    # without one (after the reply, and as the loop goes back to waiting).
    assert mic.drained == 3


def test_a_request_said_straight_after_the_wake_word_gets_no_greeting() -> None:
    agent = Agent()
    speaker = Speaker()

    _run(_loop(agent, Mic(*REQUEST), speaker, cfg=GREETING))

    assert len(agent.calls) == 1
    assert not set(speaker.said) & set(voice.GREETINGS)


def test_a_wake_word_alone_with_nothing_after_the_greeting_takes_no_request() -> None:
    agent = Agent()
    speaker = Speaker()

    _run(_loop(agent, Mic(WAKE, *[SILENCE] * 30), speaker, cfg=GREETING))

    assert agent.calls == []
    assert len(speaker.said) == 1
    assert speaker.said[0] in voice.GREETINGS


@pytest.mark.parametrize("greeting_s", [0.0, 1.0])
def test_the_greeting_is_off_at_0_or_from_the_no_speech_timeout_on(greeting_s: float) -> None:
    speaker = Speaker()
    cfg = CFG.model_copy(update={"wake_greeting_s": greeting_s})

    _run(_loop(Agent(), Mic(WAKE, *[SILENCE] * 30), speaker, cfg=cfg))

    assert speaker.said == []


def test_a_greeting_is_never_the_same_twice_running() -> None:
    speaker = Speaker()

    _run(_loop(Agent(), Mic(*[WAKE, *[SILENCE] * 20] * 4), speaker, cfg=GREETING))

    assert len(speaker.said) == 4
    assert all(a != b for a, b in itertools.pairwise(speaker.said))


def test_the_wake_word_alone_while_jarvis_works_lets_the_work_go_on() -> None:
    # Owner, 2026-12-01: spoken to while working, Jarvis stops to listen and then acts; a wake
    # word with nothing after it no longer throws the request away.
    working, listened = threading.Event(), threading.Event()

    class Model:
        @staticmethod
        def is_loaded() -> bool:
            return True

        @staticmethod
        def chat(
            messages: list[dict[str, Any]], tools: list[dict[str, Any]], **_o: object
        ) -> dict[str, Any]:
            del messages, tools
            working.set()
            assert listened.wait(2)
            return say("The answer.")

    class HoldingSpeaker(Speaker):
        @override
        def resume(self) -> None:
            super().resume()
            listened.set()

    audit = AuditLog(None)
    agent = RealAgent(Model(), Registry([no_action_operation()]), "system", audit, {})
    speaker = HoldingSpeaker()
    mic = Mic(*REQUEST, until(working.is_set), WAKE, *[SILENCE] * 30)

    _run(_loop(agent, mic, speaker))

    assert speaker.said == ["The answer."]
    assert [e["text"] for e in audit.events if e["event"] == "request"] == ["pause the music"]
    assert speaker.hushed == 0


def test_a_wake_word_pc_audio_said_too_is_not_greeted_at_the_microphone() -> None:
    clock = Clock()
    holder: list[VoiceLoop] = []
    speaker = Speaker()

    def pc_heard() -> None:  # the PC-audio watcher heard the same wake word
        holder[0].note_pc_wake(clock.now)

    mic = Mic(pc_heard, WAKE, *[SILENCE] * 30)
    loop = _loop(Agent(), mic, speaker, cfg=GREETING, clock=clock)
    holder.append(loop)

    _run(loop)

    assert speaker.said == []


def test_a_wake_word_said_over_the_greeting_starts_the_request() -> None:
    agent = Agent()
    speaker = Playing()
    mic = Mic(WAKE, *[SILENCE] * 7, until(lambda: speaker.busy), WAKE, *REQUEST[1:])

    _run(_loop(agent, mic, speaker, cfg=GREETING))

    assert speaker.said[0] in voice.GREETINGS
    assert [text for text, _ in agent.calls] == ["pause the music"]


def test_a_request_said_at_the_microphone_is_acknowledged_before_it_is_made_out() -> None:
    # Owner, 2026-12-01: silence after a request made it seem Jarvis had not heard.
    speaker = Speaker()
    played: list[bool] = []

    def transcribe(_samples: NDArray[np.int16]) -> str:
        # The cue plays on its own thread, started before the words are made out.
        until(lambda: speaker.heard_cues == 1)()
        played.append(True)
        return "pause the music"

    _run(_loop(Agent(), Mic(*REQUEST), speaker, transcribe=transcribe))

    assert played == [True]
    assert speaker.heard_cues == 1


def test_a_request_heard_in_pc_audio_gets_the_cues_one_at_the_microphone_gets() -> None:
    # Owner, 2026-12-02: the wake chime and the "taken" cue play for PC audio too (they did not
    # since 2026-11-28).
    speaker = Speaker()
    agent = Agent()

    _run(_loop(agent, Mic(Idle(lambda: bool(agent.calls))), speaker, pc=PcAudio(*REQUEST)))

    assert sorted(speaker.cues) == ["heard", "listening"]


def test_a_wake_word_in_pc_audio_that_takes_nothing_plays_the_dropped_cue() -> None:
    # A bare wake word is greeted; with still nothing said after it, the low note says so.
    speaker = Speaker()
    wait = [SILENCE] * (int(CFG.no_speech_timeout_s / FRAME_S) + 5)

    _run(
        _loop(
            Agent(),
            Mic(Idle(lambda: "dropped" in speaker.cues)),
            speaker,
            pc=PcAudio(WAKE, *wait, *wait),
        )
    )

    assert speaker.cues == ["listening", "dropped"]
    assert speaker.said[0] in voice.GREETINGS


def test_a_wake_word_in_pc_audio_at_the_lock_screen_plays_no_chime() -> None:
    # Review: at the microphone a locked screen takes no wake word, so it chimes for none either.
    speaker = Speaker()
    agent = Agent()
    locked = CFG.model_copy(update={"listen_when_locked": False})

    _run(
        _loop(
            agent,
            Mic(*[SILENCE] * 40),
            speaker,
            pc=PcAudio(*REQUEST),
            cfg=locked,
            locked=lambda: True,
        )
    )

    assert speaker.cues == []
    assert agent.calls == []


def test_a_wake_word_heard_while_every_pc_output_is_listened_to_plays_no_wake_chime() -> None:
    # The monitor of every output would capture the chime itself as the start of the request.
    speaker = Speaker()
    agent = Agent()
    every = CFG.model_copy(update={"pc_audio_apps": []})

    _run(
        _loop(agent, Mic(Idle(lambda: bool(agent.calls))), speaker, pc=PcAudio(*REQUEST), cfg=every)
    )

    assert speaker.cues == ["heard"]


def test_a_wake_word_in_pc_audio_that_takes_nothing_plays_no_note_with_acknowledgements_off() -> (
    None
):
    speaker = Speaker()
    agent = Agent()
    quiet = CFG.model_copy(update={"acknowledge": "off"})
    wait = [SILENCE] * (int(CFG.no_speech_timeout_s / FRAME_S) + 5)

    _run(
        _loop(
            agent,
            Mic(Idle(lambda: len(speaker.said) > 0), *[SILENCE] * 40),
            speaker,
            pc=PcAudio(WAKE, *wait, *wait),
            cfg=quiet,
        )
    )

    assert speaker.cues == ["listening"]


@pytest.mark.parametrize("held_out", ["locked", "dictating", "updating"])
def test_a_wake_word_in_pc_audio_that_takes_nothing_plays_no_cue_where_requests_are_held_out(
    held_out: str,
) -> None:
    # Security review: the low note told a caller at the lock screen that Jarvis knew its name.
    speaker = Speaker()
    wait = [SILENCE] * (int(CFG.no_speech_timeout_s / FRAME_S) + 5)
    pc = PcAudio(WAKE, *wait, *wait)
    cfg = CFG.model_copy(update={"listen_when_locked": False})
    loop = _loop(
        Agent(),
        Mic(until(pc.ended.is_set), *[SILENCE] * 40),
        speaker,
        pc=pc,
        cfg=cfg,
        locked=lambda: held_out == "locked",
        dictating=lambda: held_out == "dictating",
    )

    if held_out == "updating":
        with modes.voice_idle() as idle:
            assert idle
            _run(loop)
    else:
        _run(loop)

    assert speaker.cues == []


def test_pc_audio_plays_no_heard_or_dropped_cue_with_acknowledgements_off() -> None:
    speaker = Speaker()
    agent = Agent()
    quiet = CFG.model_copy(update={"acknowledge": "off"})

    _run(
        _loop(agent, Mic(Idle(lambda: bool(agent.calls))), speaker, pc=PcAudio(*REQUEST), cfg=quiet)
    )

    assert speaker.cues == ["listening"]


def test_the_heard_cue_can_be_turned_off() -> None:
    speaker = Speaker()

    _run(_loop(Agent(), Mic(*REQUEST), speaker, cfg=CFG.model_copy(update={"acknowledge": "off"})))

    assert speaker.heard_cues == 0


def test_speech_in_the_follow_up_window_gets_no_heard_cue() -> None:
    # Review: noise in the window chimed "taken", then was dropped without a word.
    speaker = Speaker()
    agent = Agent()

    _run(_follow_loop(agent, Mic(*REQUEST, *FOLLOW_UP_REQUEST), speaker))

    assert len(agent.calls) == 2
    assert speaker.heard_cues == 1  # the first request only


# Practices audit V-01, V-02 and V-08: a wake word that took nothing is heard as such, slow work
# is named as it starts, a long wait is told more than once, and each spoken request's timing is
# kept as numbers.
NO_GREETING = CFG.model_copy(update={"wake_greeting_s": 0.0})


def test_a_wake_word_with_no_request_plays_the_dropped_cue() -> None:
    speaker = Speaker()

    _run(_loop(Agent(), Mic(WAKE, *[SILENCE] * 30), speaker, cfg=NO_GREETING))

    assert speaker.cues == ["listening", "dropped"]


def test_the_dropped_cue_is_off_with_acknowledgements_off() -> None:
    speaker = Speaker()
    quiet = NO_GREETING.model_copy(update={"acknowledge": "off"})

    _run(_loop(Agent(), Mic(WAKE, *[SILENCE] * 30), speaker, cfg=quiet))

    assert speaker.cues == ["listening"]


def test_a_request_that_is_taken_plays_no_dropped_cue() -> None:
    speaker = Speaker()

    _run(_loop(Agent(), Mic(*REQUEST), speaker))

    assert "dropped" not in speaker.cues


def test_a_slow_operation_is_named_as_it_starts() -> None:
    speaker = Speaker()
    patient = CFG.model_copy(update={"working_line_s": 30.0})

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.recorded is not None
        hooks.recorded({"event": "tool_call", "op": "web_read"})
        hooks.started_slow("web_read")
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=patient))

    assert speaker.said == ["Researching it.", "Done."]


def test_a_research_line_names_the_first_search_of_the_request() -> None:
    speaker = Speaker()
    patient = CFG.model_copy(update={"working_line_s": 30.0})

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.recorded is not None
        hooks.recorded(
            {"event": "tool_call", "op": "web_search", "args": {"query": "kettle descaling"}}
        )
        hooks.recorded(
            {"event": "tool_call", "op": "web_search", "args": {"query": "vinegar ratio"}}
        )
        hooks.recorded({"event": "tool_call", "op": "web_read", "args": {"result": 1}})
        hooks.started_slow("web_read")
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=patient))

    assert speaker.said == ["Researching kettle descaling.", "Done."]


def test_the_progress_lines_leave_long_gaps_between_them() -> None:
    # The owner (2026-12-02): "still thinking", "reading a page", "taking a while" came too close.
    assert voice.PROGRESS_AGAIN_S[0] >= 20
    assert voice.PROGRESS_AGAIN_S[1] >= 40


def test_a_slow_operation_is_not_named_once_words_are_on_their_way() -> None:
    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Let me look.")
        hooks.started_slow("web_search")
        return "Let me look. Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker))

    assert "Searching the web." not in speaker.said


def test_a_slow_operation_of_a_request_heard_in_pc_audio_is_not_named() -> None:
    speaker = Speaker()
    agent = Agent(lambda _t, hooks, _o: (hooks.started_slow("web_search"), "Done.")[1])

    _run(_loop(agent, Mic(Idle(lambda: bool(agent.calls))), speaker, pc=PcAudio(*REQUEST)))

    assert "Searching the web." not in speaker.said


def test_a_long_wait_is_told_three_times_at_most(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_speech, "PROGRESS_AGAIN_S", (0.05, 0.05))
    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.recorded is not None
        hooks.recorded({"event": "model_call"})
        until(lambda: len(speaker.said) == 3)()
        threading.Event().wait(BEYOND_THE_LINE_S)  # time for a fourth, which must not come
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=LONG_WAIT))

    assert speaker.said == [
        "Still thinking.",
        "Still working on it.",
        "This one is taking a while.",
        "Done.",
    ]


def test_a_later_line_names_new_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_speech, "PROGRESS_AGAIN_S", (0.05, 30.0))
    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.recorded is not None
        hooks.recorded({"event": "model_call"})
        until(lambda: len(speaker.said) == 1)()
        hooks.recorded({"event": "tool_call", "op": "weather"})
        until(lambda: len(speaker.said) == 2)()
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=LONG_WAIT))

    assert speaker.said == ["Still thinking.", "Checking the weather.", "Done."]


def test_a_slow_line_puts_the_next_working_line_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_speech, "PROGRESS_AGAIN_S", (30.0, 30.0))
    speaker = Speaker()
    late = CFG.model_copy(update={"working_line_s": 0.3})

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        threading.Event().wait(0.2)
        hooks.started_slow("web_search")
        threading.Event().wait(0.25)  # past when the first timed line was due, not 0.3 s after
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=late))

    assert speaker.said == ["Searching the web.", "Done."]


def test_each_spoken_request_records_its_timing_as_numbers_only() -> None:
    audit = AuditLog(None)
    speaker = Speaker(first_audio=None)

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Done.")
        speaker.first_audio = time.monotonic()
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, audit=audit))

    (timing,) = (event for event in audit.events if event["event"] == "voice_timing")
    fields = {k: v for k, v in timing.items() if k not in {"event", "ts", "request_id"}}
    assert {"capture_s", "stt_s", "agent_s", "spoken_s", "first_words_s", "first_audio_s"} <= set(
        fields
    )
    assert "wake_to_cue_ms" in fields
    assert all(isinstance(value, int | float) for value in fields.values())
    assert 0 <= cast("float", fields["first_words_s"]) <= cast("float", fields["spoken_s"])


def test_a_spoken_request_records_what_its_transcription_and_first_read_had() -> None:
    # #91: enough to tell where a slow request's time went, without its words.
    audit = AuditLog(None)

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.recorded is not None
        hooks.recorded({"event": "model_call", "prompt_tokens": 14000, "reused_tokens": 13960})
        hooks.recorded({"event": "model_call", "prompt_tokens": 14100, "reused_tokens": 0})
        return "Done."

    heard: list[int] = []

    def transcribe(samples: NDArray[np.int16]) -> str:
        heard.append(samples.size)
        return "pause the music"

    _run(
        _loop(
            Agent(reply),
            Mic(*REQUEST),
            Speaker(),
            audit=audit,
            transcribe=transcribe,
            prime=lambda: True,
            speech_model_cached=lambda: True,
        )
    )

    (timing,) = (event for event in audit.events if event["event"] == "voice_timing")
    assert timing["audio_s"] == round(heard[0] / 16000, 2)
    assert timing["stt_runs"] == 1
    assert timing["model_cached"] is True
    assert timing["primed"] is True
    assert timing["first_read_tokens"] == 40  # the first call's, not the second's


def test_a_microphone_wake_word_warms_then_reads_the_request_start_ahead() -> None:
    order: list[str] = []
    agent = Agent()

    def prime() -> bool:
        order.append("prime")
        return True

    _run(
        _loop(
            agent,
            Mic(WAKE, until(lambda: "prime" in order), *REQUEST[1:]),
            Speaker(),
            prewarm=lambda: order.append("prewarm"),
            prime=prime,
        )
    )

    assert order == ["prewarm", "prime"]
    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]


def test_a_wake_word_in_pc_audio_reads_nothing_of_the_owners_conversation_ahead() -> None:
    primed: list[None] = []
    agent = Agent()

    _run(
        _loop(
            agent,
            Mic(Idle(lambda: bool(agent.calls))),
            Speaker(),
            pc=PcAudio(*REQUEST),
            prime=lambda: bool(primed.append(None)),
        )
    )

    assert agent.calls == [("pause the music", Origin.PC_AUDIO)]
    assert primed == []


def test_a_request_whose_read_ahead_read_nothing_new_records_no_primed_field() -> None:
    audit = AuditLog(None)

    _run(_loop(Agent(), Mic(*REQUEST), Speaker(), audit=audit, prime=lambda: None))

    (timing,) = (event for event in audit.events if event["event"] == "voice_timing")
    assert "primed" not in timing
    assert "first_read_tokens" not in timing  # no model call was recorded


def _events_but_moves(audit: AuditLog) -> list[object]:
    """The events other than the loop's moves and the words it says (`voice_state`, `saying`).

    Every request makes those.
    """
    return [e["event"] for e in audit.events if e["event"] not in {"voice_state", "saying"}]


def test_each_move_of_the_loop_is_audited_without_words() -> None:
    """The chat shows the whole spoken process from these, from the wake word back to idle."""
    audit = AuditLog(None)
    before: list[list[object]] = []

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        before.append([e["state"] for e in audit.events if e["event"] == "voice_state"])
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), Speaker(), audit=audit))

    assert before == [["idle", "capture", "transcribe", "think"]]  # idle at start, then the request
    moves = [e for e in audit.events if e["event"] == "voice_state"]
    assert moves[-1]["state"] == "idle"
    assert "speak" in [e["state"] for e in moves]
    assert all(
        set(e) <= {"event", "ts", "state", "origin", "request_id"} for e in moves
    )  # never words
    taken = next(e for e in moves if e["state"] == "transcribe")
    assert taken["origin"] == Origin.OWNER_SPEECH.value


def test_a_wake_word_with_no_request_moves_back_to_idle() -> None:
    audit = AuditLog(None)

    _run(_loop(Agent(), Mic(WAKE, SILENCE), Speaker(), audit=audit))

    moves = [e["state"] for e in audit.events if e["event"] == "voice_state"]
    assert moves[:2] == ["idle", "capture"]  # the loop says it is idle as it starts
    assert moves[-1] == "idle"


def test_the_loop_says_it_is_idle_when_it_starts_and_when_it_ends() -> None:
    """A chat opened over a stale line from an earlier process sees it end at once."""
    audit = AuditLog(None)

    _run(_loop(Agent(), Mic(SILENCE), Speaker(), audit=audit))

    moves = [e["state"] for e in audit.events if e["event"] == "voice_state"]
    assert moves == ["idle", "idle"]


def test_a_request_heard_in_pc_audio_shows_its_wake_word_on_the_working_line() -> None:
    audit = AuditLog(None)
    agent = Agent()

    _run(
        _loop(
            agent,
            Mic(Idle(lambda: bool(agent.calls))),
            Speaker(),
            pc=PcAudio(*REQUEST),
            audit=audit,
        )
    )

    moves = [(e["state"], e.get("origin")) for e in audit.events if e["event"] == "voice_state"]
    woke = moves.index(("capture", "pc_audio"))
    assert ("transcribe", "pc_audio") in moves[woke:]
    assert moves[-1][0] == "idle"


def test_a_request_heard_in_pc_audio_records_no_voice_timing() -> None:
    audit = AuditLog(None)
    agent = Agent()

    _run(
        _loop(
            agent,
            Mic(Idle(lambda: bool(agent.calls))),
            Speaker(),
            pc=PcAudio(*REQUEST),
            audit=audit,
        )
    )

    assert not [event for event in audit.events if event["event"] == "voice_timing"]


def test_a_request_heard_over_held_speech_records_no_earlier_chime() -> None:
    # It gets no listening chime of its own, so the last request's chime time must not count.
    audit = AuditLog(None)
    loop = _loop(Agent(), Mic(), Speaker(), audit=audit)
    loop._cue_at = loop._clock() - 30.0  # an earlier chime

    loop.handle_wake(heard=(np.zeros(16000, dtype=np.int16), 0.5))

    (timing,) = (event for event in audit.events if event["event"] == "voice_timing")
    assert "wake_to_cue_ms" not in timing


# Practices audit V-05: a request is transcribed at its pause, while the end of speech is still
# waited for, and that transcript is used only when nothing more was said.
EARLY = CFG.model_copy(update={"end_silence_s": 0.7})
PAUSE = [SILENCE] * 5  # past `EARLY_AFTER_S`, short of the end of speech
END = [SILENCE] * 10  # past the end of speech


def test_a_capture_tells_each_pause_once_and_never_the_end_itself() -> None:
    told: list[tuple[int, float]] = []
    frames = iter([SPEECH] * 3 + PAUSE + [SPEECH] * 2 + END)

    heard = voice.capture_utterance(
        frames,
        Vad(),
        EARLY,
        on_pause=lambda samples, speech_s: told.append((len(samples), speech_s)),
    )

    first = round(voice.EARLY_AFTER_S / FRAME_S + 0.5)  # the frame the silence reaches it on
    assert heard.reason == voice.END_OF_SPEECH
    assert [n // FRAME for n, _ in told] == [3 + first, 3 + 5 + 2 + first]
    assert [round(s, 2) for _, s in told] == [round(3 * FRAME_S, 2), round(5 * FRAME_S, 2)]


def test_a_capture_tells_no_pause_when_the_silence_ends_the_request_first() -> None:
    told: list[int] = []
    short = CFG.model_copy(update={"end_silence_s": voice.EARLY_AFTER_S})

    voice.capture_utterance(
        iter([SPEECH] * 3 + END), Vad(), short, on_pause=lambda s, _sp: told.append(len(s))
    )

    assert told == []


def test_a_request_transcribed_at_its_pause_is_not_transcribed_again() -> None:
    lengths: list[int] = []
    audit = AuditLog(None)

    def transcribe(samples: NDArray[np.int16]) -> str:
        lengths.append(len(samples))
        return "pause the music"

    agent = Agent()
    mic = Mic(WAKE, *[SPEECH] * 3, *END)

    _run(_loop(agent, mic, Speaker(), cfg=EARLY, transcribe=transcribe, audit=audit))

    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert len(lengths) == 1  # the early transcript was the request's own
    (timing,) = (event for event in audit.events if event["event"] == "voice_timing")
    assert timing["stt_early"] is True


def test_an_early_transcript_is_dropped_when_speech_goes_on_after_its_pause() -> None:
    lengths: list[int] = []
    resumed = threading.Event()
    running = [0, 0]  # now, most at once
    lock = threading.Lock()

    def transcribe(samples: NDArray[np.int16]) -> str:
        with lock:
            lengths.append(len(samples))
            running[0] += 1
            running[1] = max(running)
            first = len(lengths) == 1
        if first:
            resumed.wait(WAIT_S)  # still running when the owner speaks on and pauses again
        with lock:
            running[0] -= 1
        return "pause" if first else "pause the music"

    agent = Agent()
    mic = Mic(WAKE, *[SPEECH] * 3, *PAUSE, *[SPEECH] * 3, *PAUSE, resumed.set, *END)

    _run(_loop(agent, mic, Speaker(), cfg=EARLY, transcribe=transcribe))

    # One transcript for the request: its own, made after the first early run was waited out.
    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert len(lengths) == 2
    assert lengths[1] > lengths[0]
    assert running[1] == 1  # never two transcriptions at once


def test_an_early_run_is_stopped_once_speech_goes_on_so_the_request_never_waits_for_it() -> None:
    # #91: the run made at a pause the owner spoke on after was waited out before the request's
    # own, so a request with a pause in it paid for two transcriptions, one after the other.
    lengths: list[int] = []
    started = threading.Event()

    def transcribe(samples: NDArray[np.int16]) -> str:
        lengths.append(len(samples))
        if len(lengths) == 1:
            started.set()
            audio_stt.run_stoppable(  # a slow Voxtype run, which only a stop ends early
                ["sh", "-c", "sleep 10"], capture_output=True, timeout=30, check=False
            )
            return "pause"
        return "pause the music"

    agent = Agent()
    mic = Mic(WAKE, *[SPEECH] * 3, *PAUSE, until(started.is_set), *[SPEECH] * 3, *END)
    began = time.monotonic()

    _run(_loop(agent, mic, Speaker(), cfg=EARLY, transcribe=transcribe))

    assert time.monotonic() - began < WAIT_S  # not the stopped run's 10 s
    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert len(lengths) == 2
    assert lengths[1] > lengths[0]


def test_an_early_run_ends_as_soon_as_speech_goes_on_after_its_pause() -> None:
    ended = threading.Event()

    def transcribe(_samples: NDArray[np.int16]) -> str:
        try:
            audio_stt.run_stoppable(
                ["sh", "-c", "sleep 10"], capture_output=True, timeout=30, check=False
            )
        finally:
            ended.set()
        return "never taken"

    early = voice.EarlyTranscript(transcribe)
    request = np.concatenate([SPEECH] * 3)
    early.begin(0.0)
    early.pause(request, 0.3)
    told: list[str] = []
    frames = iter([*[SPEECH] * 3, *PAUSE, SPEECH, *END])  # speech goes on after a pause
    voice.capture_utterance(
        frames,
        Vad(),
        EARLY,
        on_pause=lambda _s, _sp: told.append("pause"),
        on_resume=early.resumed,
    )

    assert told == ["pause", "pause"]  # the second, before the end, never reaches `early`
    assert ended.wait(WAIT_S)  # stopped as the speech went on
    assert early.runs == 1


def test_a_request_waits_for_its_early_transcript_still_running_at_the_end() -> None:
    lengths: list[int] = []
    ending = threading.Event()

    def transcribe(samples: NDArray[np.int16]) -> str:
        lengths.append(len(samples))
        ending.wait(WAIT_S)  # still running as the request ends
        return "pause the music"

    agent = Agent()
    mic = Mic(WAKE, *[SPEECH] * 3, *END[:-2], ending.set, *END[-2:])

    _run(_loop(agent, mic, Speaker(), cfg=EARLY, transcribe=transcribe))

    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert len(lengths) == 1


def test_an_early_transcript_after_speech_went_on_is_used_when_nothing_follows_it() -> None:
    lengths: list[int] = []

    def transcribe(samples: NDArray[np.int16]) -> str:
        lengths.append(len(samples))
        return "pause" if len(lengths) == 1 else "pause the music"

    agent = Agent()
    mic = Mic(WAKE, *[SPEECH] * 3, *PAUSE, *[SPEECH] * 3, *END)

    _run(_loop(agent, mic, Speaker(), cfg=EARLY, transcribe=transcribe))

    # The first pause's run finished before the second pause, which got its own: that one is used.
    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert len(lengths) == 2


def test_a_failed_early_transcript_lets_the_request_be_transcribed_on_its_own() -> None:
    calls: list[int] = []

    def transcribe(samples: NDArray[np.int16]) -> str:
        calls.append(len(samples))
        if len(calls) == 1:
            msg = "voxtype failed"
            raise AudioError(msg)
        return "pause the music"

    agent = Agent()
    mic = Mic(WAKE, *[SPEECH] * 3, *END)

    _run(_loop(agent, mic, Speaker(), cfg=EARLY, transcribe=transcribe))

    assert agent.calls == [("pause the music", Origin.OWNER_SPEECH)]
    assert len(calls) == 2


def test_no_early_transcript_when_transcribe_early_is_off() -> None:
    lengths: list[int] = []

    def transcribe(samples: NDArray[np.int16]) -> str:
        lengths.append(len(samples))
        return "pause the music"

    cfg = EARLY.model_copy(update={"transcribe_early": False})
    mic = Mic(WAKE, *[SPEECH] * 3, *END)

    _run(_loop(Agent(), mic, Speaker(), cfg=cfg, transcribe=transcribe))

    ended_on = int(-(-cfg.end_silence_s // FRAME_S))  # the silent frame that ends it
    assert lengths == [(3 + ended_on) * FRAME]  # transcribed once, at its end


def test_an_early_transcript_is_never_used_for_a_pc_audio_request() -> None:
    early = voice.EarlyTranscript(lambda _samples: "from the microphone")
    mic_request = np.concatenate([SPEECH] * 3)
    early.begin(0.0)
    early.pause(mic_request, 0.3)
    early.settle(voice.Utterance(mic_request, voice.END_OF_SPEECH, 0.3))

    assert early.take(np.concatenate([SPEECH] * 3)) is None  # other samples, though equal
    assert early.take(mic_request) is None  # and taken at most once


def test_taking_an_early_transcript_waits_for_it_to_finish() -> None:
    release = threading.Event()

    def transcribe(_samples: NDArray[np.int16]) -> str:
        release.wait(WAIT_S)
        return "pause the music"

    early = voice.EarlyTranscript(transcribe)
    request = np.concatenate([SPEECH] * 3)
    early.begin(0.0)
    early.pause(request, 0.3)
    early.settle(voice.Utterance(request, voice.END_OF_SPEECH, 0.3))
    threading.Timer(0.05, release.set).start()  # still running when it is taken

    assert early.take(request) == "pause the music"


def test_a_pause_after_too_little_speech_for_the_request_is_not_transcribed_early() -> None:
    calls: list[int] = []
    early = voice.EarlyTranscript(lambda samples: str(calls.append(len(samples))))
    request = np.concatenate([SPEECH] * 3)
    early.begin(voice.MIN_FOLLOW_UP_SPEECH_S)
    early.pause(request, voice.MIN_FOLLOW_UP_SPEECH_S - FRAME_S)
    early.settle(voice.Utterance(request, voice.END_OF_SPEECH, 0.2))

    assert early.take(request) is None
    assert calls == []


def test_an_early_run_from_a_dropped_capture_is_never_used_for_the_next_one() -> None:
    release = threading.Event()

    def transcribe(_samples: NDArray[np.int16]) -> str:
        release.wait(WAIT_S)
        return "what the dropped capture said"

    early = voice.EarlyTranscript(transcribe)
    dropped = np.concatenate([SPEECH] * 3)
    early.begin(0.0)
    early.pause(dropped, 0.3)  # still running when that capture is dropped (dictation took it)
    early.settle(voice.Utterance(None, "stream ended"))
    request = np.concatenate([SPEECH] * 3)  # the next request pauses at the same length
    early.begin(0.0)
    early.pause(request, 0.3)  # one is running: not started
    early.settle(voice.Utterance(request, voice.END_OF_SPEECH, 0.3))
    release.set()

    assert early.take(request) is None


@pytest.mark.parametrize("reason", ["length cap", "stream ended"])
def test_an_early_transcript_is_not_used_for_a_request_that_did_not_end_on_silence(
    reason: str,
) -> None:
    early = voice.EarlyTranscript(lambda _samples: "heard only the first part")
    start = np.concatenate([SPEECH] * 3)
    full = np.concatenate([SPEECH] * 6)  # speech went on after the pause and was cut off
    early.begin(0.0)
    early.pause(start, 0.3)
    early.settle(voice.Utterance(full, reason, 0.5))

    assert early.take(full) is None


def test_speech_that_will_be_dropped_from_the_follow_up_window_is_not_transcribed_early() -> None:
    lengths: list[int] = []
    dictating = [False]

    def transcribe(samples: NDArray[np.int16]) -> str:
        lengths.append(len(samples))
        return "pause the music"

    cfg = EARLY.model_copy(update={"follow_up_s": 3.0})
    agent = Agent()
    mic = Mic(
        WAKE,
        *[SPEECH] * 3,
        *END,
        until(lambda: bool(agent.calls)),
        lambda: dictating.__setitem__(0, True),  # the owner starts dictating in the window
        *[SPEECH] * 5,
        *END,
    )

    _run(
        _loop(agent, mic, Speaker(), cfg=cfg, transcribe=transcribe, dictating=lambda: dictating[0])
    )

    assert len(agent.calls) == 1
    assert len(lengths) == 1  # only the first request was transcribed


def test_a_yes_or_no_answer_waits_for_an_early_run_still_going() -> None:
    release = threading.Event()
    done: list[str] = []

    def transcribe(_samples: NDArray[np.int16]) -> str:
        release.wait(WAIT_S)
        done.append("early")
        return "never taken"

    early = voice.EarlyTranscript(transcribe)
    early.begin(0.0)
    early.pause(np.concatenate([SPEECH] * 3), 0.3)
    threading.Timer(0.05, release.set).start()

    early.wait_out()

    assert done == ["early"]


# The failed cue: one low falling pair when a spoken request fails (the model errors, the agent
# raises, the words cannot be made out), only for the owner's own request (#91, V-01).
def _model_error(_text: str, hooks: Hooks, _origin: Origin) -> str:
    assert hooks.recorded is not None
    hooks.recorded({"event": "model_error", "error": "down"})
    return "The model is not answering."


def test_a_request_the_model_fails_plays_the_failed_cue_before_the_apology() -> None:
    speaker = Speaker()

    _run(_loop(Agent(_model_error), Mic(*REQUEST), speaker))

    assert speaker.cues == ["listening", "heard", "failed"]
    assert speaker.said == ["The model is not answering."]


def test_a_request_that_ends_in_an_agent_error_plays_the_failed_cue() -> None:
    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        msg = "boom"
        raise RuntimeError(msg)

    speaker = Speaker()

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker))

    assert speaker.cues == ["listening", "heard", "failed"]
    assert speaker.said == [voice.SORRY_INTERNAL]


def test_a_model_error_then_an_agent_error_plays_the_failed_cue_once() -> None:
    def reply(text: str, hooks: Hooks, origin: Origin) -> str:
        _model_error(text, hooks, origin)
        msg = "boom"
        raise RuntimeError(msg)

    speaker = Speaker()

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker))

    assert speaker.cues.count("failed") == 1


def test_a_request_that_cannot_be_transcribed_plays_the_failed_cue() -> None:
    def fail(_samples: NDArray[np.int16]) -> str:
        msg = "voxtype failed"
        raise AudioError(msg)

    speaker = Speaker()

    _run(_loop(Agent(), Mic(*REQUEST), speaker, transcribe=fail))

    assert speaker.cues == ["listening", "heard", "failed"]
    assert speaker.said == ["I couldn't make that out."]


def _unreached(_samples: NDArray[np.int16]) -> str:
    msg = "the speech server gave no transcript: ConnectError"
    raise SpeechServerError(msg)


def test_a_request_the_speech_server_does_not_hear_is_said_so() -> None:
    speaker = Speaker()
    agent = Agent()

    _run(_loop(agent, Mic(*REQUEST), speaker, transcribe=_unreached))

    assert speaker.cues == ["listening", "heard", "failed"]
    assert speaker.said == [voice.UNHEARD]


def test_a_pause_before_the_end_does_not_ask_a_silent_speech_server_again() -> None:
    # The server had it at the pause, with a second try of its own: another round would only add
    # as much silence again before Jarvis says so.
    sent: list[None] = []

    def transcribe(samples: NDArray[np.int16]) -> str:
        sent.append(None)
        return _unreached(samples)

    speaker = Speaker()

    _run(_loop(Agent(), Mic(WAKE, *[SPEECH] * 3, *END), speaker, cfg=EARLY, transcribe=transcribe))

    assert speaker.said == [voice.UNHEARD]
    assert len(sent) == 1


def test_a_follow_up_the_speech_server_does_not_hear_is_said_so_and_opens_no_other() -> None:
    sent: list[None] = []

    def transcribe(samples: NDArray[np.int16]) -> str:
        sent.append(None)
        return "pause the music" if len(sent) == 1 else _unreached(samples)

    speaker = Speaker()
    mic = Mic(*REQUEST, *FOLLOW_UP_REQUEST, *FOLLOW_UP_REQUEST)

    _run(_loop(Agent(), mic, speaker, cfg=FOLLOW_UP, transcribe=transcribe))

    assert speaker.said[-1] == voice.UNHEARD
    assert speaker.said.count(voice.UNHEARD) == 1
    assert len(sent) == 2  # nothing could hear a third, so no window opened for it


def test_a_pc_audio_request_the_speech_server_does_not_hear_is_said_so() -> None:
    speaker = Speaker()
    agent = Agent()
    pc = PcAudio(WAKE, SPEECH, SPEECH, SPEECH, *[SILENCE] * 16)
    mic = Mic(Idle(pc.ended.is_set), *[SILENCE] * 3)

    _run(_loop(agent, mic, speaker, pc=pc, transcribe=_unreached))

    assert speaker.said == [voice.UNHEARD]
    assert "failed" not in speaker.cues  # the cue is the owner's own requests'
    assert not agent.calls


def test_a_follow_up_that_cannot_be_transcribed_plays_no_failed_cue() -> None:
    heard: list[str] = []

    def transcribe(_samples: NDArray[np.int16]) -> str:
        heard.append("x")
        if len(heard) == 2:  # the follow-up: dropped without a word, as before
            msg = "voxtype failed"
            raise AudioError(msg)
        return "pause the music"

    speaker = Speaker()
    loop = _loop(
        Agent(), Mic(*REQUEST, *FOLLOW_UP_REQUEST), speaker, cfg=FOLLOW_UP, transcribe=transcribe
    )

    _run(loop)

    assert len(heard) == 2
    assert speaker.said == ["Done."]
    assert "failed" not in speaker.cues


def test_a_request_that_succeeds_plays_no_failed_cue() -> None:
    speaker = Speaker()

    _run(_loop(Agent(), Mic(*REQUEST), speaker))

    assert speaker.cues == ["listening", "heard"]


def test_the_failed_cue_is_off_with_acknowledgements_off() -> None:
    speaker = Speaker()
    quiet = CFG.model_copy(update={"acknowledge": "off"})

    _run(_loop(Agent(_model_error), Mic(*REQUEST), speaker, cfg=quiet))

    assert "failed" not in speaker.cues


def test_a_request_heard_in_pc_audio_that_fails_plays_no_failed_cue() -> None:
    speaker = Speaker()
    agent = Agent(_model_error)

    _run(_loop(agent, Mic(Idle(lambda: bool(agent.calls))), speaker, pc=PcAudio(*REQUEST)))

    assert "failed" not in speaker.cues
    assert sorted(speaker.cues) == ["heard", "listening"]


def test_a_pc_request_that_cannot_be_transcribed_plays_no_failed_cue() -> None:
    def fail(_samples: NDArray[np.int16]) -> str:
        msg = "voxtype failed"
        raise AudioError(msg)

    speaker = Speaker()
    done = threading.Event()
    pc = PcAudio(*REQUEST, done.set)

    _run(_loop(Agent(), Mic(Idle(done.is_set)), speaker, pc=pc, transcribe=fail))

    assert "failed" not in speaker.cues


def test_a_scheduled_request_that_fails_plays_no_failed_cue() -> None:
    speaker = Speaker()
    jobs = DueJobs([Due(_job(2, "do", "pause the music"), 1.0)])

    agent = Agent(_model_error)

    _run(_loop(agent, Mic(SILENCE), speaker, due=jobs))

    assert agent.scheduled == [True]  # it ran
    assert speaker.cues == []


def test_a_scheduled_request_that_raises_plays_no_failed_cue() -> None:
    def raises(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        msg = "boom"
        raise RuntimeError(msg)

    speaker = Speaker()
    jobs = DueJobs([Due(_job(2, "do", "pause the music"), 1.0)])

    agent = Agent(raises)

    _run(_loop(agent, Mic(SILENCE), speaker, due=jobs))

    assert agent.scheduled == [True]  # it ran
    assert speaker.cues == []


# The quiet thinking sound (`audio.thinking_sound`, V-02 d): a soft sound that repeats while a
# spoken request works with nothing said yet.
THINKING = CFG.model_copy(update={"thinking_sound": True})
THINKING_BEAT_S = 0.04


@pytest.fixture
def quick_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_speech, "THINKING_FIRST_S", THINKING_BEAT_S)
    monkeypatch.setattr(voice_speech, "THINKING_EVERY_S", THINKING_BEAT_S)


def test_the_thinking_sound_is_off_by_default() -> None:
    assert AudioConfig().thinking_sound is False


@pytest.mark.usefixtures("quick_thinking")
def test_no_thinking_sound_plays_unless_asked_for() -> None:
    speaker = Speaker()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        threading.Event().wait(BEYOND_THE_LINE_S)
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker))

    assert "thinking" not in speaker.cues


@pytest.mark.usefixtures("quick_thinking")
def test_the_thinking_sound_repeats_while_the_request_works() -> None:
    speaker = Speaker()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        until(lambda: speaker.cues.count("thinking") >= 3)()
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=THINKING))

    assert speaker.cues[:2] == ["listening", "heard"]
    assert speaker.cues.count("thinking") >= 3
    assert speaker.said == ["Done."]


@pytest.mark.usefixtures("quick_thinking")
def test_the_thinking_sound_stops_the_moment_words_are_on_their_way() -> None:
    speaker = Speaker()
    at_words: list[int] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        until(lambda: "thinking" in speaker.cues)()
        hooks.speak("Here is the first part.")
        at_words.append(speaker.cues.count("thinking"))
        threading.Event().wait(BEYOND_THE_LINE_S)
        return ""

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=THINKING))

    # A sound already playing as the words began may be the one more; none starts after.
    assert speaker.cues.count("thinking") <= at_words[0] + 1


@pytest.mark.usefixtures("quick_thinking")
def test_the_thinking_sound_waits_while_a_working_line_is_said() -> None:
    speaker = Playing(play_s=0.3)
    lined = CFG.model_copy(update={"working_line_s": 0.1, "thinking_sound": True})
    at_line: list[int] = []

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        until(lambda: bool(speaker.said))()
        at_line.append(speaker.cues.count("thinking"))
        threading.Event().wait(0.2)  # the line is still playing
        at_line.append(speaker.cues.count("thinking"))
        speaker.release.set()
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=lined))

    assert at_line[1] <= at_line[0] + 1  # none started while it played


@pytest.mark.usefixtures("quick_thinking")
def test_the_thinking_sound_plays_with_the_working_line_turned_off() -> None:
    speaker = Speaker()
    off = THINKING.model_copy(update={"working_line_s": 0})

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        until(lambda: "thinking" in speaker.cues)()
        return "Done."

    _run(_loop(Agent(reply), Mic(*REQUEST), speaker, cfg=off))

    assert "thinking" in speaker.cues


@pytest.mark.usefixtures("quick_thinking")
def test_a_request_heard_in_pc_audio_gets_no_thinking_sound() -> None:
    speaker = Speaker()
    agent = Agent()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        threading.Event().wait(BEYOND_THE_LINE_S)
        return ""

    agent.reply = reply
    _run(
        _loop(
            agent,
            Mic(Idle(lambda: bool(agent.calls))),
            speaker,
            pc=PcAudio(*REQUEST),
            cfg=THINKING,
        )
    )

    assert [origin for _, origin in agent.calls] == [Origin.PC_AUDIO]
    assert "thinking" not in speaker.cues


@pytest.mark.usefixtures("quick_thinking")
def test_a_request_that_runs_on_its_own_gets_no_thinking_sound() -> None:
    speaker = Speaker()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        threading.Event().wait(BEYOND_THE_LINE_S)
        return ""

    jobs = DueJobs([Due(_job(2, "do", "pause the music"), 1.0)])

    agent = Agent(reply)

    _run(_loop(agent, Mic(SILENCE), speaker, cfg=THINKING, due=jobs))

    assert agent.scheduled == [True]  # it ran, longer than the sound's first beat
    assert speaker.cues == []


@pytest.mark.usefixtures("quick_thinking")
def test_the_thinking_sound_is_not_played_after_the_owner_hushed_the_request() -> None:
    speaker = Speaker()
    loops: list[VoiceLoop] = []

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        loops[0].hush()
        threading.Event().wait(BEYOND_THE_LINE_S)
        return ""

    loop = _loop(Agent(reply), Mic(*REQUEST), speaker, cfg=THINKING)
    loops.append(loop)
    _run(loop)

    assert "thinking" not in speaker.cues


@pytest.mark.usefixtures("quick_thinking")
def test_the_thinking_sound_ends_with_the_request_and_nothing_runs_idle() -> None:
    speaker = Speaker()

    _run(_loop(Agent(lambda _t, _h, _o: "Done."), Mic(*REQUEST), speaker, cfg=THINKING))

    assert not [t for t in threading.enumerate() if t.name == "jarvis-working-line"]


def test_the_words_said_so_far_are_logged_as_they_are_said_for_the_chat_to_show() -> None:
    """The chat types out what the voice says while it says it, not after it has played."""
    audit = AuditLog(None)

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("One.")
        hooks.speak("Two.")
        hooks.hush()  # the message became a call: what was not heard of it is dropped
        hooks.speak("Three.")
        return ""  # said already

    _run(_loop(Agent(reply), Mic(*REQUEST), Speaker(), audit=audit))

    saying = [e["text"] for e in audit.events if e["event"] == "saying"]
    assert saying == ["One.", "One. Two.", "", "Three."]


def test_each_move_of_the_loop_rings_the_status_bell() -> None:
    rings: list[int] = []
    audit = AuditLog(None)

    with statusbell.BELL.listen(lambda: rings.append(1)):
        _run(_loop(Agent(), Mic(*REQUEST), Speaker(), audit=audit))

    moves = [e for e in audit.events if e["event"] == "voice_state"]
    assert moves
    assert len(rings) == len(moves)
