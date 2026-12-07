"""Unit tests for Phase 2/3/4 wake training, verifier, labelling, and personalization tools."""

import json
import stat
import wave
from typing import TYPE_CHECKING

import numpy as np
import pytest
import wake_colab_stage1 as s1
import wake_colab_stage2 as s2
import wake_l4_train
import wake_label
import wake_personalize

if TYPE_CHECKING:
    from pathlib import Path


def _write_wav(path: Path, seconds: float = 0.5) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = (np.zeros(int(seconds * 16000), dtype=np.int16)).tobytes()
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(pcm)


def test_stage1_enforces_strict_two_phrase_scope() -> None:
    assert s1.validate_phrase("Hey Jarvis") == "hey jarvis"
    assert s1.validate_phrase("yo   jarvis") == "yo jarvis"
    with pytest.raises(ValueError, match="unsupported phrase"):
        s1.validate_phrase("jarvis")
    with pytest.raises(ValueError, match="unsupported phrase"):
        s1.validate_phrase("ok computer")


def test_stage1_asr_match_alignment_and_hnm_mining() -> None:
    assert s1.asr_matches_phrase("Hey Jarvis, pause the music.", "hey jarvis")
    assert not s1.asr_matches_phrase("Yo Jarvis pause.", "hey jarvis")
    assert s1.asr_matches_phrase("Yo Jarvis next song", "yo jarvis")
    assert not s1.asr_matches_phrase("Jarvis.", "yo jarvis")

    span = s1.find_phrase_span(
        [
            {"word": "Hey", "start": 0.20, "end": 0.40},
            {"word": "Jarvis", "start": 0.42, "end": 0.90},
            {"word": "stop", "start": 1.00, "end": 1.30},
        ],
        "hey jarvis",
        1.6,
    )
    assert span == (pytest.approx(0.20), pytest.approx(0.90))

    scores = np.zeros(80, np.float32)
    scores[15] = 0.25
    scores[18] = 0.30  # within 2 s cooldown
    scores[60] = 0.45
    audio = np.zeros(80 * s1.FRAME, np.float32)
    mined = s1.mine_hard_negatives_from_scores(audio, scores, threshold=0.18)
    assert len(mined) == 2
    assert mined[0][1].shape == (s1.WINDOW_SAMPLES,)


def test_stage2_mel_filterbank_and_window_extraction() -> None:
    fb = s2.mel_filterbank()
    assert fb.shape == (s2.N_FFT // 2 + 1, s2.N_MELS)
    assert float(fb.min()) >= 0.0
    assert float(fb.max()) > 0.5

    audio = np.arange(16000, dtype=np.float32)
    win = s2.extract_verifier_window(audio, trigger_sample=12000, post_s=0.25)
    assert win.shape == (s2.WINDOW_SAMPLES,)
    assert win[-1] == pytest.approx(15999.0)


def test_wake_label_private_ingest_and_zero_leakage_day_split(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    for day in ("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"):
        for k in range(2):
            _write_wav(archive / day / f"clip_{k}.wav")

    work = tmp_path / "private_work"
    added = wake_label.ingest_sources(work, [("archive", archive)])
    assert added == 8
    assert stat.S_IMODE(work.stat().st_mode) == 0o700
    assert stat.S_IMODE((work / "labels.jsonl").stat().st_mode) == 0o600

    records = wake_label.load_records(work)
    for idx, rec in enumerate(records):
        rec.label = "hey_jarvis" if idx % 2 == 0 else "singing"
    n_tr, n_ho = wake_label.assign_day_grouped_split(records, holdout_ratio=0.30)
    assert n_tr > 0
    assert n_ho > 0

    train_days = {r.day for r in records if r.split == "train"}
    holdout_days = {r.day for r in records if r.split == "holdout"}
    assert train_days.isdisjoint(holdout_days)

    manifest = wake_label.write_split_manifest(work, records)
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
    rows = json.loads(manifest.read_text(encoding="utf-8"))
    assert len(rows) == 8
    counts = wake_label.summarize_counts(records)
    assert counts["total_clips"] == 8
    assert counts["unique_days"] == 4


def test_personalize_replay_mix_enforces_synthetic_floor() -> None:
    wake_personalize.ReplayMix(0.18, 0.12, 0.70).validate()
    with pytest.raises(ValueError, match=r"below 0\.65"):
        wake_personalize.ReplayMix(0.30, 0.15, 0.55).validate()
    with pytest.raises(ValueError, match=r"sum to 1\.0"):
        wake_personalize.ReplayMix(0.20, 0.20, 0.70).validate()


def test_personalize_replay_mix_comes_from_the_clip_counts() -> None:
    # The trainer samples positives uniformly, so a large owner set really does crowd out replay.
    mix = wake_personalize.ReplayMix.from_counts(owner=300, bluetts=200, synthetic=500)
    assert mix.synthetic_base_ratio == pytest.approx(0.5)
    with pytest.raises(ValueError, match=r"below 0\.65"):
        mix.validate()
    wake_personalize.ReplayMix.from_counts(owner=150, bluetts=100, synthetic=750).validate()
    with pytest.raises(ValueError, match="no positive clips"):
        wake_personalize.ReplayMix.from_counts(owner=0, bluetts=0, synthetic=0)


def test_l4_fine_tune_steps_start_from_the_deployed_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str, str, dict[str, bool]]] = []

    def fake_hnm(_root: Path, key: str, start: str, tag: str, **switches: bool) -> None:
        calls.append((key, start, tag, switches))

    monkeypatch.setattr(wake_l4_train, "step_hnm", fake_hnm)
    for step in ("qfa-hey", "qfb-yo", "qfk-hey"):
        wake_l4_train.run_step(tmp_path, step)
    wake_l4_train.run_step(tmp_path, "qfk-hey")  # its marker exists: skipped
    assert calls == [
        ("hey", "hey_Q", "hey_QFA", {"new_pool": False}),
        ("yo", "yo_Q", "yo_QFB", {"mined": False}),
        ("hey", "hey_Q", "hey_QFK", {"distil": True}),
    ]
    with pytest.raises(ValueError, match="unknown step"):
        wake_l4_train.run_step(tmp_path, "qfz-hey")
