"""Pocket TTS reference encoder and prompt selector (Mimi 24 kHz codec -> `.npz` voice)."""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING

import numpy as np
import onnxruntime as ort

from jarvis_host.audio.base import quiet_session_options
from jarvis_host.cloning.fit import (
    DEV_VAL_LINES,
    HEARD,
    TEST_LINES,
    TEST_SEEDS,
    Mark,
    intonation_score,
)
from jarvis_host.cloning.judges import (
    Acoustics,
    acoustics,
    mean_spectrum,
    spectral_distance,
    unit,
    voiced,
)
from jarvis_host.cloning.recordings import PEAK_LIMIT, at_16k, quiet_cut
from jarvis_host.cloning.voice import FADE_MS, REF_LEVEL_DB, THREADS, fade_edges

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis_host.cloning.judges import Judges
    from jarvis_host.cloning.recordings import Clip
    from jarvis_host.pocket_tone import Tone
    from jarvis_host.pockettts import PocketTTS

log = logging.getLogger(__name__)

MIMI_ENCODER = "mimi_encoder.onnx"
POCKET_RATE = 24000
PROMPT_S = 10.0  # default audio prompt duration encoded into voice_embeddings
PROMPT_GAP_S = 0.12  # natural pause between concatenated prompt clips
_SPEAKER_CACHE_MAX = 16
_MIN_CANDIDATE_DELTA_S = 1.5
_ALT_WINDOW_MIN_CLIPS = 8


def resample_24k(samples: NDArray[np.float32], rate: int) -> NDArray[np.float32]:
    """Return `samples` resampled to 24 kHz with a high-stopband Kaiser-windowed sinc filter."""
    divisor = math.gcd(rate, POCKET_RATE)
    down, up = rate // divisor, POCKET_RATE // divisor
    if down == up:
        return samples.astype(np.float32, copy=False)
    lobes, beta = 32, 12.0
    base = min(down, up) * 0.9475937167399596
    width = math.ceil(lobes * down / base)
    position = np.arange(-width, width + down) / down
    t = np.clip((-np.arange(up)[:, None] / up + position) * base, -lobes, lobes)
    window = np.i0(beta * np.sqrt(1.0 - (t / lobes) ** 2)) / np.i0(beta)
    taps = (np.sinc(t) * window * (base / down)).astype(np.float32)
    padded = np.pad(samples.astype(np.float32, copy=False), (width, width + down))
    frames = np.lib.stride_tricks.sliding_window_view(padded, taps.shape[1])[::down]
    return (frames @ taps.T).reshape(-1)[: math.ceil(up * len(samples) / down)]


class PocketEncoder:
    """Encodes clean reference speech clips into Pocket TTS Mimi `voice_embeddings`."""

    def __init__(self, model_dir: Path) -> None:
        """Load `mimi_encoder.onnx` from `model_dir`."""
        super().__init__()
        self._session = ort.InferenceSession(
            str(model_dir / MIMI_ENCODER),
            quiet_session_options(THREADS),
            providers=["CPUExecutionProvider"],
        )

    def encode_wav(
        self,
        samples: NDArray[np.float32],
        rate: int,
        *,
        level_db: float | None = REF_LEVEL_DB,
    ) -> NDArray[np.float32]:
        """Encode mono `samples` at `rate` into `(1, T, 1024)` float32 Mimi voice embeddings."""
        wav = resample_24k(samples, rate)
        if level_db is not None and wav.size:
            rms = float(np.sqrt((wav**2).mean()))
            if rms > 0.0:
                wav = wav.copy()
                wav *= np.float32(10.0 ** (level_db / 20.0) / rms)
        peak = float(np.abs(wav).max()) if wav.size else 0.0
        if peak > PEAK_LIMIT:
            wav = wav.copy()
            wav *= np.float32(PEAK_LIMIT / peak)
        out = self._session.run(None, {"audio": wav[None, None, :].astype(np.float32)})[0]
        return np.asarray(out, dtype=np.float32)

    @staticmethod
    def _fit_segment(
        seg: NDArray[np.float32], total: int, limit: int, gap_len: int, *, has_used: bool
    ) -> NDArray[np.float32] | None:
        budget = limit - total - (gap_len if has_used else 0)
        if len(seg) <= budget:
            return seg
        if has_used and (total >= int(0.75 * limit) or budget < POCKET_RATE):
            return None
        # Leave the next word out when the budget would end part-way through it.
        earliest = max(POCKET_RATE if has_used else 2 * POCKET_RATE, int(0.75 * budget))
        cut = quiet_cut(seg[:budget], POCKET_RATE, budget, earliest, budget)
        return fade_edges(seg[:cut], POCKET_RATE, FADE_MS)

    @classmethod
    def build_prompt(
        cls,
        clips: Sequence[Clip],
        *,
        max_s: float = PROMPT_S,
        gap_s: float = PROMPT_GAP_S,
    ) -> tuple[NDArray[np.float32], list[Clip]]:
        """Concatenate clips in order up to `max_s` seconds with soft cosine splice fades.

        Raises:
            ValueError: There are no clips to build a prompt from.
        """
        if not clips:
            msg = "no recordings to make a Pocket TTS voice from"
            raise ValueError(msg)
        limit = max(int(2.0 * POCKET_RATE), int(max_s * POCKET_RATE))
        gap = np.zeros(int(gap_s * POCKET_RATE), dtype=np.float32)
        parts: list[NDArray[np.float32]] = []
        used: list[Clip] = []
        total = 0
        for clip in clips:
            raw = fade_edges(resample_24k(clip.samples, clip.rate), POCKET_RATE, FADE_MS)
            if not raw.size:
                continue
            seg = cls._fit_segment(raw, total, limit, len(gap), has_used=bool(used))
            if seg is None:
                break
            if parts:
                parts.append(gap)
                total += len(gap)
            parts.append(seg)
            used.append(clip._replace(samples=seg, rate=POCKET_RATE))
            total += len(seg)
            if total >= limit:
                break
        if not parts:
            msg = "no usable audio in recordings"
            raise ValueError(msg)
        return np.concatenate(parts), used

    def voice(
        self, clips: Sequence[Clip], *, max_s: float = PROMPT_S
    ) -> tuple[NDArray[np.float32], list[Clip]]:
        """Build a prompt from `clips` and return `(voice_embeddings, used_clips)`."""
        wav, used = self.build_prompt(clips, max_s=max_s)
        # Quantize before calibration too, so the selected levels survive serialization.
        emb = self.encode_wav(wav, POCKET_RATE).astype(np.float16).astype(np.float32)
        return emb, used


