"""The voice library (`audio.keep_request_audio`, ADR 0044): every activation, in two recordings.

The voice loop runs with LiveKit's detector class over a fake model (`test_wake_clips`), so the
scores are what the real `WakeWord` reports; the lead-in is the library's own ring of the frames
read. Recordings are written on the library's own thread once they settle; `close` writes what is
still held.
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
from test_wake_clips import (
    ASKED,
    END,
    FOLLOW,
    REPLY_IDS,
    REPLY_TIMES,
    Model,
    Ticking,
    detector,
    taking,
)

from jarvis import paths
from jarvis.config import AudioConfig
from jarvis.policy import Origin
from jarvis_host import privacy, voicelibrary
from jarvis_host.audio import FRAME, RATE, Detection, WakeWord
from jarvis_host.voice import PcListener, VoiceLoop
from jarvis_host.voicelibrary import LEAD_FRAMES, MAX_PENDING, Recording, VoiceLibrary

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
    """Return each activation's sidecar and what it says, oldest first."""
    root = paths.voice_library_dir()
    found = sorted(root.glob("*/*.json")) if root.is_dir() else []
    return [(path, json.loads(path.read_text(encoding="utf-8"))) for path in found]


def _wav(sidecar: Path, about: dict[str, object], kind: str) -> Path:
    """Return the activation's `wake` or `request` file, as its sidecar names it."""
    name = about[f"{kind}_file"]
    assert name == f"{about['id']}.{kind}.wav"
    return sidecar.with_name(str(name))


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
    recording = Recording("mic", [WAKE], detection=Detection("yo_jarvis", 0.9, 0.76, []), ns=ns)
    recording.request.extend([SPEECH] * frames)
    return recording


def _ns(day: int, second: int = 0) -> int:
    when = datetime(2026, 12, day, 10, 0, second, tzinfo=UTC)
    return int(when.timestamp()) * 1_000_000_000


EARLY = np.full(FRAME, 7, dtype=np.int16)  # sound well before the keyword
REQUEST = [1, 1, 1, 1, *[0] * 9]  # what the capture of `ASKED` reads after the keyword
# Only the voice loop reads the microphone: with barge-in on, the wake watcher reads what follows a
# request while a reply slower than a frame is made, and what it read is in no lead-in.
ALONE_READS = END.model_copy(update={"barge_in": False})


# --- two recordings for each activation, one id --------------------------------------------------


def test_a_microphone_activation_makes_a_wake_and_a_request_recording_sharing_one_id(
    detector: Callable[[], WakeWord],
) -> None:
    library = _library()
    before = datetime.now(UTC) - timedelta(seconds=1)
    mic = Mic(SILENCE, SILENCE, *ASKED, *[SPEECH] * 3)

    _run(_loop(detector(), mic, library, agent=Agent(_in_session)), library)

    ((sidecar, about),) = _kept()
    # The wake: the lead-in up to the keyword, the keyword's frame, then about a second after it.
    assert _frames(_wav(sidecar, about, "wake")) == [0, 0, 2, *REQUEST]
    # The request: from the end of the keyword to the end of what was said.
    assert _frames(_wav(sidecar, about, "request")) == REQUEST
    when = datetime.fromisoformat(cast("str", about.pop("time")))
    assert when.utcoffset() == timedelta(0)
    assert before <= when.astimezone(UTC) <= datetime.now(UTC)
    assert sidecar.parent.name == when.date().isoformat()
    ident = about["id"]
    assert sidecar.name == f"{ident}.json"
    assert about == {
        "version": 2,
        "id": ident,
        "wake_file": f"{ident}.wake.wav",
        "request_file": f"{ident}.request.wav",
        "source": "mic",
        "app": None,
        "origin": "owner_speech",
        "wake_word": "hey_jarvis",
        "score": 0.9,
        "threshold": 0.5,
        "lead_s": round(3 * FRAME / RATE, 3),
        "wake_s": round(16 * FRAME / RATE, 3),
        "request_s": round(13 * FRAME / RATE, 3),
        "session": SESSION,
        "outcome": "answered",
        "text": "pause the music",
        "heard_in_pc_audio": False,
    }
    (line,) = _index(sidecar.parent)
    assert line == {**about, "time": when.isoformat(timespec="milliseconds")}


