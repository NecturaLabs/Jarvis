"""Wake near misses (`audio.keep_wake_clips`, ADR 0038): tries that fell short of the score.

A fake model scores a value per frame, so each test scripts the tries, and each frame's first sample
says which frame it is: `tick(i)` carries `10 + i`, and the audio of a clip is read back as those
numbers. The wake is the frame that scores over the threshold (0.76, as `yo_jarvis` runs).
"""

import json
import logging
import stat
import threading
import wave
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast

import numpy as np
import pytest
from test_voice import CFG, SILENCE, SPEECH, WAKE, Agent, Clock, Mic, Speaker, Vad
from test_wake_clips import Clips

from jarvis import paths
from jarvis_host import audio, wakeclips
from jarvis_host.audio import FRAME, RATE, Detection, FallbackWake, NearMiss, WakeWord
from jarvis_host.voice import VoiceLoop
from jarvis_host.wakeclips import NEAR_KEPT, WakeClips

if TYPE_CHECKING:
    from collections.abc import Callable

    import onnxruntime as ort
    from numpy.typing import NDArray

THRESHOLD = 0.76
OFFSET = 10  # a frame's first sample is its index plus this (0, 1, 2: SILENCE, SPEECH, WAKE)
END = CFG.model_copy(update={"end_silence_s": 0.7})
ASKED = [WAKE, *[SPEECH] * 4, *[SILENCE] * 9]
# A try 1 s (13 frames) or more before the wake is a try of its own; the 19 frames before a peak and
# the 7 after it are what a near-miss clip holds.
BEFORE, AFTER, GAP, OLDEST = 19, 7, 13, 187


def tick(index: int) -> NDArray[np.int16]:
    return np.full(FRAME, OFFSET + index, dtype=np.int16)


def _model(table: dict[int, dict[str, float]]) -> type:
    """Return a model class that scores each frame by the number in its first sample."""

    class Scripted:
        scores: ClassVar[dict[int, dict[str, float]]] = {
            OFFSET + index: scores for index, scores in table.items()
        } | {WAKE[0].item(): {"yo_jarvis": 0.9}}

        def __init__(self, *, sess_options: ort.SessionOptions) -> None:
            super().__init__()
            del sess_options

        @staticmethod
        def load_model(path: Path) -> None:
            del path

        @classmethod
        def predict(cls, frame: NDArray[np.int16]) -> dict[str, float]:
            return {"yo_jarvis": 0.0, "hey_jarvis": 0.0} | cls.scores.get(int(frame[0]), {})

        @staticmethod
        def reset() -> None:
            pass

    return Scripted


def _wake(monkeypatch: pytest.MonkeyPatch, table: dict[int, dict[str, float]]) -> WakeWord:
    monkeypatch.setattr("livekit.wakeword.WakeWordModel", _model(table))
    return WakeWord([Path("yo_jarvis.onnx"), Path("hey_jarvis.onnx")], THRESHOLD, over_speech=0.5)


def tried(at: int, score: float, model: str = "yo_jarvis") -> dict[int, dict[str, float]]:
    """A try that peaks at frame `at`, with a shoulder on each side."""
    return {
        at - 1: {model: score * 0.7},
        at: {model: score},
        at + 1: {model: score * 0.7},
    }


def _tries(*tries: dict[int, dict[str, float]]) -> dict[int, dict[str, float]]:
    table: dict[int, dict[str, float]] = {}
    for one in tries:
        for index, scores in one.items():
            table[index] = table.get(index, {}) | scores
    return table


def _detect(
    monkeypatch: pytest.MonkeyPatch,
    table: dict[int, dict[str, float]],
    wake_at: int,
    on_peak: Callable[[str, float], None] | None = None,
) -> Detection:
    """Feed frames up to the wake, which must be heard at `wake_at` and nowhere before."""
    wake = _wake(monkeypatch, table)
    wake.keep_audio(on_peak)
    for index in range(wake_at):
        assert not wake.heard(tick(index))
    wake.heard(WAKE)
    detection = wake.take_detection()
    assert detection is not None
    return detection


def _spans(detection: Detection) -> list[tuple[float, float, float, list[int]]]:
    """Return each near miss's peak score, the threshold, seconds before and the frames it holds."""
    return [
        (near.score, near.threshold, near.seconds_before, [int(f[0]) - OFFSET for f in near.frames])
        for near in detection.near_misses
    ]


# --- what a detection carries -----------------------------------------------------------------


