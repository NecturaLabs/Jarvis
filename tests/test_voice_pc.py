"""The voice loop taking a request from PC audio, with fakes for audio, wake word and VAD."""

import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, override

import numpy as np
import pytest
from waiting import settle, wait_until

from jarvis.audit import AuditLog
from jarvis.config import AudioConfig
from jarvis.policy import Origin
from jarvis_host import voice
from jarvis_host.audio import FRAME, Detection
from jarvis_host.echo import PcEcho
from jarvis_host.mutes import PcMute
from jarvis_host.pc.hearing import PcHearing
from jarvis_host.voice import FRAME_S, PcListener, VoiceLoop
from jarvis_host.voice import request as voice_request
from jarvis_host.voice.constants import State
from jarvis_host.wakeclips import WakeClips

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Sequence
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis.hooks import Hooks

SILENCE = np.zeros(FRAME, dtype=np.int16)
SPEECH = np.ones(FRAME, dtype=np.int16)


@dataclass
class Frames:
    script: list[NDArray[np.int16]]
    forever: bool = False
    drained: int = 0

    def frames(self) -> Generator[NDArray[np.int16]]:
        yield from self.script
        while self.forever:
            threading.Event().wait(0.005)
            yield SILENCE

    def sessions(self) -> Generator[Generator[NDArray[np.int16]]]:
        yield self.frames()

    def drain(self) -> None:
        self.drained += 1


@dataclass
class WakeOnFirstSpeech:
    @staticmethod
    def heard(frame: NDArray[np.int16]) -> bool:
        return bool(frame.any())

    def reset(self) -> None:
        pass


@dataclass
class Vad:
    @staticmethod
    def speech_probability(frame: NDArray[np.int16]) -> float:
        return 1.0 if frame.any() else 0.0

    def reset(self) -> None:
        pass


@dataclass
class NeverWake:
    @staticmethod
    def heard(frame: NDArray[np.int16]) -> bool:
        del frame
        return False

    def reset(self) -> None:
        pass


@dataclass
class Speaker:
    said: list[str] = field(default_factory=list[str])
    busy: bool = False
    interruptible: bool = True

    def say(self, text: str) -> None:
        self.said.append(text)

    def queue(
        self, text: str, *, track_reply: bool = False, after: Callable[[], object] | None = None
    ) -> None:
        del track_reply, after
        self.said.append(text)

    def queue_sound(
        self, pcm: bytes, rate: int, lyrics: Sequence[tuple[float, float, str]] = (), times: int = 1
    ) -> None:
        del pcm, rate, times
        self.said.append(" ".join(text for _start, _end, text in lyrics))

    def wait(self) -> None:
        pass

    def hush(self) -> None:
        pass

    def hold(self) -> None:
        pass

    def resume(self) -> None:
        pass

    @staticmethod
    def take_heard() -> list[str]:
        return []

    chimes: int = 0

    @staticmethod
    def take_first_audio() -> float | None:
        return None

    def chime(self, kind: str = "listening", started: Callable[[], None] | None = None) -> None:
        del started
        if kind == "listening":
            self.chimes += 1


@dataclass
class Agent:
    calls: list[tuple[str, Origin]] = field(default_factory=list[tuple[str, Origin]])
    done: threading.Event = field(default_factory=threading.Event)
    captured_at: float | None = None

    def handle(
        self,
        text: str,
        hooks: Hooks,
        origin: Origin = Origin.OWNER_SPEECH,
        *,
        steered_by: Collection[str] = (),
        scheduled: bool = False,
    ) -> str:
        assert not steered_by  # a request heard now carries nothing from before
        assert not scheduled
        self.calls.append((text, origin))
        self.captured_at = hooks.pc_audio_at
        self.done.set()
        if hooks.speak is not None:
            hooks.speak("Skipped it.")
        return "Skipped it."


