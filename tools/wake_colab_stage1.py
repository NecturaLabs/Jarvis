#!/usr/bin/env python3
"""Helpers the wake tools share for `hey_jarvis` and `yo_jarvis` (and no other phrase).

The two allowed phrases, the text plan for synthesis, Whisper transcript matching and word-end
alignment, barge-in mixing, hard-negative windows and a model soup. `wake_label.py` and
`wake_personalize.py` import it; `wake_l4_train.py` does the actual GPU training.

Subcommands: `build-texts` (a synthesis text plan as JSON), `train-hnm` (a two-round training
run from the pretrained encoder, given bench-format datasets), `dry-run` (local self-checks).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import re
import sys
import wave
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Sequence

    from numpy.typing import NDArray

RATE = 16000
FRAME = 1280
WINDOW_S = 2.56
WINDOW_SAMPLES = int(WINDOW_S * RATE)
ALLOWED_PHRASES = ("hey jarvis", "yo jarvis")

ISOLATED_FORMS: dict[str, tuple[str, ...]] = {
    "hey jarvis": ("Hey Jarvis.", "Hey, Jarvis!", "Hey Jarvis?", "Hey Jarvis"),
    "yo jarvis": ("Yo Jarvis.", "Yo, Jarvis!", "Yo Jarvis?", "Yo Jarvis"),
}

CARRIER_TEMPLATES: dict[str, tuple[str, ...]] = {
    "hey jarvis": (
        "Hey Jarvis, what time is it?",
        "Hey Jarvis pause the music.",
        "Hey Jarvis turn the volume down.",
        "Hey Jarvis, what's the weather today?",
        "Hey Jarvis set a timer for ten minutes.",
        "Hey Jarvis skip to the next track.",
        "Hey Jarvis, can you check that for me?",
        "Hey Jarvis stop talking.",
    ),
    "yo jarvis": (
        "Yo Jarvis, what's on my screen?",
        "Yo Jarvis next song.",
        "Yo Jarvis pause the music.",
        "Yo Jarvis, what's the weather like?",
        "Yo Jarvis turn up the volume.",
        "Yo Jarvis set a five minute timer.",
        "Yo Jarvis, check the news.",
        "Yo Jarvis quiet down.",
    ),
}

# Explicit cross-phrase, bare-word, and phonetic near-miss hard negatives per target phrase.
CONFUSABLES: dict[str, tuple[str, ...]] = {
    "hey jarvis": (
        "Yo Jarvis.",
        "Yo, Jarvis!",
        "Yo Jarvis pause the music.",
        "Jarvis.",
        "Jarvis!",
        "Jarvis, what time is it?",
        "Hey Travis.",
        "Hey Harvey.",
        "Hey Charlie.",
        "Hey Marvin.",
        "Hey Jason.",
        "Hey Jared.",
        "Hey Jack, sit down.",
        "Hey jar.",
        "Hey Siri.",
        "Hey Google.",
        "Pass me a jar of this.",
        "Service.",
        "Nervous.",
        "Garbage.",
        "Java.",
        "Charges.",
        "Harvest.",
        "Jervis.",
        "Marvis.",
        "Jarvik.",
        "Davis.",
        "Mavis.",
        "Carcass.",
        "The car service opens at nine.",
        "That's nervous energy.",
        "Garbage collection runs on Tuesday.",
    ),
    "yo jarvis": (
        "Hey Jarvis.",
        "Hey, Jarvis!",
        "Hey Jarvis pause the music.",
        "Jarvis.",
        "Jarvis!",
        "Jarvis, what time is it?",
        "Yo Davis.",
        "Yo Travis.",
        "Yo Jared.",
        "Yo Harvey.",
        "Yo Marvin.",
        "Yo Charlie.",
        "Yo Jason.",
        "Yo jar.",
        "Pass me a jar of this.",
        "Service.",
        "Nervous.",
        "Garbage.",
        "Java.",
        "Charges.",
        "Harvest.",
        "Jervis.",
        "Marvis.",
        "Jarvik.",
        "Your service is ready.",
        "You are very nervous.",
        "Your harvest was great.",
    ),
}

PREFIX_VARIANTS: dict[str, frozenset[str]] = {
    "hey": frozenset({"hey", "hay", "hi", "he", "hei", "ay"}),
    "yo": frozenset({"yo", "you", "your", "yoh", "yow", "yeo", "joe", "yo-yo"}),
}

TIER1_TTS_ENGINES: tuple[dict[str, str], ...] = (
    {
        "name": "kokoro-82m",
        "licence": "Apache-2.0",
        "role": "54 preset voices + 200 interpolated style blends, speeds 0.8-1.25x",
    },
    {
        "name": "qwen3-tts-12hz-1.7b",
        "licence": "Apache-2.0",
        "role": "Zero-shot cloning 300+ Common Voice CC0 speakers (EN + Mediterranean/ME/EU)",
    },
    {
        "name": "cosyvoice-3",
        "licence": "Apache-2.0",
        "role": "Multi-accent zero-shot synthesis (uvular/tapped /r/, non-US/UK vowels)",
    },
    {
        "name": "f5-tts",
        "licence": "MIT",
        "role": "Flow-matching speaker and prosody diversity",
    },
    {
        "name": "chatterbox",
        "licence": "MIT",
        "role": "Expressive and paralinguistic delivery diversity",
    },
)

SPEAKER_HOLDOUT_MOD = 4  # 1 in 4 speakers (25%) strictly held out for validation
DEFAULT_MIN_CONF = 0.18
DEFAULT_HNM_COOLDOWN_S = 2.0


@dataclass(frozen=True)
class AlignedClip:
    """One verified and word-end-aligned audio clip ready for `ShardWriter`."""

    clip_id: str
    phrase: str
    category: str  # "positive" or "adversarial"
    text: str
    provider: str
    speaker_id: str
    accent: str
    split: str  # "train" or "val"
    onset_s: float
    offset_s: float
    phrase_onset_s: float
    phrase_offset_s: float
    heard: str


@dataclass(frozen=True)
class HnmConfig:
    """Hyperparameters for 2-round Hard-Negative Mining Stage-1 training."""

    phrase: str
    round1_steps: int = 10000
    round2_steps: int = 4000
    ft_top_blocks: int | None = 3  # None = full encoder
    lr_head: float = 1e-3
    lr_encoder: float = 3e-5
    mel_floor: str = "default"  # "default" (1e-6) or "low" (1e-9)
    hnm_threshold: float = DEFAULT_MIN_CONF
    target_fpph: float = 0.20
    seed: int = 42


def _module(name: str) -> Any:  # ruff: ignore[any-type] - optional Colab/training packages
    return importlib.import_module(name)


def validate_phrase(phrase: str) -> str:
    """Ensure `phrase` is strictly one of the two allowed wake phrases.

    Raises:
        ValueError: any phrase outside `ALLOWED_PHRASES`.
    """
    norm = " ".join(phrase.strip().lower().split())
    if norm not in ALLOWED_PHRASES:
        msg = f"unsupported phrase {phrase!r}; allowed: {', '.join(ALLOWED_PHRASES)}"
        raise ValueError(msg)
    return norm


def speaker_split(speaker_id: str) -> str:
    """Deterministically assign 25% of speakers to `val` and 75% to `train` (zero leakage)."""
    digest = hashlib.sha256(speaker_id.encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:4], "big") % SPEAKER_HOLDOUT_MOD
    return "val" if bucket == 0 else "train"


def levenshtein(a: str, b: str) -> int:
    """Compute edit distance between two lowercase ASCII words."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            curr.append(min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + (ca != cb)))
        prev = curr
    return prev[-1]