def pocket_speaker(  # ruff: ignore[too-many-parameters] - saved Pocket inference settings
    model_dir: Path,
    *,
    temperature: float | None = None,
    lsd_steps: int | None = None,
    precision: str | None = None,
    gain_db: float | None = None,
    tone: Tone | None = None,
) -> Callable[[NDArray[np.float32], str, int], NDArray[np.float32]]:
    """Return `(voice_embeddings, text, seed) -> float32 24 kHz audio` with cached KV prefill."""
    from jarvis_host.pockettts import PocketTTS

    cache: dict[tuple[tuple[int, ...], bytes], PocketTTS] = {}

    def speak(emb: NDArray[np.float32], text: str, seed: int) -> NDArray[np.float32]:
        key = (emb.shape, emb.tobytes())
        tts = cache.get(key)
        if tts is None:
            if len(cache) >= _SPEAKER_CACHE_MAX:
                cache.clear()
            tts = PocketTTS(
                model_dir,
                emb,
                gain_db=gain_db,
                tone=tone,
                temperature=temperature,
                lsd_steps=lsd_steps,
                precision=precision,
            )
            cache[key] = tts
        return tts.synthesize(text, seed=seed).astype(np.float32) / np.float32(32768.0)

    return speak


def _candidate_subsets(
    heard: Sequence[Clip], prompt_s: float
) -> list[tuple[str, list[Clip], float]]:
    """Generate diverse high-quality prompt candidates from `heard` without touching `held`."""
    candidates: list[tuple[str, list[Clip], float]] = [
        (f"top_{prompt_s:g}s", list(heard), prompt_s),
    ]
    short_s = max(5.0, round(prompt_s * 0.7, 1))
    long_s = min(16.0, round(prompt_s * 1.4, 1))
    if abs(short_s - prompt_s) >= _MIN_CANDIDATE_DELTA_S:
        candidates.append((f"top_{short_s:g}s", list(heard), short_s))
    if abs(long_s - prompt_s) >= _MIN_CANDIDATE_DELTA_S:
        candidates.append((f"top_{long_s:g}s", list(heard), long_s))
    # Prefer longer continuous utterances (fewer splices -> smoother Mimi attention).
    long_first = sorted(heard[: min(24, len(heard))], key=lambda c: -c.seconds)
    candidates.append((f"longest_{prompt_s:g}s", long_first, prompt_s))
    if len(heard) >= _ALT_WINDOW_MIN_CLIPS:
        candidates.append((f"alt_window_{prompt_s:g}s", list(heard[2:]), prompt_s))
    return candidates