def test_a_try_before_the_wake_is_a_near_miss_with_the_audio_around_its_peak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detection = _detect(monkeypatch, tried(100, 0.5), 160)

    ((score, threshold, before, frames),) = _spans(detection)
    assert (score, threshold) == (0.5, THRESHOLD)
    assert detection.near_misses[0].model == "yo_jarvis"
    assert before == pytest.approx(4.8)  # 60 frames of 80 ms
    assert frames == list(range(100 - BEFORE, 100 + AFTER + 1))  # 1.5 s before, 0.5 s after
    assert (BEFORE, AFTER) == (19, 7)
    assert len(frames) * FRAME / RATE == pytest.approx(2.16)


def test_each_models_own_threshold_is_the_near_miss_s(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("livekit.wakeword.WakeWordModel", _model(tried(100, 0.5, "hey_jarvis")))
    wake = WakeWord(
        [Path("yo_jarvis.onnx"), Path("hey_jarvis.onnx")],
        THRESHOLD,
        {"hey_jarvis": 0.68},
        over_speech=0.5,
    )
    wake.keep_audio()
    for index in range(150):
        wake.heard(tick(index))
    wake.heard(WAKE)

    detection = wake.take_detection()

    assert detection is not None
    ((score, threshold, _before, _frames),) = _spans(detection)
    assert (score, threshold) == (0.5, 0.68)
    assert detection.near_misses[0].model == "hey_jarvis"


def test_the_peak_of_a_try_is_its_highest_frame_not_its_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = {98: {"yo_jarvis": 0.3}, 99: {"yo_jarvis": 0.6}, 100: {"yo_jarvis": 0.4}}

    ((score, _threshold, _before, frames),) = _spans(_detect(monkeypatch, table, 160))

    assert score == pytest.approx(0.6)
    assert frames[BEFORE] == 99


def test_the_tries_nearest_the_threshold_are_kept_at_most_three_in_time_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = _tries(tried(20, 0.3), tried(50, 0.6), tried(80, 0.4), tried(110, 0.7), tried(140, 0.2))

    detection = _detect(monkeypatch, table, 200)

    assert audio.MAX_NEAR_MISSES == 3
    assert [(near.score, near.seconds_before) for near in detection.near_misses] == [
        (0.6, 12.0),
        (0.4, 9.6),
        (0.7, 7.2),
    ]


def test_one_try_heard_by_two_models_is_one_near_miss_the_stronger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = _tries(tried(100, 0.5, "yo_jarvis"), tried(102, 0.6, "hey_jarvis"))

    detection = _detect(monkeypatch, table, 160)

    assert [(near.model, near.score) for near in detection.near_misses] == [("hey_jarvis", 0.6)]


def test_a_score_under_the_floor_is_no_try_and_the_floor_itself_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert pytest.approx(0.15) == audio.IDLE_PEAK_FLOOR
    table = _tries({50: {"yo_jarvis": 0.14}}, {100: {"yo_jarvis": 0.15}})

    detection = _detect(monkeypatch, table, 160)

    assert [near.score for near in detection.near_misses] == [0.15]


def test_a_try_must_be_a_second_before_the_wake_and_at_most_15_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wake_at = 300
    assert (audio.NEAR_MISS_GAP_FRAMES, audio.NEAR_MISS_OLDEST_FRAMES) == (GAP, OLDEST)
    table = {
        wake_at - OLDEST - 1: {"yo_jarvis": 0.5},  # 15.04 s before: too old
        wake_at - OLDEST + 2: {"yo_jarvis": 0.4},  # 14.9 s: just in
        wake_at - GAP: {"yo_jarvis": 0.3},  # 1.04 s: just far enough
        wake_at - GAP + 3: {"yo_jarvis": 0.6},  # 0.8 s: part of the wake itself
    }

    detection = _detect(monkeypatch, table, wake_at)

    assert [near.score for near in detection.near_misses] == [0.4, 0.3]


def test_the_rise_that_leads_to_the_wake_is_no_near_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {138: {"yo_jarvis": 0.4}, 139: {"yo_jarvis": 0.7}}

    assert _detect(monkeypatch, table, 140).near_misses == ()


def test_two_bumps_of_one_try_are_one_near_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {100: {"yo_jarvis": 0.5}, 101: {"yo_jarvis": 0.0}, 102: {"yo_jarvis": 0.4}}

    detection = _detect(monkeypatch, table, 160)

    assert [near.score for near in detection.near_misses] == [0.5]


def test_a_try_before_a_drain_or_reset_leads_to_no_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    wake = _wake(monkeypatch, tried(100, 0.5))
    wake.keep_audio()
    for index in range(110):
        wake.heard(tick(index))
    wake.forget_audio()  # the microphone was drained
    for index in range(110, 160):
        wake.heard(tick(index))
    wake.heard(WAKE)
    drained = wake.take_detection()
    for index in range(95, 110):
        wake.heard(tick(index))
    wake.reset()
    wake.heard(WAKE)
    reset = wake.take_detection()

    assert drained is not None
    assert drained.near_misses == ()
    assert reset is not None
    assert reset.near_misses == ()


def test_tries_while_jarvis_speaks_are_not_near_misses(monkeypatch: pytest.MonkeyPatch) -> None:
    peaks: list[tuple[str, float]] = []
    wake = _wake(monkeypatch, tried(100, 0.4))
    wake.keep_audio(lambda model, score: peaks.append((model, score)))
    for index in range(150):
        wake.heard_over_speech(tick(index))
    wake.heard(WAKE)

    detection = wake.take_detection()

    assert detection is not None
    assert detection.near_misses == ()
    assert peaks == []


def test_the_wakes_own_detection_leaves_no_try_for_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wake = _wake(monkeypatch, tried(100, 0.5))
    wake.keep_audio()
    for index in range(150):
        wake.heard(tick(index))
    wake.heard(WAKE)
    first = wake.take_detection()
    wake.heard(WAKE)
    second = wake.take_detection()

    assert first is not None
    assert len(first.near_misses) == 1
    assert second is not None
    assert second.near_misses == ()


# --- bounded memory --------------------------------------------------------------------------


def test_the_audio_held_for_tries_is_20_seconds_at_most(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {index: {"yo_jarvis": 0.4} for index in range(0, 3000, 2)}  # a try every other frame
    wake = _wake(monkeypatch, table)
    assert wake.kept_frames == 0  # nothing is held until the setting asks for it
    wake.keep_audio()
    for index in range(3000):
        wake.heard(tick(index))

    assert audio.PEAK_WINDOW_FRAMES == 250  # 20 s
    assert wake.kept_frames == audio.PEAK_WINDOW_FRAMES
    wake.heard(WAKE)
    detection = wake.take_detection()
    assert detection is not None
    assert 1 <= len(detection.near_misses) <= audio.MAX_NEAR_MISSES
    assert all(near.seconds_before <= 15.0 for near in detection.near_misses)
    assert all(len(near.frames) <= BEFORE + AFTER + 1 for near in detection.near_misses)


def test_nothing_is_held_or_counted_without_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    wake = _wake(monkeypatch, tried(100, 0.5))
    for index in range(150):
        assert not wake.heard(tick(index))
    assert wake.heard(WAKE)

    assert wake.kept_frames == 0
    assert wake.take_detection() is None


# --- counting every try -----------------------------------------------------------------------


def test_every_try_is_logged_at_debug_as_numbers_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    peaks: list[tuple[str, float]] = []
    table = _tries(tried(50, 0.5), tried(120, 0.31, "hey_jarvis"))
    with caplog.at_level(logging.DEBUG, logger="jarvis_host.audio.wake"):
        _detect(monkeypatch, table, 200, lambda model, score: peaks.append((model, score)))

    assert [r.getMessage() for r in caplog.records if "near miss" in r.getMessage()] == [
        "wake near miss: yo_jarvis 0.50",
        "wake near miss: hey_jarvis 0.31",
    ]
    assert peaks == [("yo_jarvis", 0.5), ("hey_jarvis", 0.31)]


def test_the_rise_to_a_wake_is_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    peaks: list[tuple[str, float]] = []
    _detect(
        monkeypatch,
        {138: {"yo_jarvis": 0.4}, 139: {"yo_jarvis": 0.7}},
        140,
        lambda model, score: peaks.append((model, score)),
    )

    assert peaks == []


def test_a_fallback_wake_hands_the_count_on_to_its_livekit_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Failing:
        """Stands in for the Azure helper, which stopped."""

        @staticmethod
        def heard(_frame: NDArray[np.int16]) -> bool:
            msg = "stopped"
            raise audio.AudioError(msg)

        @staticmethod
        def close() -> None:
            pass

    peaks: list[tuple[str, float]] = []
    wake = FallbackWake(
        cast("audio.AzureWake", Failing()), lambda: _wake(monkeypatch, tried(5, 0.5))
    )
    wake.keep_audio(lambda model, score: peaks.append((model, score)))
    for index in range(10):
        wake.heard(tick(index))

    assert peaks == [("yo_jarvis", 0.5)]


class Recorder:
    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, dict[str, object]]] = []

    def record(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))