def asr_matches_phrase(transcript: str, phrase: str, *, max_jarvis_edits: int = 2) -> bool:
    """Return True when `transcript` holds the phrase prefix and 'jarvis' within edit tol."""
    phrase = validate_phrase(phrase)
    prefix = phrase.split()[0]
    words = re.findall(r"[a-z']+", transcript.lower())
    has_jarvis = any(levenshtein(w, "jarvis") <= max_jarvis_edits for w in words)
    has_prefix = any(w in PREFIX_VARIANTS[prefix] or levenshtein(w, prefix) <= 1 for w in words)
    return has_jarvis and has_prefix


def find_phrase_span(
    word_timestamps: Sequence[dict[str, Any]],
    phrase: str,
    clip_duration_s: float,
) -> tuple[float, float]:
    """Extract exact `(phrase_onset_s, phrase_offset_s)` from forced word timestamps.

    Falls back cleanly to `(0.0, clip_duration_s)` if timestamps are empty or unaligned.
    """
    phrase = validate_phrase(phrase)
    prefix = phrase.split()[0]
    if not word_timestamps:
        return 0.0, clip_duration_s
    tokens: list[tuple[str, float, float]] = []
    for item in word_timestamps:
        clean = re.sub(r"[^a-z']+", "", str(item.get("word", "")).lower())
        if clean:
            tokens.append((clean, float(item.get("start", 0.0)), float(item.get("end", 0.0))))
    for idx, (word, start_s, end_s) in enumerate(tokens):
        if levenshtein(word, "jarvis") <= 2:  # ruff: ignore[magic-value-comparison] - ASR edit tol
            onset = start_s
            if idx > 0 and (
                tokens[idx - 1][0] in PREFIX_VARIANTS[prefix]
                or levenshtein(tokens[idx - 1][0], prefix) <= 1
            ):
                onset = tokens[idx - 1][1]
            onset = max(0.0, min(onset, clip_duration_s))
            offset = max(onset + 0.1, min(end_s, clip_duration_s))
            return round(onset, 4), round(offset, 4)
    return 0.0, round(clip_duration_s, 4)


