"""Brings a cloned voice closer to the person than the encoder alone gets it.

Two steps, both judged on good recordings kept out of the voice (`Trial`). `pick` makes a voice
from the best sounding shares of an archive and keeps the closest. `fit` then searches around it
with CMA-ES over an orthonormalized on-manifold basis (own mixes, acoustic perturbations and
stock voices), optimizing balanced speaker similarity, naturalness, clarity, pitch/intonation and
full-band spectral match, followed by optional Stage 2 per-token and duration-style refinement.
"""

from __future__ import annotations

import logging
import math
import time
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

import numpy as np

from jarvis_host.cloning.judges import (
    Acoustics,
    acoustics,
    best_first,
    best_first_curated,
    mean_spectrum,
    spectral_distance,
    unit,
    voiced,
)
from jarvis_host.cloning.recordings import at_16k
from jarvis_host.cloning.say import wrong_words
from jarvis_host.cloning.voice import RATE, REFERENCE_S, Style, average
from jarvis_host.pcm import to_int16_rounded

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from numpy.typing import NDArray

    from jarvis_host.cloning.judges import Judges, ParallelJudges
    from jarvis_host.cloning.recordings import Clip
    from jarvis_host.cloning.say import BatchedSpeaker, Hear
    from jarvis_host.cloning.voice import Encoder

    # Speaks a sentence in a voice; the same seed gives the same take.
    type Speak = Callable[[Style, str, int], NDArray[np.float32]]
    type SpeakAny[V] = Callable[[V, str, int], NDArray[np.float32]]

log = logging.getLogger(__name__)

SHARES = (1.0, 0.7, 0.5, 0.3)  # of an archive, best sounding first
LEAST = 12  # with fewer recordings there is nothing to choose from or to keep out
HELD = 24  # recordings kept out to judge by, at most a quarter of them
TIE = 0.01  # a difference in likeness this small is chance
HEARD = 60  # recordings a voice is fitted to, the best sounding ones
# Spoken to judge a voice, and other ones to fit it, so it is not fitted to the test.
TEST_LINES = (
    "The museum closes early on Thursdays, so we should leave before noon.",
    "Honestly, I'm not sure that's a good idea. Are you certain?",
    "The last train leaves from the central station at a quarter past eleven.",
    "She walked across the old wooden bridge and watched the boats drift by.",
)
# Reserved for standalone evaluation, never used by build or gain calibration.
EVAL_LINES = (
    "Our guide pointed out a narrow trail just beyond the waterfall.",
    "Could you bring the blue folder when you come upstairs?",
    "It started raining at half past seven, but the match went ahead.",
    "Wait a moment. I think we left the kitchen window open.",
    "Oh, wonderful! I was hoping you would say that.",
    "Are you absolutely sure we booked the earlier flight?",
    "Sorry, I could only find the smaller suitcase.",
    "I meant the first door on the left, not the last one.",
)
FIT_LINES = (
    "The morning bus was late again, so I walked to the office.",
    "Can you tell me which of these two roads is the shorter one?",
    "I think we should try it once more, and then go home.",
    "Please verify the backup power routing before we begin the next test.",
    "Nothing unusual appeared in the logs overnight, which is encouraging.",
    "A brief pause here should give the thermal sensors time to settle.",
    "That particular calculation requires slightly more precision than usual.",
    "Would you like me to archive the older drafts or leave them untouched?",
    "Conditions remain clear along the coast with gentle winds from the north.",
    "Both secondary channels are synchronized and responding without delay.",
    "It seems the earlier estimate was optimistic by roughly twelve minutes.",
    "Everything has been neatly arranged for your review tomorrow morning.",
)
DEV_VAL_LINES = (
    "The initial readings look promising, though we should double-check the margins.",
    "I have noted your preference and adjusted the default configuration accordingly.",
    "Would it be helpful if I summarized the key differences in a single paragraph?",
    "As expected, the revised sequence completed cleanly on the first attempt.",
)
TEST_SEEDS = range(3)
WORD_CHECKS = tuple((line, 0) for line in TEST_LINES)
FIT_SEED = 100  # each round's takes differ from the last one's, and from the test's
NATURAL_WEIGHT, NATURAL_ENOUGH = 0.18, 4.45
STRAY_WEIGHT = 0.0022  # what it costs to leave the encoder's manifold
OWN_WAYS, STOCK_WAYS = 12, 10  # how many directions `directions` returns
MANIFOLD_WAYS, STOCK_MANIFOLD_WAYS = 30, 14  # orthonormalized style_ttl directions
DP_WAYS = 8  # decoupled duration-predictor style directions
TRIED, KEPT = 20, 10  # CMA-ES population size and parents
FIRST_STEP = 0.45
TARGET_DBFS = -22.04  # Kokoro's median speech level (`tools/voice_loudness.py`)


