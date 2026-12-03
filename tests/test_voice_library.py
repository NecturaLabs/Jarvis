"""The voice library (`audio.keep_request_audio`, ADR 0044): every request said to Jarvis, kept.

The voice loop runs with LiveKit's detector class over a fake model (`test_wake_clips`), so a
recording's lead-in is what the real `WakeWord` scored. Recordings are written on the library's
own thread once they settle; `close` writes what is still held.
"""

import json
import shutil
import stat
import threading
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast, override

import numpy as np
import pytest
from test_voice import (
    SILENCE,
    SPEECH,
    WAIT_S,
    WAKE,
    Agent,
    Clock,
    Idle,
    Mic,
    PcAudio,
    Speaker,
    Vad,
    until,
)
from test_wake_clips import ASKED, END, FOLLOW, Model, Ticking, detector

from jarvis import paths, privacy, voicelibrary
from jarvis.audio import CLIP_LEAD_FRAMES, FRAME, RATE, Detection, WakeWord
from jarvis.config import AudioConfig
from jarvis.policy import Origin
from jarvis.voice import PcListener, VoiceLoop
from jarvis.voicelibrary import MAX_PENDING, Recording, VoiceLibrary

if TYPE_CHECKING:
    from collections.abc import Callable

    from numpy.typing import NDArray

    from jarvis.agent import Hooks

__all__ = ["detector"]  # a fixture this module uses

SESSION = "20261203-101500-abcdef"
BIG = 1 << 40  # a size cap no test reaches


def _library(*, settle_s: float = 0.0, max_bytes: int = BIG) -> VoiceLibrary:
    return VoiceLibrary(paths.voice_library_dir(), max_bytes, settle_s=settle_s)


def _loop(
    wake: WakeWord,
    mic: Mic,
    library: VoiceLibrary | None,
    *,
    agent: Agent | None = None,
    cfg: AudioConfig = END,
    transcribe: Callable[[NDArray[np.int16]], str] = lambda _samples: "pause the music",
    pc: PcListener | None = None,
    clock: Clock | None = None,
) -> VoiceLoop:
    return VoiceLoop(
        agent or Agent(),
        mic,
        wake,
        Vad(),
        Speaker(),
        cfg,
        transcribe,
        pc=pc,
        clock=clock or Ticking(),
        pc_retry_s=0,
        library=library,
    )


def _run(loop: VoiceLoop, library: VoiceLibrary | None) -> None:
    stop = threading.Event()
    try:
        loop.run(stop.is_set)
    finally:
        stop.set()
        if library is not None:
            library.close()


def _in_session(_text: str, hooks: Hooks, _origin: Origin) -> str:
    """Reply as the agent does, telling the session the request is kept in."""
    hooks.session(SESSION)
    return "Done."


def _kept() -> list[tuple[Path, dict[str, object]]]:
    """Return each recording's WAV file and what its sidecar says, oldest first."""
    root = paths.voice_library_dir()
    wavs = sorted(root.glob("*/*.wav")) if root.is_dir() else []
    return [(wav, json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))) for wav in wavs]