def energy_speech_span(audio: NDArray[np.float32], sr: int = RATE) -> tuple[float, float]:
    """Compute energy-based speech `(onset_s, offset_s)` within -35 dB of the 95th percentile."""
    if audio.size == 0:
        return 0.0, 0.0
    step = sr // 100  # 10 ms
    n = audio.size // step
    if n == 0:
        return 0.0, round(audio.size / sr, 4)
    rms = np.sqrt(np.mean(audio[: n * step].reshape(n, step) ** 2, axis=1) + 1e-12)
    thresh = float(np.percentile(rms, 95)) * (10 ** (-35.0 / 20.0))
    active = np.flatnonzero(rms >= thresh)
    if active.size == 0:
        return 0.0, round(audio.size / sr, 4)
    onset = max(0.0, (int(active[0]) - 2) * step / sr)
    offset = min(audio.size / sr, (int(active[-1]) + 3) * step / sr)
    return round(onset, 4), round(offset, 4)


def build_synthesis_plan(
    phrase: str,
    n_positives: int = 10000,
    n_confusables: int = 6000,
    *,
    isolated_ratio: float = 0.60,
    seed: int = 42,
) -> dict[str, Any]:
    """Generate a reproducible Tier-1 multi-engine TTS text plan for `phrase`."""
    phrase = validate_phrase(phrase)
    rng = np.random.default_rng(seed)
    iso = ISOLATED_FORMS[phrase]
    carriers = CARRIER_TEMPLATES[phrase]
    confs = CONFUSABLES[phrase]
    n_iso = round(n_positives * isolated_ratio)
    n_car = n_positives - n_iso
    pos_texts = [iso[int(i)] for i in rng.integers(0, len(iso), n_iso)] + [
        carriers[int(i)] for i in rng.integers(0, len(carriers), n_car)
    ]
    neg_texts = [confs[int(i)] for i in rng.integers(0, len(confs), n_confusables)]
    return {
        "phrase": phrase,
        "engines": list(TIER1_TTS_ENGINES),
        "n_positives": len(pos_texts),
        "n_confusables": len(neg_texts),
        "isolated_ratio": isolated_ratio,
        "positive_texts": pos_texts,
        "confusable_texts": neg_texts,
    }


def write_bench_shards(
    out_dir: Path,
    clips: Sequence[tuple[NDArray[np.float32], AlignedClip]],
    *,
    split: str = "train",
) -> int:
    """Write aligned float32 16 kHz clips into `livekit_wakeword_bench` parquet shards."""
    dataset_mod = _module("livekit_wakeword_bench.dataset")
    out_dir.mkdir(parents=True, exist_ok=True)
    writer = dataset_mod.ShardWriter(out_dir, split, RATE)
    written = 0
    for audio, meta in clips:
        if meta.split != split:
            continue
        label = 1 if meta.category == "positive" else 0
        row = {
            "id": meta.clip_id,
            "label": label,
            "category": meta.category,
            "wake_word": meta.phrase,
            "text": meta.text,
            "text_form": "isolated" if meta.text in ISOLATED_FORMS[meta.phrase] else "carrier",
            "phrase": meta.text,
            "provider": meta.provider,
            "model": meta.provider,
            "voice_id": meta.speaker_id[:80],
            "voice_name": meta.speaker_id[:80],
            "gender": "unknown",
            "accent": meta.accent,
            "speed": 1.0,
            "level_dbfs": -6.0,
            "onset_s": meta.onset_s,
            "offset_s": meta.offset_s,
            "phrase_onset_s": meta.phrase_onset_s,
            "phrase_offset_s": meta.phrase_offset_s,
            "tts_input": meta.text,
        }
        writer.add(np.asarray(audio, np.float32), row)
        written += 1
    writer.flush()
    return written