def test_wake_word_in_pc_audio_hands_the_request_over_as_pc_audio() -> None:
    agent = Agent()
    speaker = Speaker()
    pc_frames = Frames([SILENCE, SPEECH, SPEECH, SPEECH, *[SILENCE] * 20], forever=True)
    loop = VoiceLoop(
        agent,
        Frames([], forever=True),
        NeverWake(),
        Vad(),
        speaker,
        AudioConfig(end_silence_s=0.3),
        lambda _samples: "skip this song",
        pc=PcListener(pc_frames, WakeOnFirstSpeech(), Vad()),
        clock=lambda: 100.0,
    )
    stop = threading.Event()
    runner = threading.Thread(target=loop.run, args=(stop.is_set,), daemon=True)
    runner.start()

    assert agent.done.wait(5)
    stop.set()
    runner.join(5)

    assert agent.calls == [("skip this song", Origin.PC_AUDIO)]
    assert agent.captured_at == pytest.approx(100.0)
    # A wake word with its request is answered with no canned acknowledgement (owner,
    # 2026-11-28), and the wake chime plays as at the microphone (owner, 2026-12-02).
    assert speaker.said == ["Skipped it."]
    assert speaker.chimes == 1


def test_a_bare_wake_word_in_pc_audio_is_answered_aloud_and_the_request_after_it_is_taken() -> None:
    # "Hey Jarvis", a pause, then the request: before, the pause dropped it without a word.
    agent = Agent()
    speaker = Speaker()
    wait = [SILENCE] * (int(0.3 / FRAME_S) + 1)  # just past the no-speech timeout below
    script = [SILENCE, SPEECH, *wait, SPEECH, SPEECH, SPEECH, *[SILENCE] * 20]
    pc_frames = Frames(script, forever=True)
    loop = VoiceLoop(
        agent,
        Frames([], forever=True),
        NeverWake(),
        Vad(),
        speaker,
        AudioConfig(end_silence_s=0.3, no_speech_timeout_s=0.3),
        lambda _samples: "skip this song",
        pc=PcListener(pc_frames, WakeOnce(), Vad()),
    )
    stop = threading.Event()
    runner = threading.Thread(target=loop.run, args=(stop.is_set,), daemon=True)
    runner.start()

    assert agent.done.wait(5)
    stop.set()
    runner.join(5)

    assert agent.calls == [("skip this song", Origin.PC_AUDIO)]
    (greeting, *rest) = speaker.said
    assert greeting in voice.GREETINGS
    assert rest == ["Skipped it."]


@dataclass
class WakeOnce:
    fired: bool = False

    def heard(self, frame: NDArray[np.int16]) -> bool:
        if self.fired or not frame.any():
            return False
        self.fired = True
        return True

    def reset(self) -> None:
        pass


@dataclass
class GatedFrames(Frames):
    """Frames that set `past` once the script has played out."""

    past: threading.Event = field(default_factory=threading.Event)

    @override
    def frames(self) -> Generator[NDArray[np.int16]]:
        for number, frame in enumerate(super().frames()):
            if number > len(self.script):
                self.past.set()
            yield frame


@dataclass
class SlowGreeting(Speaker):
    """A greeting that plays until PC audio has gone on past a second wake word."""

    played: threading.Event = field(default_factory=threading.Event)

    @override
    def wait(self) -> None:
        self.played.wait(5)


def test_a_wake_word_pc_audio_holds_while_its_greeting_waits_is_noted() -> None:
    # A second wake in PC audio while a lone one waits for its greeting is PC audio's too: a
    # microphone wake at that moment is its echo, not the owner. With no apps named, what the
    # wait reads is not kept for the request, so it was never checked for the wake word.
    speaker = SlowGreeting()
    wait = [SILENCE] * (int(0.3 / FRAME_S) + 1)  # just past the no-speech timeout below
    script = [SILENCE, SPEECH, *wait, *[SILENCE] * 5, SPEECH, SILENCE]
    feed = GatedFrames(script, forever=True, past=speaker.played)

    noted: list[float] = []
    clock = iter(range(1000))
    loop = VoiceLoop(
        Agent(),
        Frames([], forever=True),
        NeverWake(),
        Vad(),
        speaker,
        AudioConfig(end_silence_s=0.3, no_speech_timeout_s=0.3),
        lambda _samples: "",
        pc=PcListener(feed, WakeOnFirstSpeech(), Vad()),
        clock=lambda: float(next(clock)),
    )

    def note(wake_at: float) -> None:
        noted.append(wake_at)

    loop.note_pc_wake = note  # what a microphone wake is checked against
    stop = threading.Event()
    runner = threading.Thread(target=loop.run, args=(stop.is_set,), daemon=True)
    runner.start()

    assert speaker.played.wait(5)
    stop.set()
    runner.join(5)

    assert len(noted) == 2  # the lone wake word, then the one heard while its greeting waited