def test_the_wake_recording_holds_five_seconds_before_the_keyword_and_the_keyword(
    detector: Callable[[], WakeWord],
) -> None:
    library = _library()
    mic = Mic(*[EARLY] * 30, *[SILENCE] * 70, *ASKED)

    _run(_loop(detector(), mic, library), library)

    ((sidecar, about),) = _kept()
    assert LEAD_FRAMES == 75  # 5 s before the keyword, and the keyword: 6 s up to its detection
    assert _frames(_wav(sidecar, about, "wake")) == [*[7] * 4, *[0] * 70, 2, *REQUEST]
    assert about["lead_s"] == pytest.approx(6.0)


def test_the_lead_in_runs_on_across_a_reset_of_the_wake_word_model(
    detector: Callable[[], WakeWord],
) -> None:
    """Continuous: the frames read, not what the model scored since its last reset."""
    wake = detector()
    library = _library()
    mic = Mic(EARLY, EARLY, wake.reset, SILENCE, *ASKED)

    _run(_loop(wake, mic, library), library)

    ((sidecar, about),) = _kept()
    assert _frames(_wav(sidecar, about, "wake"))[:4] == [7, 7, 0, 2]


@pytest.mark.parametrize("reply_s", REPLY_TIMES, ids=REPLY_IDS)
def test_the_lead_in_never_reaches_back_past_a_drain(
    detector: Callable[[], WakeWord], reply_s: float
) -> None:
    library = _library()
    mic = Mic(*ASKED, EARLY, EARLY, *ASKED)

    _run(_loop(detector(), mic, library, agent=taking(reply_s), cfg=ALONE_READS), library)

    (_first, (sidecar, about)) = _kept()
    # The microphone was drained when the first request ended: none of it leads the second.
    assert _frames(_wav(sidecar, about, "wake"))[:3] == [7, 7, 2]


@pytest.mark.parametrize("reply_s", REPLY_TIMES, ids=REPLY_IDS)
def test_the_lead_in_never_reaches_into_dictation(
    detector: Callable[[], WakeWord], reply_s: float
) -> None:
    dictating = [False]

    def dictation(on: bool) -> Callable[[], None]:
        def step() -> None:
            dictating[0] = on

        return step

    library = _library()
    loop = VoiceLoop(
        taking(reply_s),
        Mic(*ASKED, EARLY, dictation(True), EARLY, EARLY, dictation(False), SILENCE, *ASKED),
        detector(),
        Vad(),
        Speaker(),
        ALONE_READS,
        lambda _samples: "pause the music",
        clock=Ticking(),
        dictating=lambda: dictating[0],
        library=library,
    )

    _run(loop, library)

    (_first, (sidecar, about)) = _kept()
    # What was read while the owner dictated is dropped from the lead-in.
    assert _frames(_wav(sidecar, about, "wake"))[:2] == [0, 2]