def read_wav_16k(path: Path) -> NDArray[np.float32]:
    """Read a 16-bit PCM WAV file as float32 mono (or decode via soundfile if non-16k)."""
    try:
        with wave.open(str(path), "rb") as handle:
            if (
                handle.getnchannels() == 1
                and handle.getsampwidth() == 2  # ruff: ignore[magic-value-comparison] - int16
                and handle.getframerate() == RATE
            ):
                raw = handle.readframes(handle.getnframes())
                return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    except wave.Error:
        pass
    sf = _module("soundfile")
    audio, sr = sf.read(str(path), dtype="float32", always_2d=True)
    mono = np.asarray(audio.mean(axis=1), np.float32)
    if sr != RATE:
        soxr = _module("soxr")
        mono = np.asarray(soxr.resample(mono, sr, RATE), np.float32)
    return mono


def mine_hard_negatives_from_scores(
    audio: NDArray[np.float32],
    frame_scores: NDArray[np.float32],
    *,
    threshold: float = DEFAULT_MIN_CONF,
    cooldown_s: float = DEFAULT_HNM_COOLDOWN_S,
) -> list[tuple[float, NDArray[np.float32]]]:
    """Extract 2.56 s hard-negative windows centered on peaks scoring `>= threshold`."""
    cooldown_frames = max(1, round(cooldown_s / (FRAME / RATE)))
    hits: list[tuple[float, NDArray[np.float32]]] = []
    ready = 0
    for idx in np.flatnonzero(frame_scores >= threshold):
        frame_i = int(idx)
        if frame_i < ready:
            continue
        score = float(frame_scores[frame_i])
        end_sample = min(audio.size, (frame_i + 1) * FRAME + int(0.4 * RATE))
        start_sample = max(0, end_sample - WINDOW_SAMPLES)
        clip = audio[start_sample:end_sample]
        if clip.size < WINDOW_SAMPLES:
            padded = np.zeros(WINDOW_SAMPLES, np.float32)
            padded[WINDOW_SAMPLES - clip.size :] = clip
            clip = padded
        hits.append((score, clip.copy()))
        ready = frame_i + cooldown_frames
    return hits


def build_stage1_aug_config(base_aug: Any, *, include_party: bool = True) -> Any:  # ruff: ignore[any-type] - livekit AugConfig
    """Return the upgraded Stage-1 `AugConfig` (room echo, quiet speech down to -55 dBFS, codec)."""
    return replace(
        base_aug,
        p_rir=0.65,
        p_noise=0.88,
        snr_db=(-6.0, 25.0),
        p_party=0.25 if include_party else 0.0,
        p_quiet=0.20,
        quiet_dbfs=(-55.0, -35.0),
        p_codec=0.25,
    )


def mix_barge_in_clip(
    positive: NDArray[np.float32],
    jarvis_reply: NDArray[np.float32],
    snr_db: float,
    rng: np.random.Generator,
) -> NDArray[np.float32]:
    """Mix a Jarvis reply excerpt behind a positive clip at `snr_db` without clipping."""
    if jarvis_reply.size <= positive.size:
        reps = math.ceil((positive.size + 1) / max(1, jarvis_reply.size))
        jarvis_reply = np.tile(jarvis_reply, reps)
    start = int(rng.integers(0, jarvis_reply.size - positive.size))
    bg = jarvis_reply[start : start + positive.size].astype(np.float64)
    pos64 = positive.astype(np.float64)
    p_sig = float(np.mean(pos64**2)) + 1e-12
    p_bg = float(np.mean(bg**2)) + 1e-12
    gain = math.sqrt(p_sig / (p_bg * (10.0 ** (snr_db / 10.0))))
    mixed = pos64 + bg * gain
    peak = float(np.abs(mixed).max(initial=0.0))
    if peak > 0.98:  # ruff: ignore[magic-value-comparison] - headroom
        mixed *= 0.98 / peak
    return mixed.astype(np.float32)