def speech_dbfs(samples: NDArray[np.float32], rate: int) -> float:
    """Return the active speech RMS level in dBFS (20 ms frames within 40 dB of loudest)."""
    frame = int(rate * 0.02)
    count = len(samples) // frame
    if count == 0:
        return -100.0
    power = (samples[: count * frame].reshape(count, frame) ** 2).mean(axis=1)
    db = 10.0 * np.log10(power + 1e-12)
    kept = power[db >= float(db.max()) - 40.0]
    return float(10.0 * np.log10(float(kept.mean()) + 1e-12))


def calibrate_gain_db[V](
    speak: SpeakAny[V], style: V, target_dbfs: float = TARGET_DBFS, *, rate: int = RATE
) -> float:
    """Return the gain in dB that brings `style` to `target_dbfs` over `TEST_LINES`."""
    levels = [speech_dbfs(speak(style, line, 0), rate) for line in TEST_LINES]
    measured = float(np.median(levels))
    return round(float(np.clip(target_dbfs - measured, -18.0, 12.0)), 2)


class Report(NamedTuple):
    """Single-take live evaluation of a voice on `EVAL_LINES`."""

    match: float
    referee: float
    natural: float
    dbfs: float
    gain_db: float
    wrong: int | None
    ms_per_sentence: float
    rtf: float
    ref_utt_mean: float = 0.0
    natural_min: float = 0.0
    f0_med: float = 0.0
    f0_iqr_st: float = 0.0
    ltas_dist: float = 0.0
    ref_utt_min: float = 0.0
    dnsmos: float = 0.0
    hnr: float = 0.0
    reference_f0: float = 0.0
    reference_iqr: float = 0.0
    wpm: float = 0.0
    clipped_samples: int = 0
    words: int = 0
    cam: float = 0.0
    resnet: float = 0.0


class Mark(NamedTuple):
    """How close a voice came: to the pair it may be fitted to, to the referee, how natural."""

    match: float
    referee: float
    natural: float


@dataclass(frozen=True, slots=True)
class Trial:
    """A person's recordings, split: `heard` a voice is made from, `held` it is judged by."""

    heard: list[Clip]  # the best sounding first
    held: list[Clip]
    judges: Judges
    speak: Speak

    def selection_score(self, style: Style) -> float:
        """Rank candidate shares against the training speaker, leaving the referee out."""
        takes = [voiced(self.speak(style, line, 0), RATE) for line in DEV_VAL_LINES]
        real = [voiced(c.samples, c.rate) for c in self.heard[:HEARD]]
        return float(np.mean([m.together(takes) @ m.together(real) for m in self.judges.match]))

    def mark(self, style: Style) -> Mark:
        """Return how `style` does on sentences and recordings it was not made from."""
        takes = [self.speak(style, line, seed) for seed in TEST_SEEDS for line in TEST_LINES]
        said = [voiced(take, RATE) for take in takes]
        real = [voiced(clip.samples, clip.rate) for clip in self.held]
        close = [
            float(model.together(said) @ model.together(real))
            for model in (*self.judges.match, self.judges.referee)
        ]
        natural = np.mean([self.judges.natural(at_16k(take, RATE)) for take in takes])
        return Mark(float(np.mean(close[:-1])), close[-1], float(natural))


def split(
    clips: Sequence[Clip],
    judges: Judges,
    speak: Speak,
    *,
    speaker_sims: Sequence[float] | None = None,
) -> Trial | None:
    """Return `clips` ranked and split for judging, None when there are too few."""
    if len(clips) < LEAST:
        return None
    qualities = [judges.quality(clip) for clip in clips]
    order = (
        best_first_curated(qualities, speaker_sims, [clip.seconds for clip in clips])
        if speaker_sims is not None
        else best_first(qualities)
    )
    ranked = [clips[i] for i in order]
    heard, held = partition(ranked)
    return Trial(heard, held, judges, speak) if held else None