def test_a_pc_audio_activation_makes_both_recordings_from_pc_audio(
    detector: Callable[[], WakeWord],
) -> None:
    library = _library()
    agent = Agent()
    pc = PcListener(PcAudio(*[EARLY] * 3, *ASKED), detector(), Vad())
    mic = Mic(Idle(agent.called.is_set), *[SILENCE] * 3)

    _run(_loop(detector(), mic, library, agent=agent, pc=pc), library)

    assert agent.calls == [("pause the music", Origin.PC_AUDIO)]
    ((sidecar, about),) = _kept()
    assert _frames(_wav(sidecar, about, "wake")) == [7, 7, 7, 2, *REQUEST]
    assert _frames(_wav(sidecar, about, "request")) == REQUEST
    assert (about["source"], about["app"], about["origin"]) == ("pc", "discord", "pc_audio")
    assert (about["wake_word"], about["score"], about["text"]) == (
        "hey_jarvis",
        0.9,
        "pause the music",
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

    ((_sidecar, about),) = _kept()
    assert (about["source"], about["app"]) == ("pc", None)


def test_a_follow_up_without_the_keyword_is_not_recorded(detector: Callable[[], WakeWord]) -> None:
    library = _library()
    agent = Agent()
    mic = Mic(*ASKED, *[SPEECH] * 4, *[SILENCE] * 9)

    _run(_loop(detector(), mic, library, agent=agent, cfg=FOLLOW), library)

    assert len(agent.calls) == 2  # the follow-up was answered
    assert len(_kept()) == 1  # and only the activation recorded


def test_an_activation_with_nothing_said_after_it_is_recorded_as_no_request(
    detector: Callable[[], WakeWord],
) -> None:
    library = _library()
    agent = Agent()

    _run(_loop(detector(), Mic(WAKE, *[SILENCE] * 20), library, agent=agent), library)

    assert agent.calls == []
    ((sidecar, about),) = _kept()
    assert (about["outcome"], about["text"]) == ("no_request", "")
    assert set(_frames(_wav(sidecar, about, "request"))) == {0}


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

    ((_sidecar, about),) = _kept()
    assert (about["outcome"], about["text"]) == ("no_request", heard)


def test_a_request_that_could_not_be_transcribed_is_kept_as_cut_off(
    detector: Callable[[], WakeWord],
) -> None:
    from jarvis_host.audio import AudioError  # ruff: ignore[import-outside-top-level] - this test's alone

    def failing(_samples: NDArray[np.int16]) -> str:
        msg = "voxtype failed"
        raise AudioError(msg)

    library = _library()

    _run(_loop(detector(), Mic(*ASKED), library, transcribe=failing), library)

    ((_sidecar, about),) = _kept()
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

    assert agent.calls == []
    ((_sidecar, about),) = _kept()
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

    ((_sidecar, about),) = _kept()
    assert about["heard_in_pc_audio"] is True


def test_a_request_dictation_takes_is_not_recorded(detector: Callable[[], WakeWord]) -> None:
    dictating = [False]

    def start() -> None:
        dictating[0] = True

    library = _library()
    loop = VoiceLoop(
        Agent(),
        Mic(WAKE, SPEECH, start, SPEECH, *[SILENCE] * 9),
        detector(),
        Vad(),
        Speaker(),
        END,
        lambda _samples: "pause the music",
        clock=Ticking(),
        dictating=lambda: dictating[0],
        library=library,
    )

    _run(loop, library)

    assert _kept() == []


# --- off by default, and nothing extra while idle ----------------------------------------------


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


def test_the_library_asks_the_detector_for_its_scores_and_no_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lead-in is the library's own ring of frames read; the model holds no copy of them."""

    class Rising(Model):
        @override
        @staticmethod
        def predict(frame: NDArray[np.int16]) -> dict[str, float]:
            return {"hey_jarvis": {2: 0.9, 1: 0.3}.get(int(frame[0]), 0.0)}

    monkeypatch.setattr("livekit.wakeword.WakeWordModel", Rising)
    wake = WakeWord([Path("hey_jarvis.onnx")], 0.5)
    wake.note_detections()

    for frame in [SPEECH, *[SILENCE] * 50]:
        wake.heard(frame)
    assert wake.kept_frames == 0
    wake.heard(WAKE)

    detection = wake.take_detection()
    assert detection is not None
    assert (detection.model, detection.score, detection.threshold) == ("hey_jarvis", 0.9, 0.5)
    assert (detection.frames, detection.near_misses) == ([], ())


def test_no_writer_runs_until_an_activation_is_kept(detector: Callable[[], WakeWord]) -> None:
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
    ids = sorted(p.stem for p in day.glob("*.json"))
    assert len(ids) == 2
    assert len(list(day.glob("*.wav"))) == 4  # each with its wake and its request
    assert [line["id"] for line in _index(day)] == ids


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

    ((sidecar, about),) = _kept()
    root = paths.voice_library_dir()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(sidecar.parent.stat().st_mode) == 0o700
    wake, request = _wav(sidecar, about, "wake"), _wav(sidecar, about, "request")
    for path in (wake, request, sidecar, sidecar.parent / "index.jsonl"):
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
