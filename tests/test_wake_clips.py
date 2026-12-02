"""Wake clips (`audio.keep_wake_clips`, ADR 0038): the audio of a microphone wake and how it ended.

The voice loop runs with LiveKit's detector class over a fake model, so a clip holds what the real
`WakeWord` scored. Clips are written once their wake ended and `close` writes what is held, so a
long `settle_s` keeps each test's writes until then.
"""

import contextlib
import json
import logging
import stat
import threading
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast, override

import numpy as np
import pytest
from test_voice import (
    CFG,
    SILENCE,
    SPEECH,
    WAIT_S,
    WAKE,
    Agent,
    Clock,
    Idle,
    Mic,
    PcAudio,
    Playing,
    Speaker,
    Vad,
    until,
)

from jarvis import audio, modes, paths, wakeclips
from jarvis.audio import FRAME, RATE, AudioError, Detection, FallbackWake, MicPausedError, WakeWord
from jarvis.confirmkey import ConfirmKey
from jarvis.policy import Origin
from jarvis.voice import FRAME_S, PcListener, State, VoiceLoop
from jarvis.wakeclips import AFTER_FRAMES, KEPT, MAX_PENDING, WakeClips

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    import onnxruntime as ort
    from numpy.typing import NDArray

    from jarvis.agent import Hooks
    from jarvis.audio import AzureWake
    from jarvis.config import AudioConfig

# A request that ends on 0.7 s of silence, the default, so a second of microphone follows the wake.
END = CFG.model_copy(update={"end_silence_s": 0.7})
ASKED = [WAKE, *[SPEECH] * 4, *[SILENCE] * 9]
ALONE = [WAKE, *[SILENCE] * 20]
FOLLOW = END.model_copy(update={"follow_up_s": 1.0})
# The follow-up window of a script that waits inside the microphone (`until`) for PC audio, with
# barge-in off: with it on, the wake watcher reads the microphone while the reply is made, and a
# reply slower than a frame has the watcher run that wait, which the voice loop then waits on.
WINDOW = FOLLOW.model_copy(update={"barge_in": False})
# How long a reply takes: at once, and slower than a frame, as on a machine under load.
REPLY_TIMES = [0.0, 3 * FRAME_S]
REPLY_IDS = ["reply at once", "reply slower than a frame"]


class Ticking(Clock):
    """A clock that moves on at each reading, as the boot clock does: two wakes differ in time."""

    @override
    def __call__(self) -> float:
        self.now += 0.001
        return self.now


class Model:
    """Stands in for LiveKit's model: a frame of `WAKE` scores 0.9."""

    def __init__(self, *, sess_options: ort.SessionOptions) -> None:
        super().__init__()
        del sess_options

    @staticmethod
    def load_model(path: Path) -> None:
        del path

    @staticmethod
    def predict(frame: NDArray[np.int16]) -> dict[str, float]:
        return {"hey_jarvis": 0.9 if frame[0] == WAKE[0] else 0.0}

    def reset(self) -> None:
        pass


@pytest.fixture
def detector(monkeypatch: pytest.MonkeyPatch) -> Callable[[], WakeWord]:
    monkeypatch.setattr("livekit.wakeword.WakeWordModel", Model)
    return lambda: WakeWord([Path("hey_jarvis.onnx")], 0.5, over_speech=0.4)


class Clips(WakeClips):
    """Clips whose time to settle passes when the test says so, not on the wall clock."""

    def __init__(self) -> None:
        self.settled = threading.Event()
        super().__init__(paths.wake_clips_dir(), settle_s=60.0, wait=self.until_settled)

    def until_settled(self, closing: threading.Event, _seconds: float) -> bool:
        """Wait until `settled`; True when `closing` came first (the clip is then not written)."""
        while not self.settled.wait(0.002):
            if closing.is_set():
                # `finish` settles before it closes, so a wait that timed out just before both
                # were set still saw the clip settled first.
                return not self.settled.is_set()
        return False

    def finish(self) -> None:
        """End every wake still open, let them all settle, and close."""
        self.end("cut_off")
        self.settled.set()
        self.close()