def _score_pocket_candidate(  # ruff: ignore[too-many-locals] - speaker, MOS and acoustic metrics
    judges: Judges,
    takes: Sequence[NDArray[np.float32]],
    target: Sequence[NDArray[np.float32]],
    ref_ac: Acoustics,
) -> float:
    cam_embs, res_embs, utms, dnss, f0s, hnrs, ltass = [], [], [], [], [], [], []
    iqrs: list[float] = []
    for take in takes:
        w16 = at_16k(take, POCKET_RATE)
        v16 = voiced(take, POCKET_RATE)
        cam_embs.append(judges.match[0](v16))
        res_embs.append(judges.match[1](v16))
        utms.append(judges.natural(w16))
        dnss.append(judges.noise(w16)[2])
        ac = acoustics(take, POCKET_RATE)
        if ac.f0_med > 0:
            f0s.append(ac.f0_med)
            iqrs.append(ac.f0_iqr_st)
        hnrs.append(ac.hnr)
        ltass.append(ac.ltas)
    cam_c = float(unit(np.stack(cam_embs).mean(axis=0)) @ target[0])
    res_c = float(unit(np.stack(res_embs).mean(axis=0)) @ target[1])
    f0_med = float(np.median(f0s)) if f0s else ref_ac.f0_med
    f0_dst = (
        float(12.0 * math.log2(max(f0_med, 1.0) / max(ref_ac.f0_med, 1.0)))
        if ref_ac.f0_med > 0
        else 0.0
    )
    ltas_dist = spectral_distance(mean_spectrum(ltass), ref_ac.ltas)
    spk = 0.5 * (cam_c + res_c) + 0.30 * min(cam_c, res_c)
    nat = 0.18 * min(4.45, float(np.mean(utms))) + 0.06 * min(4.15, float(np.min(utms)))
    nat += 0.05 * min(3.75, float(np.mean(dnss)))
    expr = 0.015 * min(13.5, float(np.median(hnrs)))
    expr += intonation_score(float(np.median(iqrs)) if iqrs else 0.0, ref_ac.f0_iqr_st)
    return spk + nat + expr - 0.02 * (max(0.0, abs(f0_dst) - 0.25) ** 2) - 0.015 * ltas_dist


def pick_prompt(  # ruff: ignore[too-many-locals, too-many-parameters] - candidate prompt search
    heard: Sequence[Clip],
    held: Sequence[Clip],
    encoder: PocketEncoder,
    judges: Judges,
    model_dir: Path,
    *,
    prompt_s: float = PROMPT_S,
    temperature: float | None = None,
    lsd_steps: int | None = None,
    precision: str | None = None,
) -> tuple[NDArray[np.float32], list[Clip], Mark]:
    """Select the best Pocket TTS prompt from `heard`, then score it once on `held`.

    Raises:
        ValueError: No prompt produced a usable score.
    """
    tgt_clips = heard[:HEARD]
    real_heard = [voiced(c.samples, c.rate) for c in tgt_clips]
    target = [model.together(real_heard) for model in judges.match]
    ref_acs = [acoustics(c.samples, c.rate) for c in tgt_clips[:20]]
    ref_ac = Acoustics(
        f0_med=float(np.median([a.f0_med for a in ref_acs if a.f0_med > 0] or [0.0])),
        f0_iqr_st=float(np.median([a.f0_iqr_st for a in ref_acs if a.f0_med > 0] or [0.0])),
        hnr=float(np.median([a.hnr for a in ref_acs])),
        ltas=mean_spectrum([a.ltas for a in ref_acs]),
    )
    speak = pocket_speaker(
        model_dir, temperature=temperature, lsd_steps=lsd_steps, precision=precision
    )
    best_score = -1e9
    best_emb: NDArray[np.float32] | None = None
    best_used: list[Clip] = []
    seen: set[bytes] = set()
    for label, subset, dur in _candidate_subsets(heard, prompt_s):
        emb, used = encoder.voice(subset, max_s=dur)
        # Score exactly what the compact archive will store. Short archives can yield
        # identical prompts for several window lengths.
        packed = emb.astype(np.float16)
        key = packed.tobytes()
        if key in seen:
            continue
        seen.add(key)
        emb = packed.astype(np.float32)
        takes = [speak(emb, line, seed) for seed in (100, 101) for line in DEV_VAL_LINES]
        score = _score_pocket_candidate(judges, takes, target, ref_ac)
        log.info("pocket candidate %s (%d clips, %.1fs): obj=%.4f", label, len(used), dur, score)
        if math.isfinite(score) and score > best_score:
            best_score = score
            best_emb = emb
            best_used = used
    if best_emb is None:
        msg = "no prompt produced a finite quality score"
        raise ValueError(msg)
    takes = [speak(best_emb, line, seed) for seed in TEST_SEEDS for line in TEST_LINES]
    said = [voiced(take, POCKET_RATE) for take in takes]
    real_held = [voiced(c.samples, c.rate) for c in held]
    close = [
        float(model.together(said) @ model.together(real_held))
        for model in (*judges.match, judges.referee)
    ]
    natural = float(np.mean([judges.natural(at_16k(take, POCKET_RATE)) for take in takes]))
    return best_emb, best_used, Mark(float(np.mean(close[:-1])), close[-1], natural)