# The echo check (#86): a microphone request that the speakers played is PC audio.


@dataclass
class Heard:
    """An agent that keeps what PC audio did around each request it is given."""

    calls: list[tuple[Origin, bool | None, str, float | None]] = field(
        default_factory=list[tuple[Origin, bool | None, str, float | None]]
    )
    done: threading.Event = field(default_factory=threading.Event)
    kept: Callable[[], int] = lambda: 0  # how many PC-audio snapshots the loop still holds
    kept_then: list[int] = field(default_factory=list[int])

    def handle(
        self,
        text: str,
        hooks: Hooks,
        origin: Origin = Origin.OWNER_SPEECH,
        *,
        steered_by: Collection[str] = (),
        scheduled: bool = False,
    ) -> str:
        del text, steered_by, scheduled
        self.calls.append((origin, hooks.pc_overlap, hooks.pc_echo, hooks.pc_wake_gap_s))
        self.kept_then.append(self.kept())
        self.done.set()
        return "Done."


@dataclass
class Played:
    """PC audio that plays `script` once, then holds its stream open, silent, until `stop`."""

    script: list[NDArray[np.int16]]
    stop: threading.Event = field(default_factory=threading.Event)
    ended: threading.Event = field(default_factory=threading.Event)

    def _session(self) -> Generator[NDArray[np.int16]]:
        yield from self.script
        self.ended.set()
        while not self.stop.wait(0.005):
            pass

    def sessions(self) -> Generator[Generator[NDArray[np.int16]]]:
        yield self._session()

    def drain(self) -> None:
        pass


@dataclass
class PlayedThenGone(Played):
    """PC audio that plays `script` once and ends its stream with it (a clip, a call hung up)."""

    @override
    def _session(self) -> Generator[NDArray[np.int16]]:
        yield from self.script
        self.ended.set()


WAKE_MARK = np.full(FRAME, 2, dtype=np.int16)


@dataclass
class WakeOnMark:
    @staticmethod
    def heard(frame: NDArray[np.int16]) -> bool:
        return bool(frame[0] == WAKE_MARK[0] and (frame == WAKE_MARK[0]).all())

    def reset(self) -> None:
        pass


@dataclass
class MicAfter:
    """A microphone that says `script` once `played` has played, then hears silence."""

    played: Played
    script: list[NDArray[np.int16]]

    def frames(self) -> Generator[NDArray[np.int16]]:
        assert self.played.ended.wait(5)
        yield from self.script
        self.script = []
        while True:
            threading.Event().wait(0.005)
            yield SILENCE

    def drain(self) -> None:
        pass