@pytest.fixture
def clips() -> Clips:
    return Clips()


def _loop(
    wake: WakeWord,
    mic: Mic,
    clips: WakeClips | None,
    *,
    agent: Agent | None = None,
    speaker: Speaker | None = None,
    cfg: AudioConfig = END,
    transcribe: Callable[[NDArray[np.int16]], str] = lambda _samples: "pause the music",
    clock: Clock | None = None,
    pc: PcListener | None = None,
    dictating: Callable[[], bool | None] = lambda: False,
    keys: ConfirmKey | None = None,
    locked: Callable[[], bool] = lambda: False,
    notices: Callable[[], list[str]] = list,
) -> VoiceLoop:
    return VoiceLoop(
        agent or Agent(),
        mic,
        wake,
        Vad(),
        speaker or Speaker(),
        cfg,
        transcribe,
        pc=pc,
        names=("Jarvis",),
        clock=clock or Ticking(),
        pc_retry_s=0,
        dictating=dictating,
        keys=keys,
        locked=locked,
        notices=notices,
        clips=clips,
    )


def _taking(seconds: float) -> Agent:
    """An agent whose reply takes `seconds`."""

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        threading.Event().wait(seconds)
        return "Done."

    return Agent(reply)


def _run(loop: VoiceLoop, clips: WakeClips | None = None) -> None:
    stop = threading.Event()
    try:
        loop.run(stop.is_set)
    finally:
        stop.set()
        if isinstance(clips, Clips):
            clips.finish()
        elif clips is not None:
            clips.close()


def _kept() -> list[tuple[Path, dict[str, object]]]:
    """Return each clip's WAV file and what its JSON file says, oldest first."""
    folder = paths.wake_clips_dir()
    files = sorted(folder.glob("*")) if folder.is_dir() else []
    wavs = [path for path in files if path.suffix == ".wav"]
    assert files == sorted([*wavs, *(path.with_suffix(".json") for path in wavs)])
    return [(wav, json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))) for wav in wavs]


def _outcomes() -> list[object]:
    return [about["outcome"] for _wav, about in _kept()]


def _frames(wav: Path) -> list[int]:
    """Return the first sample of each 80 ms frame in the clip: which scripted frame it was."""
    with wave.open(str(wav), "rb") as handle:
        assert (handle.getnchannels(), handle.getsampwidth(), handle.getframerate()) == (1, 2, RATE)
        samples = np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2")
    assert samples.size % FRAME == 0
    return [int(value) for value in samples[::FRAME]]


def _written(count: int) -> None:
    """Wait, before `close`, until `count` clips are written: their wakes have ended."""
    until(lambda: len(list(paths.wake_clips_dir().glob("*.json"))) == count)()


def _detection(frames: int = 1) -> Detection:
    return Detection("hey_jarvis", 0.9, 0.5, [WAKE] * frames)


# --- what is kept ---------------------------------------------------------------------------


def test_nothing_is_kept_unless_the_setting_is_on(detector: Callable[[], WakeWord]) -> None:
    assert not END.keep_wake_clips
    wake = detector()
    agent = Agent()

    _run(_loop(wake, Mic(*ASKED), None, agent=agent))

    assert len(agent.calls) == 1
    assert not paths.wake_clips_dir().exists()
    wake.heard(WAKE)
    assert wake.take_detection() is None  # no audio is held either