def test_the_audit_counts_a_try_at_most_every_five_seconds_and_says_how_many_it_skipped(
    tmp_path: Path,
) -> None:
    audit, clock = Recorder(), Clock()
    clips = WakeClips(tmp_path / "clips", audit=audit, clock=clock)

    for seconds, score in [(0.0, 0.31), (1.0, 0.4), (4.9, 0.2), (5.0, 0.5), (9.0, 0.3)]:
        clock.now = 1000.0 + seconds
        clips.peak("yo_jarvis", score)
    clips.close()

    assert pytest.approx(5.0) == wakeclips.NEAR_AUDIT_S
    assert audit.events == [
        ("wake_near_miss", {"model": "yo_jarvis", "score": 0.31, "skipped": 0}),
        ("wake_near_miss", {"model": "yo_jarvis", "score": 0.5, "skipped": 2}),
    ]
    assert not (tmp_path / "clips").exists()  # a count writes no audio


# --- what is written --------------------------------------------------------------------------


def _wav_frames(wav: Path) -> list[int]:
    with wave.open(str(wav), "rb") as handle:
        assert (handle.getnchannels(), handle.getsampwidth(), handle.getframerate()) == (1, 2, RATE)
        samples = np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2")
    assert samples.size % FRAME == 0
    return [int(value) - OFFSET for value in samples[::FRAME]]