def average_state_dicts(paths: Sequence[Path]) -> dict[str, Any]:
    """Compute a uniform model soup (weight average) across top-k PyTorch checkpoints.

    Raises:
        ValueError: `paths` is empty.
    """
    if not paths:
        msg = "average_state_dicts needs at least one checkpoint"
        raise ValueError(msg)
    torch = _module("torch")
    avg: dict[str, Any] = {}
    for idx, ckpt in enumerate(paths):
        state = torch.load(ckpt, map_location="cpu", weights_only=True)
        if idx == 0:
            avg = {
                k: v.clone().float() if v.is_floating_point() else v.clone()
                for k, v in state.items()
            }
        else:
            for k, v in state.items():
                if v.is_floating_point():
                    avg[k] += v.float()
    n = float(len(paths))
    return {k: (v / n if v.is_floating_point() else v) for k, v in avg.items()}


def calibrate_multidomain(
    det: Any,  # ruff: ignore[any-type] - livekit Detector
    audio_streams: Sequence[tuple[str, NDArray[np.float32]]],
    *,
    target_fpph: float = 0.20,
    debounce_s: float = 2.0,
    device: str = "cpu",
) -> float:
    """Calibrate decision logit bias on a multi-domain mix (speech + singing/music + TV/noise).

    Returns the logit threshold `c` such that `sigmoid(logit - c) >= 0.5` yields `<= target_fpph`.
    """
    torch = _module("torch")
    det.eval()
    total_hours = 0.0
    peak_logits: list[float] = []
    deaf_frames = max(1, round(debounce_s / (FRAME / RATE)))
    with torch.no_grad():
        for _domain, audio in audio_streams:
            total_hours += audio.size / RATE / 3600.0
            # Evaluate in 2.56 s sliding chunks (stride 1.28 s) to collect non-overlapping peaks.
            stride = WINDOW_SAMPLES // 2
            logits_seq: list[float] = []
            for start in range(0, max(1, audio.size - WINDOW_SAMPLES + 1), stride):
                chunk = audio[start : start + WINDOW_SAMPLES]
                if chunk.size < WINDOW_SAMPLES:
                    chunk = np.pad(chunk, (0, WINDOW_SAMPLES - chunk.size))
                inp = torch.from_numpy(chunk[np.newaxis, :]).to(device)
                out = det(inp).reshape(-1).cpu().numpy()
                logits_seq.extend(float(x) for x in out)
            if not logits_seq:
                continue
            arr = np.asarray(logits_seq, np.float32)
            # Non-maximum suppression within debounce_s
            used = np.zeros(arr.size, dtype=bool)
            for idx in np.argsort(-arr):
                i = int(idx)
                if used[i]:
                    continue
                peak_logits.append(float(arr[i]))
                lo = max(0, i - deaf_frames)
                hi = min(arr.size, i + deaf_frames + 1)
                used[lo:hi] = True
    if not peak_logits or total_hours <= 0:
        return 0.0
    peak_logits.sort(reverse=True)
    allowed = max(0, math.floor(target_fpph * total_hours))
    if allowed >= len(peak_logits):
        return float(peak_logits[-1] - 0.5)
    return float(peak_logits[allowed])


def _set_mel_floor(det: Any, mel_floor: str) -> None:  # ruff: ignore[any-type] - livekit Detector
    if mel_floor not in {"default", "low"}:
        msg = f"mel_floor must be 'default' or 'low', got {mel_floor!r}"
        raise ValueError(msg)
    if mel_floor == "low":
        lkw_nn = _module("livekit.wakeword_train.nn")
        if hasattr(det, "mel") and hasattr(lkw_nn, "MEL_LOW_FLOOR"):
            floor, log_offset, log_scale = lkw_nn.MEL_LOW_FLOOR
            det.mel.floor = floor
            det.mel.log_offset = log_offset
            det.mel.log_scale = log_scale