def test_a_microphone_wake_keeps_a_private_wav_and_what_is_known_of_it(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    before = datetime.now(UTC) - timedelta(seconds=1)
    mic = Mic(SILENCE, SILENCE, *ASKED, *[SPEECH] * 3)

    _run(_loop(detector(), mic, clips), clips)

    ((wav, about),) = _kept()
    # What was scored up to the wake, then 13 frames (1.04 s) of the microphone and no more.
    assert AFTER_FRAMES == 13
    assert _frames(wav) == [0, 0, 2, 1, 1, 1, 1, *[0] * 9]
    assert stat.S_IMODE(paths.wake_clips_dir().stat().st_mode) == 0o700
    assert stat.S_IMODE(wav.stat().st_mode) == 0o600
    assert stat.S_IMODE(wav.with_suffix(".json").stat().st_mode) == 0o600
    heard_at = datetime.fromisoformat(cast("str", about.pop("time")))
    assert heard_at.utcoffset() == timedelta(0)
    assert before <= heard_at <= datetime.now(UTC)
    assert about == {
        "wake_word": "hey_jarvis",
        "score": 0.9,
        "threshold": 0.5,
        "outcome": "answered",
    }


def test_the_audio_before_a_wake_is_what_was_scored_since_the_last_reset(
    detector: Callable[[], WakeWord],
) -> None:
    wake = detector()
    wake.keep_audio()
    for _ in range(100):
        wake.heard(SILENCE)
    wake.heard(WAKE)
    long_run = wake.take_detection()
    wake.heard(SPEECH)
    wake.reset()
    wake.heard(WAKE)
    after_reset = wake.take_detection()

    assert long_run is not None
    assert len(long_run.frames) == audio.CLIP_LEAD_FRAMES == 38  # about 3 s
    assert after_reset is not None
    assert [int(frame[0]) for frame in after_reset.frames] == [2]
    assert wake.take_detection() is None  # handed over once


def test_a_detection_not_taken_is_gone_after_a_reset(detector: Callable[[], WakeWord]) -> None:
    wake = detector()
    wake.keep_audio()
    wake.heard(WAKE)
    wake.reset()

    assert wake.take_detection() is None


def test_a_capture_that_fails_ends_the_audio_after_a_wake(clips: Clips) -> None:
    def paused() -> None:
        raise MicPausedError

    mic = clips.tap(Mic(SPEECH, paused))
    clips.heard(1.0, _detection())
    with pytest.raises(AudioError):
        list(mic.frames())
    clips.feed(SPEECH)  # after the pause: it does not follow on
    clips.finish()

    ((wav, about),) = _kept()
    assert _frames(wav) == [2, 1]
    assert about["outcome"] == "cut_off"  # a wake the service stopped during


def test_drained_frames_end_the_audio_after_a_wake(clips: Clips) -> None:
    mic = Mic()
    tapped = clips.tap(mic)
    clips.heard(1.0, _detection())
    tapped.drain()
    clips.feed(SPEECH)
    clips.finish()

    ((wav, _about),) = _kept()
    assert _frames(wav) == [2]
    assert mic.drained == 1


# --- how a wake ended -----------------------------------------------------------------------


@pytest.mark.parametrize("greeting_s", [0.0, 0.4])
def test_a_wake_with_nothing_said_after_it_is_a_no_request(
    detector: Callable[[], WakeWord], clips: Clips, greeting_s: float
) -> None:
    cfg = END.model_copy(update={"wake_greeting_s": greeting_s})
    agent = Agent()

    _run(_loop(detector(), Mic(WAKE, *[SILENCE] * 40), clips, agent=agent, cfg=cfg), clips)

    assert agent.calls == []
    assert _outcomes() == ["no_request"]


@pytest.mark.parametrize("heard", ["", "Thank you."])
def test_a_transcript_with_no_words_of_a_request_is_a_no_request(
    detector: Callable[[], WakeWord], clips: Clips, heard: str
) -> None:
    assert not heard or audio.is_phantom(heard)
    agent = Agent()
    loop = _loop(detector(), Mic(*ASKED), clips, agent=agent, transcribe=lambda _s: heard)

    _run(loop, clips)

    assert agent.calls == []
    assert _outcomes() == ["no_request"]


def test_a_request_that_could_not_be_transcribed_is_cut_off(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    def failing(_samples: NDArray[np.int16]) -> str:
        msg = "speech to text failed"
        raise AudioError(msg)

    _run(_loop(detector(), Mic(*ASKED), clips, transcribe=failing), clips)

    assert _outcomes() == ["cut_off"]


def test_a_request_dictation_took_keeps_nothing(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    dictating = threading.Event()
    mic = Mic(WAKE, dictating.set, *[SPEECH] * 4, *[SILENCE] * 9)
    agent = Agent()

    _run(_loop(detector(), mic, clips, agent=agent, dictating=dictating.is_set), clips)

    assert agent.calls == []
    assert not paths.wake_clips_dir().exists()


def test_dictation_over_held_speech_keeps_nothing_of_that_wake(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    dictating = threading.Event()
    speaker = Playing()
    mic = Mic(*ASKED, until(lambda: speaker.busy), WAKE, dictating.set, *[SPEECH] * 4)

    loop = _loop(detector(), mic, clips, speaker=speaker, dictating=dictating.is_set)
    _run(loop, clips)

    ((_wav, about),) = _kept()  # the first wake, whose reply dictation ended
    assert about["outcome"] == "cut_off"


def test_a_dictated_frame_is_not_added_to_a_clip(clips: Clips) -> None:
    dictating = threading.Event()
    mic = clips.tap(
        Mic(SPEECH, dictating.set, ECHO, dictating.clear, ECHO), dictating=dictating.is_set
    )
    clips.heard(1.0, _detection())
    list(mic.frames())
    clips.finish()

    ((wav, _about),) = _kept()
    assert _frames(wav) == [2, 1]


def test_a_wake_at_an_idle_locked_screen_keeps_nothing(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    agent = Agent()

    _run(_loop(detector(), Mic(*ASKED), clips, agent=agent, locked=lambda: True), clips)

    assert agent.calls == []
    assert not paths.wake_clips_dir().exists()


def test_a_confirm_key_wake_while_pc_audio_held_speech_is_not_kept(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    asked: list[object] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        if not asked:
            assert hooks.confirm_key is not None
            asked.append(hooks.confirm_key("Should I stop it?", "digest"))
        return "Okay."

    holder: list[VoiceLoop] = []
    waiting, pc_spoke = threading.Event(), threading.Event()
    pc_audio = PcAudio(until(waiting.is_set), SPEECH, SPEECH, pc_spoke.set)
    mic = Mic(
        *ASKED,
        Idle(lambda: holder[0].state is State.CONFIRM),
        SILENCE,
        waiting.set,  # the wait for the key has begun
        until(pc_spoke.is_set),
        *ASKED,
    )
    pc = PcListener(pc_audio, detector(), Vad())
    agent = Agent(reply)
    loop = _loop(detector(), mic, clips, agent=agent, pc=pc, keys=ConfirmKey(clock=Clock()))
    holder.append(loop)

    _run(loop, clips)

    assert len(agent.calls) == 2
    assert _outcomes() == ["cut_off"]  # the first wake only


def test_a_wake_while_dictating_is_not_kept(detector: Callable[[], WakeWord], clips: Clips) -> None:
    _run(_loop(detector(), Mic(*ASKED), clips, dictating=lambda: True), clips)

    assert not paths.wake_clips_dir().exists()


def test_a_wake_over_jarvis_while_dictating_is_not_kept(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    dictating = threading.Event()
    speaker = Playing()
    mic = Mic(*ASKED, until(lambda: speaker.busy), dictating.set, *ASKED)

    loop = _loop(detector(), mic, clips, speaker=speaker, dictating=dictating.is_set)
    _run(loop, clips)

    ((_wav, about),) = _kept()  # the first wake only
    assert about["threshold"] == pytest.approx(0.5)


def test_a_request_ended_by_a_pause_is_cut_off(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    def paused() -> None:
        raise MicPausedError

    _run(_loop(detector(), Mic(WAKE, SPEECH, paused), clips), clips)

    ((wav, about),) = _kept()
    assert about["outcome"] == "cut_off"
    assert _frames(wav) == [2, 1]


def test_a_hushed_reply_is_cut_off(detector: Callable[[], WakeWord], clips: Clips) -> None:
    holder: list[VoiceLoop] = []

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        holder[0].hush()
        return "Paused."

    loop = _loop(detector(), Mic(*ASKED), clips, agent=Agent(reply))
    holder.append(loop)

    _run(loop, clips)

    assert _outcomes() == ["cut_off"]


def test_a_request_that_failed_is_cut_off(detector: Callable[[], WakeWord], clips: Clips) -> None:
    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        msg = "the agent failed"
        raise RuntimeError(msg)

    _run(_loop(detector(), Mic(*ASKED), clips, agent=Agent(reply)), clips)

    assert _outcomes() == ["cut_off"]


def test_a_wake_whose_request_is_not_admitted_is_cut_off(
    detector: Callable[[], WakeWord], monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextlib.contextmanager
    def held() -> Generator[bool]:
        yield False  # a mode switch or an update holds the voice

    monkeypatch.setattr(modes, "voice_request", held)
    agent = Agent()
    clips = WakeClips(paths.wake_clips_dir(), settle_s=0)

    _loop(detector(), Mic(*ASKED), clips, agent=agent).run(lambda: False)
    _written(1)  # ended by the loop, not only when it stops
    clips.close()

    assert agent.calls == []
    assert _outcomes() == ["cut_off"]


def test_a_request_dropped_after_it_was_said_over_jarvis_is_cut_off(
    detector: Callable[[], WakeWord],
) -> None:
    locked = threading.Event()  # the screen locks as the request is said over Jarvis
    speaker = Playing()
    mic = Mic(SILENCE, until(lambda: speaker.busy), locked.set, *ASKED)
    waiting = ["The model server stopped."]  # no wake started what is being said
    agent = Agent()
    clips = WakeClips(paths.wake_clips_dir(), settle_s=0)

    loop = _loop(
        detector(),
        mic,
        clips,
        agent=agent,
        speaker=speaker,
        locked=locked.is_set,
        notices=lambda: [waiting.pop()] if waiting else [],
    )
    loop.run(lambda: False)
    _written(1)  # ended by the loop, not only when it stops
    clips.close()

    assert agent.calls == []
    assert _outcomes() == ["cut_off"]


def test_a_reply_spoken_over_is_cut_off_and_the_new_request_answered(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    replies = iter(("Here is a long answer.", "Skipped."))
    speaker = Playing()
    mic = Mic(*ASKED, until(lambda: speaker.busy), SILENCE, *ASKED)
    agent = Agent(lambda _t, _h, _o: next(replies))

    _run(_loop(detector(), mic, clips, agent=agent, speaker=speaker), clips)

    assert len(agent.calls) == 2
    assert [(about["outcome"], about["threshold"]) for _wav, about in _kept()] == [
        ("cut_off", 0.5),
        ("answered", 0.4),  # heard over the speech: the barge-in score was in force
    ]


def test_a_wake_over_a_reply_with_no_request_is_a_no_request_and_the_reply_answered(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    speaker = Playing()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Here is a long answer.")
        until(lambda: speaker.held == 1)()
        hooks.cancelled()  # waits until the owner was heard out
        return ""

    quiet = [SILENCE] * (round(2.0 / FRAME_S) + 1)
    mic = Mic(
        *ASKED,
        until(lambda: speaker.busy),
        WAKE,
        *quiet,
        until(lambda: speaker.resumed == 1),
        speaker.release.set,
        SILENCE,
    )
    cfg = END.model_copy(update={"no_speech_timeout_s": 4.0})

    _run(_loop(detector(), mic, clips, agent=Agent(reply), speaker=speaker, cfg=cfg), clips)

    assert _outcomes() == ["answered", "no_request"]


def test_a_wake_in_the_follow_up_window_is_kept(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    agent = Agent()

    _run(_loop(detector(), Mic(*ASKED, *ASKED), clips, agent=agent, cfg=FOLLOW), clips)

    assert len(agent.calls) == 2
    assert _outcomes() == ["answered", "answered"]


def test_a_wake_instead_of_the_confirm_key_is_kept(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    asked: list[object] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        if not asked:
            assert hooks.confirm_key is not None
            asked.append(hooks.confirm_key("Should I stop it?", "digest"))
        return "Okay."

    loop_ref: list[VoiceLoop] = []
    mic = Mic(*ASKED, Idle(lambda: loop_ref[0].state is State.CONFIRM), SILENCE, *ASKED)
    agent = Agent(reply)
    loop = _loop(detector(), mic, clips, agent=agent, keys=ConfirmKey(clock=Clock()))
    loop_ref.append(loop)

    _run(loop, clips)

    assert len(agent.calls) == 2
    assert _outcomes() == ["cut_off", "answered"]


# --- PC audio is never kept -------------------------------------------------------------------


def test_a_request_heard_only_in_pc_audio_keeps_nothing(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    agent = Agent()
    pc_wake = detector()
    pc = PcListener(PcAudio(*ASKED), pc_wake, Vad())
    mic = Mic(Idle(agent.called.is_set), *[SILENCE] * 3)

    _run(_loop(detector(), mic, clips, agent=agent, pc=pc), clips)

    assert agent.calls == [("pause the music", Origin.PC_AUDIO)]
    assert not paths.wake_clips_dir().exists()
    pc_wake.heard(WAKE)
    assert pc_wake.take_detection() is None  # its audio is not even held


@pytest.mark.parametrize("when", ["before", "while the request is heard", "after it ended"])
def test_a_microphone_wake_pc_audio_heard_too_is_dropped(
    detector: Callable[[], WakeWord], clips: Clips, when: str
) -> None:
    clock = Clock()
    holder: list[VoiceLoop] = []

    def pc_heard() -> None:  # the PC-audio watcher heard the same wake word
        holder[0].note_pc_wake(clock.now)

    steps = [pc_heard, *ASKED] if when == "before" else [WAKE, pc_heard, *ASKED[1:]]
    if when == "after it ended":
        steps = [*ASKED, pc_heard, SILENCE]
    loop = _loop(detector(), Mic(*steps), clips, clock=clock)
    holder.append(loop)

    _run(loop, clips)

    assert not paths.wake_clips_dir().exists()


def test_a_pc_wake_long_before_does_not_drop_a_microphone_wake(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    clock = Clock()
    holder: list[VoiceLoop] = []

    def pc_heard() -> None:
        holder[0].note_pc_wake(clock.now)

    loop = _loop(detector(), Mic(pc_heard, clock.advance(10), *ASKED), clips, clock=clock)
    holder.append(loop)

    _run(loop, clips)

    assert _outcomes() == ["answered"]


@pytest.mark.parametrize("reply_s", REPLY_TIMES, ids=REPLY_IDS)
def test_a_follow_up_wake_while_pc_audio_held_speech_is_not_kept(
    detector: Callable[[], WakeWord], clips: Clips, reply_s: float
) -> None:
    holder: list[VoiceLoop] = []
    pc_spoke = threading.Event()
    agent = _taking(reply_s)
    pc_audio = PcAudio(
        until(lambda: bool(holder) and holder[0].state is State.FOLLOW_UP),
        SPEECH,
        SPEECH,
        pc_spoke.set,
    )
    mic = Mic(*ASKED, until(pc_spoke.is_set), *ASKED)
    pc = PcListener(pc_audio, detector(), Vad())
    loop = _loop(detector(), mic, clips, agent=agent, cfg=WINDOW, pc=pc)
    holder.append(loop)

    _run(loop, clips)

    assert len(agent.calls) == 2
    assert _outcomes() == ["answered"]  # the first wake only


# --- audio from before: only what led to the wake ----------------------------------------------

ECHO = np.full(FRAME, 7, dtype=np.int16)  # sound that must not reach a later wake's clip


@pytest.mark.parametrize("reply_s", REPLY_TIMES, ids=REPLY_IDS)
def test_follow_up_window_audio_is_not_kept_with_a_later_wake(
    detector: Callable[[], WakeWord], clips: Clips, reply_s: float
) -> None:
    holder: list[VoiceLoop] = []
    pc_spoke = threading.Event()
    pc_audio = PcAudio(
        until(lambda: bool(holder) and holder[0].state is State.FOLLOW_UP),
        SPEECH,
        SPEECH,
        pc_spoke.set,
    )
    mic = Mic(
        *ASKED,
        until(pc_spoke.is_set),
        *[ECHO] * 8,  # inside the window, which refuses what PC audio may have said
        Idle(lambda: holder[0].state is State.IDLE),
        *ASKED,
    )
    pc = PcListener(pc_audio, detector(), Vad())
    loop = _loop(detector(), mic, clips, agent=_taking(reply_s), cfg=WINDOW, pc=pc)
    holder.append(loop)

    _run(loop, clips)

    kept = _kept()
    assert len(kept) == 2
    assert 7 not in _frames(kept[-1][0])


def test_audio_scored_before_the_microphone_was_drained_is_not_kept(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    wake = detector()
    wake.keep_audio()  # as the loop does when clips are on
    mic = clips.tap(Mic(), wake.forget_audio, lambda: False)  # and taps the microphone
    wake.heard(ECHO)

    mic.drain()
    wake.heard(WAKE)

    detection = wake.take_detection()
    assert detection is not None
    assert [int(frame[0]) for frame in detection.frames] == [2]


def test_dictated_audio_is_not_kept_with_a_later_wake(
    detector: Callable[[], WakeWord], clips: Clips
) -> None:
    dictating = threading.Event()
    mic = Mic(SILENCE, dictating.set, ECHO, ECHO, dictating.clear, *ASKED)

    _run(_loop(detector(), mic, clips, dictating=dictating.is_set), clips)

    ((wav, _about),) = _kept()
    assert 7 not in _frames(wav)


# --- the Azure wake word ------------------------------------------------------------------------


class FailingAzure:
    """An Azure helper that hears one wake word, then fails."""

    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    def heard(self, _frame: NDArray[np.int16]) -> bool:
        if self.failed:
            msg = "the Azure wake helper stopped"
            raise AudioError(msg)
        return True

    def close(self) -> None:
        pass


def test_only_livekit_s_detections_are_kept_beside_the_azure_wake_word(
    detector: Callable[[], WakeWord],
) -> None:
    azure = FailingAzure()
    wake = FallbackWake(cast("AzureWake", azure), detector)
    wake.keep_audio()

    assert wake.heard(WAKE)
    assert wake.take_detection() is None  # the Azure model gives no score
    azure.failed = True
    assert wake.heard(WAKE)

    detection = wake.take_detection()
    assert detection is not None
    assert (detection.model, detection.score) == ("hey_jarvis", 0.9)


def test_a_fallback_wake_word_keeps_nothing_unless_asked(
    detector: Callable[[], WakeWord],
) -> None:
    azure = FailingAzure()
    azure.failed = True
    wake = FallbackWake(cast("AzureWake", azure), detector)

    assert wake.heard(WAKE)

    assert wake.take_detection() is None


# --- the folder ---------------------------------------------------------------------------------


def test_the_oldest_clip_goes_once_there_are_more_than_are_kept(clips: Clips) -> None:
    folder = paths.wake_clips_dir()
    folder.mkdir(mode=0o700, parents=True)
    older = [folder / f"wake-{1_000_000_000_000_000_000 + n}" for n in range(KEPT)]
    for stem in older:
        stem.with_suffix(".wav").write_bytes(b"clip")
        stem.with_suffix(".json").write_text("{}", encoding="utf-8")
    clips.heard(1.0, _detection())
    clips.finish()

    assert KEPT == 200
    kept = _kept()
    assert len(kept) == KEPT
    assert not older[0].with_suffix(".wav").exists()
    assert not older[0].with_suffix(".json").exists()
    assert older[1].with_suffix(".wav").exists()


def test_only_the_newest_wakes_are_held_in_memory(clips: Clips) -> None:
    for n in range(MAX_PENDING + 3):
        clips.heard(float(n), _detection())
    clips.finish()

    assert len(_kept()) == MAX_PENDING


def test_a_wake_not_settled_when_jarvis_stops_is_dropped() -> None:
    clips = WakeClips(paths.wake_clips_dir(), settle_s=60.0)
    clips.heard(1.0, _detection())
    clips.end("answered", 1.0)
    clips.heard(2.0, _detection())  # and one that never ended
    clips.close()

    assert not paths.wake_clips_dir().exists()


def test_a_wake_settled_when_jarvis_stops_is_written() -> None:
    clips = WakeClips(paths.wake_clips_dir(), settle_s=0)
    clips.heard(1.0, _detection())
    clips.end("answered", 1.0)
    clips.close()

    assert _outcomes() == ["answered"]


def test_the_clips_of_a_test_settled_just_before_it_closes_are_written(clips: Clips) -> None:
    closing = threading.Event()

    class SettlesAsTheWaitRunsOut(threading.Event):
        """An event whose wait times out, with the settling and the closing both done by then."""

        @override
        def wait(self, timeout: float | None = None) -> bool:
            if not self.is_set():
                self.set()
                closing.set()
                return False
            return True

    clips.settled = SettlesAsTheWaitRunsOut()

    assert not clips.until_settled(closing, 60.0)  # settled first, so not "closed first"


def test_a_closed_store_takes_nothing_more(clips: Clips) -> None:
    clips.close()
    clips.heard(1.0, _detection())
    clips.end("answered", 1.0)

    assert not paths.wake_clips_dir().exists()


def test_a_folder_that_cannot_be_written_never_stops_the_loop(
    detector: Callable[[], WakeWord], caplog: pytest.LogCaptureFixture
) -> None:
    blocker = paths.wake_clips_dir()
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a folder", encoding="utf-8")
    clips = WakeClips(blocker, settle_s=0)
    agent = Agent()

    with caplog.at_level(logging.ERROR, logger="jarvis.wakeclips"):
        _run(_loop(detector(), Mic(*ASKED, *ALONE), clips, agent=agent), clips)

    assert len(agent.calls) == 1
    assert caplog.text.count("could not keep a wake clip") == 2
    assert blocker.read_text(encoding="utf-8") == "not a folder"


def test_a_link_in_the_folder_s_place_is_neither_filled_nor_changed(
    tmp_path: Path, clips: Clips
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o755)
    paths.wake_clips_dir().parent.mkdir(parents=True, exist_ok=True)
    paths.wake_clips_dir().symlink_to(elsewhere)
    clips.heard(1.0, _detection())
    clips.finish()

    assert list(elsewhere.iterdir()) == []
    assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o755


def test_an_open_folder_is_narrowed_before_a_clip_goes_in(clips: Clips) -> None:
    paths.wake_clips_dir().mkdir(parents=True)
    paths.wake_clips_dir().chmod(0o755)
    clips.heard(1.0, _detection())
    clips.finish()

    assert stat.S_IMODE(paths.wake_clips_dir().stat().st_mode) == 0o700


def test_a_clip_whose_json_file_fails_leaves_no_audio_behind(
    clips: Clips, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(_path: Path, _data: str) -> None:
        msg = "no space left"
        raise OSError(msg)

    monkeypatch.setattr(wakeclips, "write_private", full)
    clips.heard(1.0, _detection())
    clips.finish()

    assert list(paths.wake_clips_dir().iterdir()) == []


def test_a_slow_write_does_not_hold_the_voice_loop(
    detector: Callable[[], WakeWord], monkeypatch: pytest.MonkeyPatch
) -> None:
    writing, release = threading.Event(), threading.Event()
    real = wakeclips.write_atomic_bytes

    def slow(path: Path, data: bytes, mode: int) -> None:
        writing.set()
        assert release.wait(WAIT_S)
        real(path, data, mode)

    monkeypatch.setattr(wakeclips, "write_atomic_bytes", slow)
    clips = WakeClips(paths.wake_clips_dir(), settle_s=0)
    agent = Agent()
    # The second request is heard only once the first clip's write has started and not ended.
    mic = Mic(*ASKED, until(writing.is_set), *ASKED)

    loop = _loop(detector(), mic, clips, agent=agent)
    loop.run(lambda: False)
    done_while_writing = len(agent.calls), release.is_set()
    release.set()
    clips.close()

    assert done_while_writing == (2, False)
    assert _outcomes() == ["answered", "answered"]