def _near_clips() -> list[tuple[Path, dict[str, object]]]:
    folder = paths.wake_clips_dir()
    wavs = sorted(folder.glob("near-*.wav")) if folder.is_dir() else []
    return [(wav, json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))) for wav in wavs]


def _wake_clips() -> list[Path]:
    folder = paths.wake_clips_dir()
    return sorted(folder.glob("wake-*.wav")) if folder.is_dir() else []


@pytest.fixture
def clips() -> Clips:
    return Clips()


def _loop(
    wake: WakeWord, mic: Mic, clips: WakeClips | None, clock: Clock | None = None
) -> VoiceLoop:
    return VoiceLoop(
        Agent(),
        mic,
        wake,
        Vad(),
        Speaker(),
        END,
        lambda _samples: "pause the music",
        clock=clock or Clock(),
        pc_retry_s=0,
        clips=clips,
    )


def _run(loop: VoiceLoop, clips: WakeClips | None) -> None:
    stop = threading.Event()
    try:
        loop.run(stop.is_set)
    finally:
        stop.set()
        if isinstance(clips, Clips):
            clips.finish()
        elif clips is not None:
            clips.close()


def _mic(*, wakes: bool) -> Mic:
    """A microphone that ticks 160 frames, then (with `wakes`) says the wake word and asks."""
    return Mic(*[tick(index) for index in range(160)], *(ASKED if wakes else []))


TRIES = _tries(tried(40, 0.5), tried(90, 0.3))