def _frames(sound: NDArray[np.float64]) -> list[NDArray[np.int16]]:
    whole = np.zeros(-(-sound.size // FRAME) * FRAME)
    whole[: sound.size] = sound
    return list(np.clip(whole, -32768, 32767).astype(np.int16).reshape(-1, FRAME))


def _speech(seconds: float, seed: int) -> NDArray[np.float64]:
    """Syllables of harmonics with a moving pitch and short gaps (see tests/test_echo.py)."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(seconds * 16000))
    at = 0
    while at < out.size:
        length = min(int(rng.uniform(0.12, 0.35) * 16000), out.size - at)
        t = np.arange(length)
        phase = 2 * np.pi * np.cumsum(np.full(length, rng.uniform(90, 240))) / 16000
        syllable = sum(np.sin(k * phase) / k for k in range(1, 20))
        out[at : at + length] = syllable * np.sin(np.pi * t / max(1, length))
        at += length + int(rng.uniform(0.03, 0.15) * 16000)
    return out * 6000 / np.sqrt(np.mean(out**2))


@dataclass
class WakeOnMarkKept(WakeOnMark):
    """The marked wake word, keeping its audio for a wake clip."""

    @staticmethod
    def keep_audio(on_peak: Callable[[str, float], None] | None = None) -> None:
        del on_peak

    @staticmethod
    def take_detection() -> Detection:
        return Detection("test", 0.9, 0.5, [WAKE_MARK])

    def forget_audio(self) -> None:
        pass


def _mic_request(
    pc_sound: NDArray[np.float64],
    said: NDArray[np.float64],
    *,
    wake: WakeOnMark | None = None,
    clips: WakeClips | None = None,
    stream: type[Played] | None = None,
    muted_after_playing: bool = False,
) -> tuple[Heard, VoiceLoop]:
    """Play `pc_sound` in PC audio, then have the microphone hear the wake word and `said`."""
    played = (Played if stream is None else stream)(_frames(pc_sound))
    heard = said + np.random.default_rng(5).normal(size=said.size) * 40  # never digital silence
    mic = MicAfter(played, [WAKE_MARK, *_frames(heard), *[SILENCE] * 8])
    agent = Heard()
    loop = VoiceLoop(
        agent,
        mic,
        WakeOnMark() if wake is None else wake,
        Vad(),
        Speaker(),
        AudioConfig(end_silence_s=0.3, follow_up_s=0, max_utterance_s=15),
        lambda _samples: "close the game",
        pc=PcListener(played, NeverWake(), Vad()),
        clock=lambda: 100.0,
        clips=clips,
        pc_mute=MutedOncePlayed(played) if muted_after_playing else None,
    )
    agent.kept = lambda: 0 if loop.pc_echo is None else loop.pc_echo.copies
    runner = threading.Thread(target=loop.run, args=(played.stop.is_set,), daemon=True)
    runner.start()
    try:
        assert agent.done.wait(10)
    finally:
        played.stop.set()
        runner.join(5)
    return agent, loop


PC_SPEECH = _speech(8, seed=1)


def test_a_microphone_request_the_speakers_played_is_taken_as_pc_audio() -> None:
    echo = np.convolve(PC_SPEECH[-4 * 16000 :], np.ones(4) / 4)[: 4 * 16000] * 0.1
    echo = np.concatenate((np.zeros(640), echo))  # 40 ms through the room

    agent, _ = _mic_request(PC_SPEECH, echo)

    assert agent.calls == [(Origin.PC_AUDIO, True, "echo", None)]


class MutedOncePlayed(PcMute):
    """PC audio's mute, turned on by the owner once PC audio has played its script."""

    def __init__(self, played: Played) -> None:
        super().__init__(clock=lambda: 100.0)
        self._played = played

    @property
    @override
    def on(self) -> bool:
        return self._played.ended.is_set()

    @override
    def heard_since(self, moment: float | None) -> bool:
        return not self.on and super().heard_since(moment)


def test_a_request_just_after_pc_audio_played_is_the_owners_unmarked_once_muted() -> None:
    # ADR 0056: muted counts as not listened to, the seconds before the mute included.
    agent, _ = _mic_request(PC_SPEECH, _speech(3, seed=9), muted_after_playing=True)

    assert agent.calls == [(Origin.OWNER_SPEECH, None, "muted", None)]


def test_the_owners_own_request_while_pc_audio_plays_stays_theirs_and_is_marked() -> None:
    agent, _ = _mic_request(PC_SPEECH, _speech(3, seed=9))

    assert agent.calls == [(Origin.OWNER_SPEECH, True, "none", None)]


def test_a_microphone_request_after_silent_pc_audio_is_not_marked() -> None:
    agent, _ = _mic_request(np.zeros(8 * 16000), _speech(3, seed=9))

    assert agent.calls == [(Origin.OWNER_SPEECH, False, "none", None)]


def test_a_failed_echo_check_keeps_the_request_as_heard_and_says_it_did_not_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_args: object) -> object:
        msg = "no FFT today"
        raise RuntimeError(msg)

    monkeypatch.setattr(voice_request, "echo_of", broken)
    echo = np.convolve(PC_SPEECH[-4 * 16000 :], np.ones(4) / 4)[: 4 * 16000] * 0.1

    agent, _ = _mic_request(PC_SPEECH, echo)

    assert agent.calls == [(Origin.OWNER_SPEECH, True, "not_run", None)]


def test_a_request_the_speakers_played_is_caught_when_the_stream_ended_first() -> None:
    # The caller's last words end the stream; the microphone's capture of them ends later (#86).
    echo = np.convolve(PC_SPEECH[-4 * 16000 :], np.ones(4) / 4)[: 4 * 16000] * 0.1
    echo = np.concatenate((np.zeros(640), echo))

    agent, _ = _mic_request(PC_SPEECH, echo, stream=PlayedThenGone)

    assert agent.calls == [(Origin.PC_AUDIO, True, "echo", None)]


def test_a_failed_echo_check_marks_the_request_as_beside_pc_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A check that did not run cannot clear the request: it is held as PC audio's neighbour.
    def broken(*_args: object) -> object:
        msg = "no FFT today"
        raise RuntimeError(msg)

    monkeypatch.setattr(voice_request, "echo_of", broken)

    agent, _ = _mic_request(np.zeros(8 * 16000), _speech(3, seed=9))

    assert agent.calls == [(Origin.OWNER_SPEECH, True, "not_run", None)]


def test_the_microphone_loop_lets_others_audio_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without it the ring would outlive its stream for good (`PcEcho.expire`, ADR 0015).
    calls: list[bool] = []
    expire = PcEcho.expire

    def counted(self: PcEcho) -> None:
        calls.append(True)
        expire(self)

    monkeypatch.setattr(PcEcho, "expire", counted)

    _mic_request(PC_SPEECH, _speech(3, seed=9))

    assert len(calls) > 1  # each idle microphone frame, not only the request's capture


def test_the_pc_audio_kept_for_a_request_is_dropped_once_checked() -> None:
    # Other people's words are held no longer than the request needs them (ADR 0015); the ring
    # itself goes `RING_S` after the stream ends (tests/test_echo.py).
    agent, loop = _mic_request(PC_SPEECH, _speech(3, seed=9))

    assert agent.kept_then == [0]  # the request's snapshot went with its check
    assert loop.pc_echo is not None
    assert loop.pc_echo.copies == 0


@pytest.mark.parametrize("echo", [True, False])
def test_the_wake_clip_of_a_request_the_speakers_played_is_not_kept(
    echo: bool, tmp_path: Path
) -> None:
    # As for a wake PC audio heard too (ADR 0038): the clip would hold the caller's voice.
    played = np.convolve(PC_SPEECH[-4 * 16000 :], np.ones(4) / 4)[: 4 * 16000] * 0.1
    said = np.concatenate((np.zeros(640), played)) if echo else _speech(3, seed=9)
    clips = WakeClips(tmp_path, settle_s=0)

    agent, _ = _mic_request(PC_SPEECH, said, wake=WakeOnMarkKept(), clips=clips)
    clips.close()

    assert agent.calls[0][0] is (Origin.PC_AUDIO if echo else Origin.OWNER_SPEECH)
    assert bool(list(tmp_path.glob("*.wav"))) is not echo


@dataclass
class Streaming:
    """PC audio that plays `script`, then silence every few milliseconds, until `stop`."""

    script: list[NDArray[np.int16]]
    stop: threading.Event = field(default_factory=threading.Event)

    def _session(self) -> Generator[NDArray[np.int16]]:
        yield from self.script
        while not self.stop.wait(0.005):
            yield SILENCE

    def sessions(self) -> Generator[Generator[NDArray[np.int16]]]:
        yield self._session()

    def drain(self) -> None:
        pass


def test_detaching_the_pc_input_clears_audio_and_leaves_the_microphone_loop_running() -> None:
    stop = threading.Event()
    audio = Streaming(_frames(PC_SPEECH))
    hearing = PcHearing(10.0)
    pc_mute = PcMute(enabled=False)
    loop = VoiceLoop(
        Heard(),
        Frames([], forever=True),
        WakeOnMark(),
        Vad(),
        Speaker(),
        AudioConfig(),
        lambda _samples: "",
        pc_mute=pc_mute,
        live_pc=True,
    )
    runner = threading.Thread(target=loop.run, args=(stop.is_set,), daemon=True)
    runner.start()
    try:
        loop.set_pc_listener(PcListener(audio, NeverWake(), Vad(), hearing))
        assert wait_until(lambda: bool(hearing.recall(10)))
        echo = loop.pc_echo
        assert echo is not None
        loop.set_pc_listener(None)
        assert not hearing.recall(10)
        assert not echo.snapshot().size
        assert runner.is_alive()
        assert not pc_mute.heard_since(None)
    finally:
        stop.set()
        audio.stop.set()
        loop.set_pc_listener(None)
        runner.join(5)


def test_a_pause_drops_the_pc_audio_kept_for_the_echo_check_at_once() -> None:
    # Not when the paused stream's reader is next replaced, after the pause (ADR 0015).
    pause = threading.Event()
    audio = Streaming(_frames(PC_SPEECH))
    loop = VoiceLoop(
        Heard(),
        Frames([], forever=True),
        WakeOnMark(),
        Vad(),
        Speaker(),
        AudioConfig(),
        lambda _samples: "",
        pc=PcListener(audio, NeverWake(), Vad()),
        paused=pause.is_set,
        clock=lambda: 100.0,
    )
    echo = loop.pc_echo
    assert echo is not None
    runner = threading.Thread(target=loop.run, args=(audio.stop.is_set,), daemon=True)
    runner.start()
    try:
        assert wait_until(lambda: echo.snapshot().size > 0), "PC audio never reached the echo ring"
        echo.keep_for(np.ones(8, dtype=np.int16))  # a capture not checked yet

        pause.set()

        assert wait_until(lambda: echo.snapshot().size == 0 and echo.copies == 0), "kept PC audio"
    finally:
        audio.stop.set()
        runner.join(5)


@dataclass
class PausesOnFeed:
    """A listen's frame store that pauses Jarvis as it takes its `n`th frame."""

    pause: threading.Event
    n: int
    wants: bool = True
    fed: int = 0
    closed: threading.Event = field(default_factory=threading.Event)
    kept: Callable[[], int] = lambda: 0
    kept_at_pause: int = 0

    def feed(self, frame: NDArray[np.int16]) -> None:
        del frame
        self.fed += 1
        if self.fed == self.n:
            self.kept_at_pause = self.kept()
            self.pause.set()

    def forget(self) -> None:
        pass

    def forget_recall(self) -> None:
        self.closed.set()


def test_a_pause_that_comes_as_a_frame_is_read_drops_the_pc_audio_kept_at_once() -> None:
    """The pause lands between the frame being kept and the watcher's own check of it."""
    pause = threading.Event()
    hearing = PausesOnFeed(pause, n=5)
    audio = Streaming(_frames(PC_SPEECH))
    loop = VoiceLoop(
        Heard(),
        Frames([], forever=True),
        WakeOnMark(),
        Vad(),
        Speaker(),
        AudioConfig(),
        lambda _samples: "",
        pc=PcListener(audio, NeverWake(), Vad(), hearing),
        paused=pause.is_set,
        clock=lambda: 100.0,
    )
    echo = loop.pc_echo
    assert echo is not None
    hearing.kept = lambda: echo.snapshot().size
    runner = threading.Thread(target=loop.run, args=(audio.stop.is_set,), daemon=True)
    runner.start()
    try:
        assert hearing.closed.wait(5), "the PC stream was never closed by the pause"
        assert hearing.kept_at_pause > 0, "the ring kept nothing before the pause"

        assert wait_until(lambda: echo.snapshot().size == 0 and echo.copies == 0, 2), (
            "kept PC audio"
        )
    finally:
        audio.stop.set()
        runner.join(5)


# One utterance both the microphone and a named app's PC audio heard is answered once (#115).


@dataclass
class Scripted:
    """A stream that plays frames, runs callables between them, then holds silent until `stop`."""

    steps: list[NDArray[np.int16] | Callable[[], object] | Iterator[NDArray[np.int16]]]
    stop: threading.Event = field(default_factory=threading.Event)

    _script: Generator[NDArray[np.int16]] = field(init=False)

    def __post_init__(self) -> None:
        self._script = self._play()

    def _play(self) -> Generator[NDArray[np.int16]]:
        for step in self.steps:
            if isinstance(step, np.ndarray):
                yield step
            elif isinstance(step, Iterator):
                for frame in step:
                    if self.stop.is_set():
                        return
                    yield frame
            else:
                step()
        while not self.stop.wait(0.005):
            yield SILENCE

    def sessions(self) -> Generator[Generator[NDArray[np.int16]]]:
        yield self._script

    def frames(self) -> Generator[NDArray[np.int16]]:
        # A plain loop: closing one reader must not end the stream the next one carries on.
        for frame in self._script:  # ruff: ignore[yield-in-for-loop] - `yield from` would end it
            yield frame

    def drain(self) -> None:
        pass


@dataclass
class Moving:
    now: float = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> Callable[[], None]:
        def step() -> None:
            self.now += seconds

        return step


def _gate(condition: Callable[[], bool]) -> Callable[[], None]:
    """A script step that waits for `condition`, failing the test when it never comes."""

    def wait() -> None:
        assert wait_until(condition, 5), "a scripted condition never came true"

    return wait


def _silence_heard(idle: Callable[[], bool], frames: int) -> Iterator[NDArray[np.int16]]:
    """Silence until `frames` of it were read while `idle()`.

    The microphone is read during an answer too, so a fixed number of frames can be gone before
    the loop is idle again.
    """
    while frames:
        if idle():
            frames -= 1
        else:
            settle(0.005)
        yield SILENCE


@dataclass
class Overlap:
    """What one scripted call over PC audio made of the loop."""

    calls: list[tuple[str, Origin]]
    events: list[dict[str, object]]


def _both_heard(  # ruff: ignore[too-many-locals] - one scenario's script, in order
    mic_said: NDArray[np.float64],
    *,
    second_pc_wake: bool = False,
    gap_s: float = 3.0,
    pc_ends_first: bool = True,
) -> Overlap:
    """A caller's request in a named app's PC audio, and the microphone's request `gap_s` later.

    PC audio's wake word starts the capture (the caller's request, `PC_SPEECH`'s first 4 s);
    `gap_s` on, the microphone hears `mic_said` after its own wake word, the caller's speakers
    playing it or not. With `second_pc_wake` PC audio holds a second wake word while the microphone
    captures, so its request is PC audio by the wake word too. With `pc_ends_first` the capture is
    queued before the microphone's request is transcribed, otherwise it is still going.
    """
    said = _frames(PC_SPEECH[: 4 * 16000])
    half = len(said) // 2
    clock = Moving()
    woke, mic_woke, played, ended, finished = (threading.Event() for _ in range(5))
    transcribed = threading.Event()
    audit = AuditLog(None)
    agent = Agent()
    release = _gate((lambda: True) if pc_ends_first else transcribed.is_set)
    pc = Scripted(
        [
            WAKE_MARK,
            *said[:half],
            woke.set,
            _gate(mic_woke.is_set),
            *([WAKE_MARK] if second_pc_wake else []),
            *said[half:],
            played.set,
            release,
            *[SILENCE] * 16,
            ended.set,
        ]
    )
    heard = mic_said + np.random.default_rng(5).normal(size=mic_said.size) * 40
    mic = Scripted(
        [
            _gate(woke.is_set),
            clock.advance(gap_s),
            WAKE_MARK,
            mic_woke.set,
            *_frames(heard),
            _gate(played.is_set),
            *([_gate(ended.is_set)] if pc_ends_first else []),
            *[SILENCE] * 16,
            _gate(ended.is_set),
            # The loop serves a queued PC request on the first frame it is idle.
            _silence_heard(lambda: loop.state is State.IDLE, 4),
            finished.set,
        ]
    )

    def transcribe(_samples: NDArray[np.int16]) -> str:
        transcribed.set()
        return "close the game"

    loop = VoiceLoop(
        agent,
        mic,
        WakeOnMark(),
        Vad(),
        Speaker(),
        AudioConfig(end_silence_s=0.3, follow_up_s=0, max_utterance_s=15),
        transcribe,
        pc=PcListener(pc, WakeOnMark(), Vad()),
        clock=clock,
        audit=audit,
    )
    runner = threading.Thread(target=loop.run, args=(pc.stop.is_set,), daemon=True)
    runner.start()
    try:
        assert finished.wait(10), "the script never finished"
    finally:
        pc.stop.set()
        mic.stop.set()
        runner.join(5)
    return Overlap(agent.calls, audit.events)


@pytest.mark.parametrize("pc_ends_first", [True, False])
@pytest.mark.parametrize("second_pc_wake", [False, True])
def test_a_microphone_copy_of_a_pc_capture_is_dropped_and_the_capture_answered(
    pc_ends_first: bool, second_pc_wake: bool
) -> None:
    """The speakers play a caller's request; the microphone hears it as PC audio, so does the PC."""
    played = np.concatenate(
        (np.zeros(640), np.convolve(PC_SPEECH[: 4 * 16000], np.ones(4) / 4) * 0.1)
    )

    result = _both_heard(played, second_pc_wake=second_pc_wake, pc_ends_first=pc_ends_first)

    assert result.calls == [("close the game", Origin.PC_AUDIO)]
    (dropped,) = (e for e in result.events if e["event"] == "pc_duplicate_dropped")
    assert set(dropped) == {"ts", "event", "request_id", "overlap_s", "peak", "share", "lag_s"}


def test_a_microphone_request_that_is_not_the_captures_words_is_answered_too() -> None:
    """The owner talks over the call while PC audio's wake word is heard again (decision 3)."""
    result = _both_heard(_speech(4, seed=9), second_pc_wake=True)

    assert result.calls == [
        ("close the game", Origin.PC_AUDIO),
        ("close the game", Origin.PC_AUDIO),
    ]
    assert not [e for e in result.events if e["event"] == "pc_duplicate_dropped"]


def test_the_owners_own_request_over_a_call_is_answered_with_the_capture() -> None:
    result = _both_heard(_speech(4, seed=9))

    assert result.calls == [
        ("close the game", Origin.OWNER_SPEECH),
        ("close the game", Origin.PC_AUDIO),
    ]
    assert not [e for e in result.events if e["event"] == "pc_duplicate_dropped"]


def test_the_same_words_after_the_capture_ended_are_answered_too() -> None:
    """The sound matches, but the requests' spans do not overlap: no link by sound alone."""
    played = np.concatenate(
        (np.zeros(640), np.convolve(PC_SPEECH[: 4 * 16000], np.ones(4) / 4) * 0.1)
    )

    result = _both_heard(played, second_pc_wake=True, gap_s=30.0)

    assert result.calls == [
        ("close the game", Origin.PC_AUDIO),
        ("close the game", Origin.PC_AUDIO),
    ]
    assert not [e for e in result.events if e["event"] == "pc_duplicate_dropped"]
