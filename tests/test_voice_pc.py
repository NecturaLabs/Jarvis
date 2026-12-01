"""The voice loop taking a request from PC audio, with fakes for audio, wake word and VAD."""

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, override

import numpy as np
import pytest

from jarvis import voice
from jarvis.audio import FRAME
from jarvis.config import AudioConfig
from jarvis.policy import Origin
from jarvis.voice import FRAME_S, PcListener, VoiceLoop

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Sequence

    from numpy.typing import NDArray

    from jarvis.agent import Hooks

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

    def queue(self, text: str, *, track_reply: bool = False) -> None:
        del track_reply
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
    # The owner's choice (2026-11-28): a wake word with its request is simply answered, with
    # no chime and no canned acknowledgement.
    assert speaker.said == ["Skipped it."]
    assert speaker.chimes == 0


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