def test_near_misses_before_a_wake_are_written_beside_its_clip_with_their_own_json(
    monkeypatch: pytest.MonkeyPatch, clips: Clips
) -> None:
    wake = _wake(monkeypatch, TRIES)

    _run(_loop(wake, _mic(wakes=True), clips), clips)

    near = _near_clips()
    assert len(_wake_clips()) == 1
    assert [about["score"] for _wav, about in near] == [0.5, 0.3]
    (first_wav, first), (second_wav, second) = near
    assert _wav_frames(first_wav) == list(range(40 - BEFORE, 40 + AFTER + 1))
    assert _wav_frames(second_wav) == list(range(90 - BEFORE, 90 + AFTER + 1))
    assert {k: v for k, v in first.items() if k != "time"} == {
        "kind": "near_miss",
        "wake_word": "yo_jarvis",
        "score": 0.5,
        "threshold": THRESHOLD,
        "seconds_before": 9.6,
        "wake_outcome": "answered",
    }
    assert second["seconds_before"] == pytest.approx(5.6)
    assert stat.S_IMODE(first_wav.stat().st_mode) == 0o600
    assert stat.S_IMODE(first_wav.with_suffix(".json").stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.wake_clips_dir().stat().st_mode) == 0o700
    wake_about = json.loads(_wake_clips()[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert "kind" not in wake_about  # the wake's own file is as it always was
    assert str(first["time"]) < str(wake_about["time"])


def test_tries_with_no_wake_after_them_write_nothing(
    monkeypatch: pytest.MonkeyPatch, clips: Clips
) -> None:
    wake = _wake(monkeypatch, TRIES)

    _run(_loop(wake, _mic(wakes=False), clips), clips)

    assert not paths.wake_clips_dir().exists()


def test_with_the_setting_off_tries_and_a_wake_write_and_hold_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wake = _wake(monkeypatch, TRIES)

    _run(_loop(wake, _mic(wakes=True), None), None)

    assert not paths.wake_clips_dir().exists()
    assert wake.kept_frames == 0


@pytest.mark.parametrize("when", ["before", "while the request is heard", "never"])
def test_near_misses_of_a_wake_pc_audio_heard_too_are_not_written(
    monkeypatch: pytest.MonkeyPatch, clips: Clips, when: str
) -> None:
    clock = Clock()
    holder: list[VoiceLoop] = []

    def pc_heard() -> None:
        holder[0].note_pc_wake(clock.now)

    ticks = [tick(index) for index in range(160)]
    steps = {
        "before": [*ticks, pc_heard, *ASKED],
        "while the request is heard": [*ticks, WAKE, pc_heard, *ASKED[1:]],
        "never": [*ticks, *ASKED],
    }[when]
    loop = _loop(_wake(monkeypatch, TRIES), Mic(*steps), clips, clock)
    holder.append(loop)

    _run(loop, clips)

    # Without PC audio hearing it (the control), the same script keeps the wake and its two tries.
    assert len(_near_clips()) == (2 if when == "never" else 0)
    assert paths.wake_clips_dir().exists() == (when == "never")


def test_the_loop_counts_tries_for_the_audit_at_the_pace_it_allows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit, clock = Recorder(), Clock()
    clips = WakeClips(paths.wake_clips_dir(), settle_s=60.0, audit=audit, clock=clock)
    table = _tries(tried(20, 0.5), tried(30, 0.4), tried(40, 0.3))  # three tries inside a second
    wake = _wake(monkeypatch, table)

    _run(_loop(wake, _mic(wakes=False), clips, clock), clips)

    assert audit.events == [
        ("wake_near_miss", {"model": "yo_jarvis", "score": 0.5, "skipped": 0}),
    ]


# --- how many are kept ------------------------------------------------------------------------


def _near(index: int, before: float) -> NearMiss:
    return NearMiss("yo_jarvis", 0.4, THRESHOLD, before, [tick(index)])


def test_the_newest_near_misses_are_kept_apart_from_the_wakes(
    monkeypatch: pytest.MonkeyPatch, clips: Clips
) -> None:
    monkeypatch.setattr(wakeclips, "NEAR_KEPT", 3)
    folder = paths.wake_clips_dir()
    folder.mkdir(mode=0o700, parents=True)
    older = [folder / f"wake-{1_000_000_000_000_000_000 + n}" for n in range(wakeclips.KEPT)]
    for stem in older:  # a full folder of wakes
        stem.with_suffix(".wav").write_bytes(b"clip")
        stem.with_suffix(".json").write_text("{}", encoding="utf-8")
    near = (_near(1, 6.0), _near(2, 5.5), _near(3, 5.0))
    clips.heard(1.0, Detection("yo_jarvis", 0.9, THRESHOLD, [WAKE], near))
    clips.heard(2.0, Detection("yo_jarvis", 0.9, THRESHOLD, [WAKE], (_near(4, 4.0), _near(5, 3.0))))
    clips.finish()

    assert NEAR_KEPT == 200
    assert [about["seconds_before"] for _wav, about in _near_clips()] == [5.0, 4.0, 3.0]
    assert len(list(folder.glob("near-*.json"))) == 3
    assert (
        len(list(folder.glob("wake-*.wav"))) == wakeclips.KEPT
    )  # the wakes lost only the two oldest
    assert not older[0].with_suffix(".wav").exists()
    assert older[2].with_suffix(".wav").exists()


def test_a_wake_dropped_before_it_settles_takes_its_near_misses_with_it(clips: Clips) -> None:
    clips.heard(1.0, Detection("yo_jarvis", 0.9, THRESHOLD, [WAKE], (_near(1, 6.0),)))
    clips.drop(lambda at: at == pytest.approx(1.0))
    clips.finish()

    assert not paths.wake_clips_dir().exists()