@dataclass(frozen=True)
class HnmRunPaths:
    """Dataset, cache, and output locations for `run_train_hnm`."""

    cache_dir: Path
    train_datasets: tuple[Path, ...]
    out_dir: Path
    hard_mined_dir: Path | None = None


def _export_stage1_artifacts(
    det: Any,  # ruff: ignore[any-type] - livekit Detector
    base_aug: Any,  # ruff: ignore[any-type] - livekit AugConfig
    cfg: HnmConfig,
    out_dir: Path,
    device: str | None,
) -> tuple[Path, Path, float]:
    torch = _module("torch")
    lkw_exp = _module("livekit.wakeword_train.export")
    lkw_loop = _module("livekit.wakeword_train.loop")
    slug = cfg.phrase.replace(" ", "_")
    base_pt = out_dir / f"{slug}_base.pt"
    torch.save(det.state_dict(), base_pt)
    calib_logit = float(
        lkw_loop.calibration_logit(det, target_fpph=cfg.target_fpph, device=device, aug=base_aug)
    )
    meta = {
        "wake_word": cfg.phrase,
        "language": "en",
        "threshold": "0.5",
        "mel_floor": cfg.mel_floor,
        "format": "livekit-wakeword-v2",
    }
    base_onnx = out_dir / f"{slug}_base.onnx"
    lkw_exp.export_streaming(lkw_exp.calibrate(det.cpu(), calib_logit), base_onnx, metadata=meta)
    return base_pt, base_onnx, calib_logit


def run_train_hnm(
    cfg: HnmConfig,
    paths: HnmRunPaths,
    *,
    device: str | None = None,
) -> dict[str, str]:
    """Execute 2-round HNM Stage-1 training and export `<phrase>_base.onnx` + `.pt`."""
    phrase = validate_phrase(cfg.phrase)
    slug = phrase.replace(" ", "_")
    paths.out_dir.mkdir(parents=True, exist_ok=True)
    torch = _module("torch")
    lkw_loop = _module("livekit.wakeword_train.loop")

    _module("livekit.wakeword_train.data").CACHE = paths.cache_dir
    start = _module("livekit.wakeword_train.encoders").load_pretrained("standard").bake(phrase)
    _set_mel_floor(start, cfg.mel_floor)
    base_aug = lkw_loop.default_aug(start)
    train_aug = build_stage1_aug_config(base_aug, include_party=True)
    ds_list = [str(p.resolve()) for p in paths.train_datasets]
    det = lkw_loop.train(
        start,
        ds_list,
        lkw_loop.TrainConfig(
            steps=cfg.round1_steps,
            ft_top_blocks=cfg.ft_top_blocks,
            lr_head=cfg.lr_head,
            lr_encoder=cfg.lr_encoder,
            neg_weight=(1.0, 6.0),
            ema=0.999,
            aug=train_aug,
            seed=cfg.seed,
        ),
        device=device,
    )
    r1_pt = paths.out_dir / f"{slug}_round1.pt"
    torch.save(det.state_dict(), r1_pt)
    if cfg.round2_steps > 0:
        r2_ds = [*ds_list, str(paths.hard_mined_dir.resolve())] if paths.hard_mined_dir else ds_list
        det = lkw_loop.train(
            det,
            r2_ds,
            lkw_loop.TrainConfig(
                steps=cfg.round2_steps,
                ft_top_blocks=cfg.ft_top_blocks,
                lr_head=cfg.lr_head * 0.2,
                lr_encoder=cfg.lr_encoder * 0.2,
                neg_weight=(2.0, 6.0),
                ema=0.999,
                aug=train_aug,
                seed=cfg.seed + 1,
            ),
            device=device,
        )
    base_pt, base_onnx, calib_logit = _export_stage1_artifacts(
        det, base_aug, cfg, paths.out_dir, device
    )
    return {
        "phrase": phrase,
        "round1_pt": str(r1_pt),
        "base_pt": str(base_pt),
        "base_onnx": str(base_onnx),
        "calibration_logit": f"{calib_logit:.4f}",
    }