def partition(ranked: Sequence[Clip]) -> tuple[list[Clip], list[Clip]]:
    """Keep whole source files together when reserving good clips for validation."""
    if len(ranked) < LEAST:
        return list(ranked), []
    groups = [clip.path.resolve() for clip in ranked]
    sizes = Counter(groups)
    order = np.random.default_rng(3).permutation(len(ranked) // 2)
    reserved = set()
    remaining = min(HELD, len(ranked) // 4)
    for i in order:
        key = groups[int(i)]
        if key in reserved:
            continue
        count = sizes[key]
        if count <= remaining:
            reserved.add(key)
            remaining -= count
        if not remaining:
            break
    heard, held = [], []
    for clip, source in zip(ranked, groups, strict=True):
        (held if source in reserved else heard).append(clip)
    return heard, held


def pick(trial: Trial, encoder: Encoder) -> list[Clip]:
    """Return the share of the recordings that makes the closest voice.

    Of shares about equally close the smallest wins: its recordings sound best.
    """
    tried: list[tuple[float, list[Clip]]] = []
    for share in SHARES:
        clips = trial.heard[: max(1, round(len(trial.heard) * share))]
        if tried and sum(clip.seconds for clip in clips) < 3 * REFERENCE_S:
            break  # too little speech left to mix
        score = trial.selection_score(encoder.voice(clips))
        log.info("best %3.0f%% (%d recordings): %.3f", share * 100, len(clips), score)
        tried.append((score, clips))
    top = max(close for close, _ in tried)
    return next(clips for close, clips in reversed(tried) if close >= top - TIE)


def _said(mark: Mark) -> str:
    return f"likeness {mark.match:.3f}, referee {mark.referee:.3f}, natural {mark.natural:.2f}"


def _ways(voices: NDArray[np.float64], most: int) -> NDArray[np.float64]:
    """Return the main directions `voices` differ in, each as long as they commonly differ."""
    _, size, ways = np.linalg.svd(voices - voices.mean(axis=0), full_matrices=False)
    most = min(most, len(voices) - 1)
    return ways[:most] * size[:most, None] / np.sqrt(len(voices))


def directions(mixes: Sequence[Style], stock: Sequence[Style]) -> NDArray[np.float64]:
    """Return what a fit may change: more of the person, how they vary, how other voices do."""
    own = np.array([style.flat for style in mixes])
    others = np.array([style.flat for style in stock])
    more = 0.3 * (own.mean(axis=0) - others.mean(axis=0))
    return np.concatenate([more[None], _ways(own, OWN_WAYS), 0.4 * _ways(others, STOCK_WAYS)])


_MIN_NORM = 1e-9
_SVD_EPS = 1e-7
_TWO_STAGES = 2


def manifold_directions(  # ruff: ignore[too-many-locals] - orthogonalized 3-part SVD basis
    mixes: Sequence[Style],
    tangents: Sequence[Style],
    stock: Sequence[Style],
    *,
    k_manifold: int = MANIFOLD_WAYS,
    k_stock: int = STOCK_MANIFOLD_WAYS,
) -> NDArray[np.float64]:
    """Return an orthonormalized `style_ttl` basis from own, acoustic and stock styles."""
    own = np.array([style.ttl.ravel().astype(np.float64) for style in mixes])
    others = np.array([style.ttl.ravel().astype(np.float64) for style in stock])
    start = own.mean(axis=0)
    more = 0.35 * (start - others.mean(axis=0))
    more_scale = float(np.linalg.norm(more))
    if more_scale < _MIN_NORM:
        return _ways(own, min(k_manifold, len(own) - 1))
    more_dir = more / more_scale

    man_rows = (
        np.vstack([own, np.array([s.ttl.ravel().astype(np.float64) for s in tangents])])
        if tangents
        else own
    )
    man_c = man_rows - start
    man_orth = man_c - np.outer(man_c @ more_dir, more_dir)
    _, s_man, vt_man = np.linalg.svd(man_orth, full_matrices=False)
    km = min(k_manifold, int((s_man > _SVD_EPS).sum()))
    man_dirs = vt_man[:km]
    man_scales = s_man[:km] / math.sqrt(len(man_orth))

    basis_so_far = np.vstack([more_dir[None, :], man_dirs]) if km else more_dir[None, :]
    stk_c = others - others.mean(axis=0)
    stk_orth = stk_c - (stk_c @ basis_so_far.T) @ basis_so_far
    _, s_stk, vt_stk = np.linalg.svd(stk_orth, full_matrices=False)
    ks = min(k_stock, int((s_stk > _SVD_EPS).sum()))
    stk_dirs = vt_stk[:ks]
    stk_scales = 0.55 * s_stk[:ks] / math.sqrt(len(stk_orth))

    parts_dirs = [more_dir[None, :]]
    parts_scales = [np.array([more_scale])]
    if km:
        parts_dirs.append(man_dirs)
        parts_scales.append(man_scales)
    if ks:
        parts_dirs.append(stk_dirs)
        parts_scales.append(stk_scales)
    return np.vstack(parts_dirs) * np.concatenate(parts_scales)[:, None]


def dp_directions(
    mixes: Sequence[Style], stock: Sequence[Style], *, most: int = DP_WAYS
) -> NDArray[np.float64]:
    """Return clean decoupled `style_dp` cadence directions."""
    dp_all = np.vstack(
        [
            np.array([s.dp.ravel().astype(np.float64) for s in mixes]),
            np.array([s.dp.ravel().astype(np.float64) for s in stock]),
        ]
    )
    _, singular, ways = np.linalg.svd(dp_all - dp_all.mean(axis=0), full_matrices=False)
    count = min(most, int((singular > _SVD_EPS).sum()))
    return ways[:count] * (0.25 * singular[:count, None] / math.sqrt(len(dp_all)))


def cma_search(  # ruff: ignore[too-many-locals,too-many-parameters] - canonical CMA-ES parameters
    eval_pop: Callable[[NDArray[np.float64], int], Sequence[float]],
    size: int,
    rounds: int,
    *,
    pop_size: int = TRIED,
    sigma0: float = FIRST_STEP,
    seed: int = 0,
    on_round: Callable[[int, NDArray[np.float64], float], None] | None = None,
) -> NDArray[np.float64]:
    """Return the point in `R^size` that maximizes `eval_pop(population, round)` via CMA-ES.

    Uses mirrored/antithetic sampling, rank-1 and rank-mu covariance updates, and cumulative
    step-size adaptation (CSA).
    """
    rng = np.random.default_rng(seed)
    lam = max(4, pop_size + (pop_size % 2))
    mu = lam // 2
    weights = np.log(mu + 0.5) - np.log(np.arange(1, mu + 1))
    weights /= weights.sum()
    mu_eff = 1.0 / float((weights**2).sum())

    cc = (4.0 + mu_eff / size) / (size + 4.0 + 2.0 * mu_eff / size)
    cs = (mu_eff + 2.0) / (size + mu_eff + 5.0)
    c1 = 2.0 / ((size + 1.3) ** 2 + mu_eff)
    cmu = min(1.0 - c1, 2.0 * (mu_eff - 2.0 + 1.0 / mu_eff) / ((size + 2.0) ** 2 + mu_eff))
    damps = 1.0 + 2.0 * max(0.0, math.sqrt((mu_eff - 1.0) / (size + 1.0)) - 1.0) + cs
    chi_n = math.sqrt(size) * (1.0 - 1.0 / (4.0 * size) + 1.0 / (21.0 * size * size))

    mean = np.zeros(size, dtype=np.float64)
    pc = np.zeros(size, dtype=np.float64)
    ps = np.zeros(size, dtype=np.float64)
    cov = np.eye(size, dtype=np.float64)
    sigma = sigma0

    for gen in range(rounds):
        eigvals, basis = np.linalg.eigh(cov)
        diag = np.sqrt(np.maximum(eigvals, 1e-10))
        invsqrt_c = (basis / diag) @ basis.T

        half = rng.standard_normal((lam // 2, size))
        z_mat = np.concatenate([half, -half], axis=0)
        y_mat = (z_mat * diag) @ basis.T
        x_mat = mean[None, :] + sigma * y_mat

        scores = np.asarray(eval_pop(x_mat, gen), dtype=np.float64)
        y_sel = y_mat[np.argsort(-scores)[:mu]]
        y_w = weights @ y_sel
        mean += sigma * y_w

        ps = (1.0 - cs) * ps + math.sqrt(cs * (2.0 - cs) * mu_eff) * (invsqrt_c @ y_w)
        ps_norm = float(np.linalg.norm(ps))
        hsig = float(
            ps_norm / math.sqrt(1.0 - (1.0 - cs) ** (2 * (gen + 1)))
            < (1.4 + 2.0 / (size + 1.0)) * chi_n
        )
        pc = (1.0 - cc) * pc + hsig * math.sqrt(cc * (2.0 - cc) * mu_eff) * y_w

        cov = (
            (1.0 - c1 - cmu) * cov
            + c1 * (np.outer(pc, pc) + (1.0 - hsig) * cc * (2.0 - cc) * cov)
            + cmu * (y_sel.T * weights) @ y_sel
        )
        cov = 0.5 * (cov + cov.T)
        sigma = float(np.clip(sigma * math.exp((cs / damps) * (ps_norm / chi_n - 1.0)), 0.02, 2.5))
        if on_round is not None:
            on_round(gen, mean, sigma)
    return mean


def search(
    score: Callable[[NDArray[np.float64], int], float], size: int, rounds: int, *, seed: int = 0
) -> NDArray[np.float64]:
    """Return the point of `size` numbers near 0 that `score` (point, round) likes best."""
    return cma_search(
        lambda pop, nth: [score(point, nth) for point in pop],
        size,
        rounds,
        pop_size=16,
        sigma0=0.35,
        seed=seed,
    )


def _wrong_on_test[V](
    speak: SpeakAny[V],
    style: V,
    hear: Hear | None,
    *,
    rate: int = RATE,
    cases: Sequence[tuple[str, int]] = WORD_CHECKS,
) -> tuple[list[NDArray[np.float32]], int | None, float]:
    t0 = time.perf_counter()
    takes = [speak(style, line, seed) for line, seed in cases]
    elapsed = time.perf_counter() - t0
    if hear is None:
        return takes, None, elapsed
    wrong = 0
    for (line, _seed), take in zip(cases, takes, strict=True):
        pcm = to_int16_rounded(np.clip(at_16k(take, rate), -1, 1))
        wrong += wrong_words(line, hear(pcm))
    return takes, wrong, elapsed


def evaluate[V](  # ruff: ignore[too-many-locals, too-many-parameters] - collects likeness, quality, acoustics and speed
    style: V,
    speak: SpeakAny[V],
    judges: Judges,
    held: Sequence[Clip],
    *,
    hear: Hear | None = None,
    rate: int = RATE,
    runs: int = 1,
) -> Report:
    """Evaluate every sentence at each seed without selecting a preferred take.

    Raises:
        ValueError: No runs or reference clips were supplied.
    """
    if runs < 1 or not held:
        msg = "evaluation needs at least one run and one reference clip"
        raise ValueError(msg)
    cases = [(line, seed) for seed in range(runs) for line in EVAL_LINES]
    takes, wrong, elapsed = _wrong_on_test(speak, style, hear, rate=rate, cases=cases)
    said = [voiced(take, rate) for take in takes]
    real = [voiced(clip.samples, clip.rate) for clip in held]
    ref_target = judges.referee.together(real)
    ref_utts = [judges.referee(s) for s in said]
    similarities = [float(embedding @ ref_target) for embedding in ref_utts]
    close = [float(model.together(said) @ model.together(real)) for model in judges.match]
    heard = [at_16k(take, rate) for take in takes]
    naturals = [judges.natural(wav) for wav in heard]
    words = runs * sum(len(line.split()) for line in EVAL_LINES)
    dbfs = float(np.median([speech_dbfs(take, rate) for take in takes]))
    gain_db = round(float(np.clip(TARGET_DBFS - dbfs, -18.0, 12.0)), 2)
    audio_s = sum(len(take) / rate for take in takes)

    reference = _target_acoustics(held)
    said_acs = [acoustics(take, rate) for take in takes]
    f0s = [a.f0_med for a in said_acs if a.f0_med > 0]
    iqrs = [a.f0_iqr_st for a in said_acs if a.f0_med > 0]
    ltas_mean = mean_spectrum([a.ltas for a in said_acs])
    ltas_dist = spectral_distance(ltas_mean, reference.ltas)
    return Report(
        match=float(np.mean(close)),
        cam=close[0],
        resnet=close[1],
        referee=float(unit(np.mean(ref_utts, axis=0)) @ ref_target),
        natural=float(np.mean(naturals)),
        dbfs=round(dbfs, 2),
        gain_db=gain_db,
        wrong=wrong,
        ms_per_sentence=round(elapsed / len(takes) * 1000, 1),
        rtf=round(audio_s / max(elapsed, 1e-6), 2),
        ref_utt_mean=round(float(np.mean(similarities)), 4),
        ref_utt_min=min(similarities),
        dnsmos=float(np.mean([judges.noise(wav)[2] for wav in heard])),
        hnr=float(np.median([a.hnr for a in said_acs])),
        reference_f0=reference.f0_med,
        reference_iqr=reference.f0_iqr_st,
        wpm=60 * words / max(audio_s, 1e-6),
        words=words,
        clipped_samples=sum(int(np.count_nonzero(np.abs(t) >= 32767 / 32768)) for t in takes),
        natural_min=round(float(np.min(naturals)), 3),
        f0_med=round(float(np.median(f0s)), 1) if f0s else 0.0,
        f0_iqr_st=round(float(np.median(iqrs)), 2) if iqrs else 0.0,
        ltas_dist=round(ltas_dist, 2),
    )


def _score_takes(  # ruff: ignore[too-many-locals] - aggregates speaker, MOS and acoustic metrics
    judges: Judges,
    takes: Sequence[NDArray[np.float32]],
    target: Sequence[NDArray[np.float32]],
    ref_ac: Acoustics,
) -> dict[str, float]:
    cam_embs, res_embs, utms, dnss, f0s, iqrs, hnrs, ltass = [], [], [], [], [], [], [], []
    for take in takes:
        w16 = at_16k(take, RATE)
        v16 = voiced(take, RATE)
        cam_embs.append(judges.match[0](v16))
        res_embs.append(judges.match[1](v16))
        utms.append(judges.natural(w16))
        dnss.append(judges.noise(w16)[2])
        ac = acoustics(take, RATE)
        if ac.f0_med > 0:
            f0s.append(ac.f0_med)
            iqrs.append(ac.f0_iqr_st)
        hnrs.append(ac.hnr)
        ltass.append(ac.ltas)
    cam_m, res_m = np.stack(cam_embs), np.stack(res_embs)
    cam_c = float(unit(cam_m.mean(axis=0)) @ target[0])
    res_c = float(unit(res_m.mean(axis=0)) @ target[1])
    f0_med = float(np.median(f0s)) if f0s else ref_ac.f0_med
    f0_dst = (
        float(12.0 * math.log2(max(f0_med, 1.0) / max(ref_ac.f0_med, 1.0)))
        if ref_ac.f0_med > 0
        else 0.0
    )
    return {
        "cam_c": cam_c,
        "res_c": res_c,
        "cam_u": float((cam_m @ target[0]).mean()),
        "res_u": float((res_m @ target[1]).mean()),
        "utmos": float(np.mean(utms)),
        "utmos_min": float(np.min(utms)),
        "dns_ovr": float(np.mean(dnss)),
        "f0_dst": f0_dst,
        "f0_iqr": float(np.median(iqrs)) if iqrs else 0.0,
        "hnr": float(np.median(hnrs)) if hnrs else 0.0,
        "ltas_dist": spectral_distance(mean_spectrum(ltass), ref_ac.ltas),
    }


def intonation_score(iqr: float, target: float) -> float:
    """Prefer the reference pitch spread, without rewarding exaggerated swings."""
    if target <= 0:
        return 0.0
    return -0.012 * min(abs(iqr - target), target)


def _rich_objective(m: dict[str, float], target_iqr: float, reg_sq: float) -> float:
    spk_c = 0.5 * (m["cam_c"] + m["res_c"]) + 0.30 * min(m["cam_c"], m["res_c"])
    spk_u = 0.5 * (m["cam_u"] + m["res_u"])
    nat = (
        NATURAL_WEIGHT * min(NATURAL_ENOUGH, m["utmos"])
        + 0.06 * min(4.15, m["utmos_min"])
        + 0.05 * min(3.75, m["dns_ovr"])
    )
    expr = intonation_score(m["f0_iqr"], target_iqr) + 0.015 * min(13.5, m["hnr"])
    f0_pen = 0.020 * (max(0.0, abs(m["f0_dst"]) - 0.25) ** 2)
    ltas_pen = 0.015 * m["ltas_dist"]
    return spk_c + 0.25 * spk_u + nat + expr - f0_pen - ltas_pen - STRAY_WEIGHT * reg_sq


def _target_acoustics(clips: Sequence[Clip]) -> Acoustics:
    acs = [acoustics(clip.samples, clip.rate) for clip in clips[:35]]
    f0_vals = [a.f0_med for a in acs if a.f0_med > 0]
    iqr_vals = [a.f0_iqr_st for a in acs if a.f0_med > 0]
    return Acoustics(
        float(np.median(f0_vals)) if f0_vals else 0.0,
        float(np.median(iqr_vals)) if iqr_vals else 0.0,
        float(np.median([a.hnr for a in acs])) if acs else 0.0,
        mean_spectrum([a.ltas for a in acs]),
    )


def _stage2_refine(  # ruff: ignore[too-many-parameters] - Stage 2 50-token + dp CMA-ES
    best_s1: Style,
    mixes: Sequence[Style],
    ways: NDArray[np.float64],
    encoder: Encoder,
    *,
    rounds: int,
    batched_speak: BatchedSpeaker,
    parallel_judges: ParallelJudges,
    target: Sequence[NDArray[np.float32]],
    ref_ac: Acoustics,
) -> Style:
    base_ttl = best_s1.ttl.copy()
    n_tok = base_ttl.shape[1]
    top_ways = ways[: min(20, len(ways))]
    ways_dp = dp_directions(mixes, encoder.stock)
    base_dp = best_s1.dp.ravel().astype(np.float64)
    n_m, n_dp = len(top_ways), len(ways_dp)

    def make_s2(point: NDArray[np.float64]) -> Style:
        alphas = np.clip(point[:n_tok] * 0.10, -0.30, 0.30)
        scales = np.exp(alphas).astype(np.float32)[None, :, None]
        ttl_shift = (point[n_tok : n_tok + n_m] @ top_ways).astype(np.float32)
        ttl_shift = ttl_shift.reshape(base_ttl.shape)
        dp_vec = (
            (base_dp + point[n_tok + n_m :] @ ways_dp).astype(np.float32).reshape(best_s1.dp.shape)
            if n_dp
            else best_s1.dp.copy()
        )
        return Style(base_ttl * scales + 0.30 * ttl_shift, dp_vec)

    def eval_s2(pop: NDArray[np.float64], gen: int) -> list[float]:
        i0 = (gen * 3) % len(FIT_LINES)
        lines = [FIT_LINES[(i0 + k) % len(FIT_LINES)] for k in range(3)]
        wavs = batched_speak.speak_batch(
            [make_s2(p) for p in pop], lines, seed=FIT_SEED + 500 + gen
        )
        metrics = parallel_judges.map_candidates(
            lambda j, takes: _score_takes(j, takes, target, ref_ac), wavs
        )
        return [
            _rich_objective(m, ref_ac.f0_iqr_st, 1.5 * float(np.dot(p, p)))
            for m, p in zip(metrics, pop, strict=True)
        ]

    s2_rounds = max(10, round(rounds * 0.6))
    mean_s2 = cma_search(
        eval_s2, n_tok + n_m + n_dp, s2_rounds, pop_size=TRIED, sigma0=0.32, seed=1
    )
    return make_s2(mean_s2)


def _fit_fast(  # ruff: ignore[too-many-parameters] - two-stage batched CMA-ES
    trial: Trial,
    encoder: Encoder,
    clips: Sequence[Clip],
    *,
    rounds: int,
    batched_speak: BatchedSpeaker,
    parallel_judges: ParallelJudges,
    stages: int,
) -> tuple[Style, Style]:
    mixes = encoder.mixes(clips, 48)
    first = average(mixes)
    tangents = encoder.acoustic_tangents(clips[:25])
    ways = manifold_directions(mixes, tangents, encoder.stock)
    start_ttl = first.ttl.ravel().astype(np.float64)
    # Anchor initial cadence gently toward the clean studio stock manifold when reference DP drifts.
    stock_dp = np.mean([s.dp for s in encoder.stock], axis=0).astype(np.float32)
    fixed_dp = (0.35 * stock_dp + 0.65 * first.dp).astype(np.float32)

    # Target embeddings and acoustics come strictly from `clips` (never `trial.held`).
    tgt_clips = clips[:HEARD]
    real = [voiced(clip.samples, clip.rate) for clip in tgt_clips]
    target = [model.together(real) for model in trial.judges.match]
    ref_ac = _target_acoustics(tgt_clips)

    def make_s1(point: NDArray[np.float64]) -> Style:
        ttl = (start_ttl + point @ ways).astype(np.float32).reshape(first.ttl.shape)
        return Style(ttl, fixed_dp)

    best_score = -1e9
    best_style = first

    def check_val(style: Style, tag: str) -> None:
        nonlocal best_score, best_style
        wavs = batched_speak.speak_batch([style], DEV_VAL_LINES, seed=555)[0]
        m = _score_takes(trial.judges, wavs, target, ref_ac)
        sc = _rich_objective(m, ref_ac.f0_iqr_st, 0.0)
        log.info(
            "fit %s: obj=%.4f cam=%.3f res=%.3f utmos=%.2f(min %.2f) f0=%+.2fst ltas=%.2f",
            tag,
            sc,
            m["cam_c"],
            m["res_c"],
            m["utmos"],
            m["utmos_min"],
            m["f0_dst"],
            m["ltas_dist"],
        )
        if sc > best_score:
            best_score = sc
            best_style = style

    def eval_s1(pop: NDArray[np.float64], gen: int) -> list[float]:
        i0 = (gen * 3) % len(FIT_LINES)
        lines = [FIT_LINES[(i0 + k) % len(FIT_LINES)] for k in range(3)]
        wavs = batched_speak.speak_batch([make_s1(p) for p in pop], lines, seed=FIT_SEED + gen)
        metrics = parallel_judges.map_candidates(
            lambda j, takes: _score_takes(j, takes, target, ref_ac), wavs
        )
        return [
            _rich_objective(m, ref_ac.f0_iqr_st, float(np.dot(p, p)))
            for m, p in zip(metrics, pop, strict=True)
        ]

    def on_s1(gen: int, mean: NDArray[np.float64], _sigma: float) -> None:
        if (gen + 1) % 10 == 0:
            check_val(make_s1(mean), f"s1_g{gen + 1}")

    mean_s1 = cma_search(
        eval_s1, len(ways), rounds, pop_size=TRIED, sigma0=FIRST_STEP, on_round=on_s1
    )
    check_val(make_s1(mean_s1), "s1_final")
    if stages < _TWO_STAGES:
        return first, best_style

    refined = _stage2_refine(
        best_style,
        mixes,
        ways,
        encoder,
        rounds=rounds,
        batched_speak=batched_speak,
        parallel_judges=parallel_judges,
        target=target,
        ref_ac=ref_ac,
    )
    check_val(refined, "s2_final")
    return first, best_style


def fit(  # ruff: ignore[too-many-parameters] - supports both unit stubs and batched CMA-ES
    trial: Trial,
    encoder: Encoder,
    clips: Sequence[Clip],
    rounds: int = 50,
    *,
    hear: Hear | None = None,
    batched_speak: BatchedSpeaker | None = None,
    parallel_judges: ParallelJudges | None = None,
    stages: int = 2,
) -> Style:
    """Return the voice of `clips` brought closer to the person, or as it was if that failed.

    The referee and the kept-out recordings decide: the fitted voice is used only when both find
    it closer, and (when `hear` is given) without adding misheard words on `TEST_LINES`.
    """
    if batched_speak is not None and parallel_judges is not None:
        first, fitted = _fit_fast(
            trial,
            encoder,
            clips,
            rounds=rounds,
            batched_speak=batched_speak,
            parallel_judges=parallel_judges,
            stages=stages,
        )
    else:
        mixes = encoder.mixes(clips, 2 * max(OWN_WAYS, 12))
        first = average(mixes)
        ways, start = directions(mixes, encoder.stock), first.flat
        real = [voiced(clip.samples, clip.rate) for clip in clips[:HEARD]]
        target = [model.together(real) for model in trial.judges.match]

        def score(point: NDArray[np.float64], nth: int) -> float:
            style = first.like(start + point @ ways)
            i0 = (nth * 3) % len(FIT_LINES)
            lines = [FIT_LINES[(i0 + k) % len(FIT_LINES)] for k in range(3)]
            takes = [trial.speak(style, line, FIT_SEED + nth) for line in lines]
            said = [voiced(take, RATE) for take in takes]
            close = [
                float(unit(model.together(said)) @ who)
                for model, who in zip(trial.judges.match, target, strict=True)
            ]
            natural = np.mean([trial.judges.natural(at_16k(take, RATE)) for take in takes])
            sounds = NATURAL_WEIGHT * min(NATURAL_ENOUGH, float(natural))
            return float(np.mean(close)) + sounds - STRAY_WEIGHT * float(point @ point)

        fitted = first.like(start + search(score, len(ways), rounds) @ ways)

    before, after = trial.mark(first), trial.mark(fitted)
    log.info("encoder alone: %s", _said(before))
    log.info("fitted: %s", _said(after))
    closer = after.match > before.match and after.referee > before.referee
    if closer and hear is not None:
        _, wrong_before, _ = _wrong_on_test(trial.speak, first, hear)
        _, wrong_after, _ = _wrong_on_test(trial.speak, fitted, hear)
        log.info("wrong words on test: %s -> %s", wrong_before, wrong_after)
        if wrong_before is not None and wrong_after is not None and wrong_after > wrong_before:
            closer = False
    return fitted if closer else first