def _index(day: Path) -> list[dict[str, object]]:
    lines = (day / "index.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _frames(wav: Path) -> list[int]:
    """Return the first sample of each 80 ms frame: which scripted frame it was."""
    with wave.open(str(wav), "rb") as handle:
        assert (handle.getnchannels(), handle.getsampwidth(), handle.getframerate()) == (1, 2, RATE)
        samples = np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2")
    assert samples.size % FRAME == 0
    return [int(value) for value in samples[::FRAME]]


def _recording(ns: int, frames: int = 4) -> Recording:
    return Recording(
        "mic",
        np.concatenate([SPEECH] * frames),
        lead_in=Detection("yo_jarvis", 0.9, 0.76, [WAKE]),
        ns=ns,
    )


def _ns(day: int, second: int = 0) -> int:
    when = datetime(2026, 12, day, 10, 0, second, tzinfo=UTC)
    return int(when.timestamp()) * 1_000_000_000


# --- what is kept -----------------------------------------------------------------------------


def test_a_microphone_wake_and_its_request_make_one_recording_with_its_sidecar(
    detector: Callable[[], WakeWord],
) -> None:
    library = _library()
    before = datetime.now(UTC) - timedelta(seconds=1)
    mic = Mic(SILENCE, SILENCE, *ASKED, *[SPEECH] * 3)

    _run(_loop(detector(), mic, library, agent=Agent(_in_session)), library)

    ((wav, about),) = _kept()
    # What was scored up to the wake, then the request that was transcribed, as one recording.
    assert _frames(wav) == [0, 0, 2, 1, 1, 1, 1, *[0] * 9]
    when = datetime.fromisoformat(cast("str", about.pop("time")))
    assert when.utcoffset() == timedelta(0)
    assert before <= when <= datetime.now(UTC)
    assert wav.parent.name == when.date().isoformat()  # the UTC day's folder
    assert about == {
        "file": wav.name,
        "source": "mic",
        "app": None,
        "origin": "owner_speech",
        "follow_up": False,
        "wake_word": "hey_jarvis",
        "score": 0.9,
        "threshold": 0.5,
        "wake_end_sample": 3 * FRAME,
        "duration_s": round(16 * FRAME / RATE, 3),
        "session": SESSION,
        "outcome": "answered",
        "text": "pause the music",
        "heard_in_pc_audio": False,
    }
    (line,) = _index(wav.parent)
    assert line == {**about, "time": when.isoformat(timespec="milliseconds")}


def test_a_pc_audio_wake_and_its_request_are_kept_as_pc(detector: Callable[[], WakeWord]) -> None:
    library = _library()
    agent = Agent()
    pc = PcListener(PcAudio(*ASKED), detector(), Vad())
    mic = Mic(Idle(agent.called.is_set), *[SILENCE] * 3)

    _run(_loop(detector(), mic, library, agent=agent, pc=pc), library)

    assert agent.calls == [("pause the music", Origin.PC_AUDIO)]
    ((wav, about),) = _kept()
    assert _frames(wav) == [2, 1, 1, 1, 1, *[0] * 9]
    assert about["source"] == "pc"
    assert about["app"] == "discord"  # the one app listened to (`audio.pc_audio_apps`)
    assert about["origin"] == "pc_audio"
    assert (about["wake_word"], about["score"], about["wake_end_sample"]) == (
        "hey_jarvis",
        0.9,
        FRAME,
    )
    assert (about["text"], about["outcome"], about["session"]) == (
        "pause the music",
        "answered",
        "",
    )


def test_a_pc_audio_request_with_several_apps_listened_to_names_none(
    detector: Callable[[], WakeWord],
) -> None:
    library = _library()
    agent = Agent()
    pc = PcListener(PcAudio(*ASKED), detector(), Vad())
    mic = Mic(Idle(agent.called.is_set), *[SILENCE] * 3)
    cfg = END.model_copy(update={"pc_audio_apps": ["discord", "firefox"]})

    _run(_loop(detector(), mic, library, agent=agent, pc=pc, cfg=cfg), library)

    ((_wav, about),) = _kept()
    assert (about["source"], about["app"]) == ("pc", None)


def test_a_follow_up_request_is_kept_and_marked(detector: Callable[[], WakeWord]) -> None:
    library = _library()
    agent = Agent()
    mic = Mic(*ASKED, *[SPEECH] * 4, *[SILENCE] * 9)

    _run(_loop(detector(), mic, library, agent=agent, cfg=FOLLOW), library)

    assert len(agent.calls) == 2
    (_first, first), (wav, about) = _kept()
    assert not first["follow_up"]
    assert about["follow_up"]
    assert (about["wake_word"], about["score"], about["threshold"]) == (None, None, None)
    assert about["wake_end_sample"] == 0
    assert _frames(wav) == [1, 1, 1, 1, *[0] * 9]


@pytest.mark.parametrize(
    "heard", ["", "Thank you."], ids=["nothing", "a say-nothing hallucination"]
)
def test_a_request_with_no_words_is_kept_as_no_request(
    detector: Callable[[], WakeWord], heard: str
) -> None:
    library = _library()

    def transcribe(_samples: NDArray[np.int16]) -> str:
        return heard

    _run(_loop(detector(), Mic(*ASKED), library, transcribe=transcribe), library)

    ((_wav, about),) = _kept()
    assert (about["outcome"], about["text"]) == ("no_request", heard)


def test_a_request_that_could_not_be_transcribed_is_kept_as_cut_off(
    detector: Callable[[], WakeWord],
) -> None:
    from jarvis.audio import AudioError  # ruff: ignore[import-outside-top-level] - this test's alone

    def failing(_samples: NDArray[np.int16]) -> str:
        msg = "voxtype failed"
        raise AudioError(msg)

    library = _library()

    _run(_loop(detector(), Mic(*ASKED), library, transcribe=failing), library)

    ((_wav, about),) = _kept()
    assert (about["outcome"], about["text"]) == ("cut_off", "")


def test_a_microphone_copy_of_a_pc_capture_is_kept_as_a_duplicate(
    detector: Callable[[], WakeWord], monkeypatch: pytest.MonkeyPatch
) -> None:
    def holds(_self: VoiceLoop, _samples: NDArray[np.int16], _at: float | None) -> bool:
        return True  # a PC capture holds this request (#115)

    monkeypatch.setattr(VoiceLoop, "_pc_capture_holds", holds)
    library = _library()
    agent = Agent()
    clock = Clock()
    holder: list[VoiceLoop] = []

    def pc_heard() -> None:  # the PC-audio watcher heard the same wake word
        holder[0].note_pc_wake(clock.now)

    loop = _loop(detector(), Mic(WAKE, pc_heard, *ASKED[1:]), library, agent=agent, clock=clock)
    holder.append(loop)

    _run(loop, library)

    assert agent.calls == []  # the PC capture is the one answered
    ((_wav, about),) = _kept()
    assert (about["outcome"], about["origin"], about["heard_in_pc_audio"]) == (
        "duplicate",
        "pc_audio",
        True,
    )


def test_a_pc_wake_noted_after_the_request_ended_marks_its_recording(
    detector: Callable[[], WakeWord],
) -> None:
    settled = threading.Event()
    library = VoiceLibrary(
        paths.voice_library_dir(),
        BIG,
        settle_s=60.0,
        wait=lambda _closing, _seconds: settled.wait(WAIT_S) and False,
    )
    holder: list[VoiceLoop] = []
    clock = Ticking()

    def pc_heard() -> None:  # PC audio reports the same wake word late
        holder[0].note_pc_wake(clock.now - 1.0)
        settled.set()

    loop = _loop(detector(), Mic(*ASKED, pc_heard, SILENCE), library, clock=clock)
    holder.append(loop)

    _run(loop, library)

    ((_wav, about),) = _kept()
    assert about["heard_in_pc_audio"] is True


# --- off by default ----------------------------------------------------------------------------


def test_nothing_is_kept_unless_the_setting_is_on(detector: Callable[[], WakeWord]) -> None:
    cfg = AudioConfig()
    assert not cfg.keep_request_audio
    assert cfg.request_audio_max_gb == 5
    wake = detector()
    agent = Agent()

    _run(_loop(wake, Mic(*ASKED), None, agent=agent), None)

    assert len(agent.calls) == 1
    assert not paths.voice_library_dir().exists()
    wake.heard(WAKE)
    assert wake.take_detection() is None  # no audio is held either


def test_the_library_follows_no_tries_at_the_wake_word(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the wake clips follow near misses (ADR 0038); the library holds a lead-in alone."""

    class Rising(Model):
        @override
        @staticmethod
        def predict(frame: NDArray[np.int16]) -> dict[str, float]:
            return {"hey_jarvis": {2: 0.9, 1: 0.3}.get(int(frame[0]), 0.0)}

    monkeypatch.setattr("livekit.wakeword.WakeWordModel", Rising)
    told: list[tuple[str, float]] = []
    wake = WakeWord([Path("hey_jarvis.onnx")], 0.5)
    wake.keep_audio(lambda model, score: told.append((model, score)), tries=False)

    for frame in [SPEECH, *[SILENCE] * 20, *[SILENCE] * 30]:
        wake.heard(frame)
    assert wake.kept_frames == CLIP_LEAD_FRAMES  # 3 s, not the 20 s tries need
    wake.heard(WAKE)

    detection = wake.take_detection()
    assert detection is not None
    assert detection.near_misses == ()
    assert told == []


def test_no_writer_runs_until_a_request_is_kept(detector: Callable[[], WakeWord]) -> None:
    library = _library()
    mic = Mic(*[SILENCE] * 30)

    _run(_loop(detector(), mic, library), None)

    assert not [t for t in threading.enumerate() if t.name.startswith("jarvis-voice-library")]
    library.close()
    assert not paths.voice_library_dir().exists()


# --- the size cap --------------------------------------------------------------------------------


def test_the_size_cap_drops_the_oldest_recordings_first() -> None:
    probe = _library()
    probe.keep(_recording(_ns(1)))
    probe.close()
    ((wav, _about),) = _kept()
    one = _size(wav.parent)  # a recording, its sidecar and its line in the index
    shutil.rmtree(paths.voice_library_dir())

    library = _library(max_bytes=3 * one + 100)
    for ns in (_ns(1), _ns(2), _ns(2, 1), _ns(3)):
        library.keep(_recording(ns))
    library.close()

    kept = _kept()
    assert [wav.parent.name for wav, _about in kept] == ["2026-12-02", "2026-12-02", "2026-12-03"]
    assert not (paths.voice_library_dir() / "2026-12-01").exists()  # an emptied day goes whole
    assert _size(paths.voice_library_dir()) <= 3 * one + 100


def test_pruning_takes_the_dropped_recordings_out_of_their_day_s_index() -> None:
    probe = _library()
    probe.keep(_recording(_ns(1)))
    probe.close()
    ((wav, _about),) = _kept()
    one = _size(wav.parent)
    shutil.rmtree(paths.voice_library_dir())

    library = _library(max_bytes=2 * one + 100)
    for second in range(3):
        library.keep(_recording(_ns(1, second)))
    library.close()

    day = paths.voice_library_dir() / "2026-12-01"
    names = sorted(p.name for p in day.glob("*.wav"))
    assert len(names) == 2
    assert [line["file"] for line in _index(day)] == names


def _size(folder: Path) -> int:
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())


# --- forgetting ---------------------------------------------------------------------------------


def test_the_library_is_listed_as_kept_and_forgotten_with_the_rest() -> None:
    library = _library()
    library.keep(_recording(_ns(1)))
    library.close()
    assert _kept()

    (only,) = privacy.present([k for k in privacy.kept() if k.what == "the voice library"])
    assert only.places == (paths.voice_library_dir(),)
    deleted, failed = privacy.forget_everything()

    assert failed == []
    assert "the voice library" in deleted
    assert not paths.voice_library_dir().exists()


def test_forget_all_deletes_every_recording_and_says_how_many() -> None:
    library = _library()
    for day in (1, 2):
        library.keep(_recording(_ns(day)))
    library.close()

    assert privacy.forget_voice_library(paths.voice_library_dir()) == 2

    assert not paths.voice_library_dir().exists()
    assert privacy.forget_voice_library(paths.voice_library_dir()) == 0


def test_forget_all_never_follows_a_link_in_the_library_s_place(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "2026-12-01").mkdir(parents=True)
    (elsewhere / "2026-12-01" / "request-1.wav").write_bytes(b"x")
    paths.voice_library_dir().parent.mkdir(parents=True, exist_ok=True)
    paths.voice_library_dir().symlink_to(elsewhere)

    privacy.forget_voice_library(paths.voice_library_dir())

    assert not paths.voice_library_dir().is_symlink()
    assert (elsewhere / "2026-12-01" / "request-1.wav").exists()


def test_the_days_kept_never_expire_the_library() -> None:
    from jarvis.config import PrivacyConfig  # ruff: ignore[import-outside-top-level] - this test's alone

    library = _library()
    library.keep(_recording(_ns(1)))
    library.close()
    long_after = datetime.now(UTC) + timedelta(days=400)

    privacy.expire_kept(PrivacyConfig(keep_days=30), now=long_after)

    assert len(_kept()) == 1


# --- never on the request path -----------------------------------------------------------------


def test_a_slow_write_does_not_hold_the_voice_loop(
    detector: Callable[[], WakeWord], monkeypatch: pytest.MonkeyPatch
) -> None:
    writing, release = threading.Event(), threading.Event()
    real = voicelibrary.write_atomic_bytes

    def slow(path: Path, data: bytes, mode: int) -> None:
        writing.set()
        assert release.wait(WAIT_S)
        real(path, data, mode)

    monkeypatch.setattr(voicelibrary, "write_atomic_bytes", slow)
    library = _library()
    agent = Agent()
    # The second request is heard only once the first recording's write has started and not ended.
    mic = Mic(*ASKED, until(writing.is_set), *ASKED)

    loop = _loop(detector(), mic, library, agent=agent)
    loop.run(lambda: False)
    done_while_writing = len(agent.calls), release.is_set()
    release.set()
    library.close()

    assert done_while_writing == (2, False)
    assert [about["outcome"] for _wav, about in _kept()] == ["answered", "answered"]


def test_a_stuck_writer_holds_at_most_a_few_recordings_in_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    real = voicelibrary.write_atomic_bytes

    def stuck(path: Path, data: bytes, mode: int) -> None:
        assert release.wait(WAIT_S)
        real(path, data, mode)

    monkeypatch.setattr(voicelibrary, "write_atomic_bytes", stuck)
    library = _library()
    for second in range(MAX_PENDING + 5):
        library.keep(_recording(_ns(1, second)))  # returns at once, the writer stuck
    release.set()
    library.close()

    assert len(_kept()) == MAX_PENDING


def test_a_folder_that_cannot_be_written_never_stops_the_loop(
    detector: Callable[[], WakeWord],
) -> None:
    blocker = paths.voice_library_dir()
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a folder", encoding="utf-8")
    library = _library()
    agent = Agent()

    _run(_loop(detector(), Mic(*ASKED, *ASKED), library, agent=agent), library)

    assert len(agent.calls) == 2


# --- private --------------------------------------------------------------------------------------


def test_the_library_is_private(detector: Callable[[], WakeWord]) -> None:
    library = _library()

    _run(_loop(detector(), Mic(*ASKED), library), library)

    ((wav, _about),) = _kept()
    root = paths.voice_library_dir()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(wav.parent.stat().st_mode) == 0o700
    for path in (wav, wav.with_suffix(".json"), wav.parent / "index.jsonl"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name


def test_an_open_library_folder_is_narrowed_before_a_recording_goes_in() -> None:
    day = paths.voice_library_dir() / "2026-12-01"
    day.mkdir(parents=True)
    paths.voice_library_dir().chmod(0o755)
    day.chmod(0o755)
    library = _library()

    library.keep(_recording(_ns(1)))
    library.close()

    assert stat.S_IMODE(paths.voice_library_dir().stat().st_mode) == 0o700
    assert stat.S_IMODE(day.stat().st_mode) == 0o700
    assert len(_kept()) == 1


def test_a_link_in_the_library_s_place_is_neither_filled_nor_changed(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o755)
    paths.voice_library_dir().parent.mkdir(parents=True, exist_ok=True)
    paths.voice_library_dir().symlink_to(elsewhere)
    library = _library()

    library.keep(_recording(_ns(1)))
    library.close()

    assert list(elsewhere.iterdir()) == []
    assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o755


def test_a_closed_library_takes_nothing_more() -> None:
    library = _library()
    library.close()

    library.keep(_recording(_ns(1)))

    assert not paths.voice_library_dir().exists()