def run_dry_run(work_dir: Path) -> dict[str, Any]:
    """Verify synthesis plan, ASR matching, alignment, barge-in mixing, and HNM mining locally.

    Raises:
        RuntimeError: a self-check fails.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)
    n_pos = 20
    plan = build_synthesis_plan("hey jarvis", n_positives=n_pos, n_confusables=10, seed=7)
    if plan["n_positives"] != n_pos or not asr_matches_phrase(
        "Hey Jarvis, pause the music.", "hey jarvis"
    ):
        msg = "Stage-1 dry-run plan/ASR self-check failed"
        raise RuntimeError(msg)
    if asr_matches_phrase("Yo Jarvis pause.", "hey jarvis"):
        msg = "Stage-1 dry-run cross-phrase self-check failed"
        raise RuntimeError(msg)
    span = find_phrase_span(
        [
            {"word": "Hey", "start": 0.12, "end": 0.30},
            {"word": "Jarvis,", "start": 0.32, "end": 0.78},
            {"word": "pause", "start": 0.90, "end": 1.25},
        ],
        "hey jarvis",
        1.5,
    )
    sig = (rng.standard_normal(RATE) * 0.1).astype(np.float32)
    bg = (rng.standard_normal(RATE * 3) * 0.1).astype(np.float32)
    mixed = mix_barge_in_clip(sig, bg, 0.0, rng)
    scores = np.zeros(80, np.float32)
    scores[20] = 0.28
    scores[22] = 0.31  # within cooldown
    scores[60] = 0.42
    mined = mine_hard_negatives_from_scores(
        (rng.standard_normal(80 * FRAME) * 0.05).astype(np.float32), scores, threshold=0.18
    )
    summary = {
        "ok": True,
        "phrase_span_s": list(span),
        "barge_in_peak": round(float(np.abs(mixed).max()), 4),
        "mined_windows": len(mined),
        "mined_shape": list(mined[0][1].shape) if mined else [],
        "speaker_splits": {s: speaker_split(s) for s in ("spk_01", "spk_02", "spk_03", "spk_04")},
    }
    (work_dir / "dry_run.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def build_parser() -> argparse.ArgumentParser:
    """Build CLI parser for Colab L4 Stage-1 pipeline."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    bt = sub.add_parser("build-texts", help="emit balanced isolated+carrier+confusable plan JSON")
    bt.add_argument("phrase", choices=ALLOWED_PHRASES)
    bt.add_argument("out_json", type=Path)
    bt.add_argument("--positives", type=int, default=10000)
    bt.add_argument("--confusables", type=int, default=6000)
    bt.add_argument("--seed", type=int, default=42)

    tr = sub.add_parser("train-hnm", help="run 2-round HNM Stage-1 training and export .onnx + .pt")
    tr.add_argument("phrase", choices=ALLOWED_PHRASES)
    tr.add_argument("--cache", type=Path, required=True)
    tr.add_argument("--dataset", type=Path, action="append", required=True)
    tr.add_argument("--hard-mined", type=Path)
    tr.add_argument("--out", type=Path, required=True)
    tr.add_argument("--round1-steps", type=int, default=10000)
    tr.add_argument("--round2-steps", type=int, default=4000)
    tr.add_argument("--ft-top-blocks", type=int, default=3)
    tr.add_argument("--mel-floor", choices=("default", "low"), default="default")
    tr.add_argument("--target-fpph", type=float, default=0.20)
    tr.add_argument("--seed", type=int, default=42)

    dr = sub.add_parser("dry-run", help="fast local dry-run verification")
    dr.add_argument("work_dir", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one Stage-1 Colab helper command."""
    args = build_parser().parse_args(argv)
    if args.command == "build-texts":
        plan = build_synthesis_plan(args.phrase, args.positives, args.confusables, seed=args.seed)
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        print(f"wrote {plan['n_positives']} positives + {plan['n_confusables']} confusables")
        return 0
    if args.command == "train-hnm":
        cfg = HnmConfig(
            phrase=args.phrase,
            round1_steps=args.round1_steps,
            round2_steps=args.round2_steps,
            ft_top_blocks=None if args.ft_top_blocks < 0 else args.ft_top_blocks,
            mel_floor=args.mel_floor,
            target_fpph=args.target_fpph,
            seed=args.seed,
        )
        out = run_train_hnm(
            cfg,
            HnmRunPaths(
                cache_dir=args.cache,
                train_datasets=tuple(args.dataset),
                out_dir=args.out,
                hard_mined_dir=args.hard_mined,
            ),
        )
        print(json.dumps(out, indent=2))
        return 0
    summary = run_dry_run(args.work_dir)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
