"""Brings a cloned voice closer to the person than the encoder alone gets it.

Two steps, both judged on good recordings kept out of the voice (`Trial`). `pick` makes a voice
from the best sounding shares of an archive and keeps the closest. `fit` then searches around it:
it speaks test sentences in many slightly different voices, compares each with the recordings and
moves toward the closest, over and over (a small evolution strategy).
"""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

import numpy as np

from jarvis.cloning.judges import best_first, unit, voiced
from jarvis.cloning.recordings import at_16k
from jarvis.cloning.voice import RATE, REFERENCE_S, Style, average

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from numpy.typing import NDArray

    from jarvis.cloning.judges import Judges
    from jarvis.cloning.recordings import Clip
    from jarvis.cloning.voice import Encoder

    # Speaks a sentence in a voice; the same seed gives the same take.
    type Speak = Callable[[Style, str, int], NDArray[np.float32]]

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
FIT_LINES = (
    "The morning bus was late again, so I walked to the office.",
    "Can you tell me which of these two roads is the shorter one?",
    "I think we should try it once more, and then go home.",
)
TEST_SEEDS = range(3)
FIT_SEED = 100  # each round's takes differ from the last one's, and from the test's
NATURAL_WEIGHT, NATURAL_ENOUGH = 0.06, 4.1  # no more is gained from sounding more natural than this
STRAY_WEIGHT = 0.004  # what it costs to leave the encoder's voice
OWN_WAYS, STOCK_WAYS = 12, 10  # how many directions are searched in
TRIED, KEPT = 16, 6  # voices tried in a round, and how many of them lead on
FIRST_STEP, SMALLER = 0.35, 0.975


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


def split(clips: Sequence[Clip], judges: Judges, speak: Speak) -> Trial | None:
    """Return `clips` ranked and split for judging, None when there are too few."""
    if len(clips) < LEAST:
        return None
    ranked = [clips[i] for i in best_first([judges.quality(clip) for clip in clips])]
    good = np.random.default_rng(3).permutation(len(ranked) // 2)
    out = {int(i) for i in good[: min(HELD, len(ranked) // 4)]}
    heard = [clip for i, clip in enumerate(ranked) if i not in out]
    return Trial(heard, [ranked[i] for i in sorted(out)], judges, speak)


def pick(trial: Trial, encoder: Encoder) -> list[Clip]:
    """Return the share of the recordings that makes the closest voice.

    Of shares about equally close the smallest wins: its recordings sound best.
    """
    tried: list[tuple[float, list[Clip]]] = []
    for share in SHARES:
        clips = trial.heard[: max(1, round(len(trial.heard) * share))]
        if tried and sum(clip.seconds for clip in clips) < 3 * REFERENCE_S:
            break  # too little speech left to mix
        mark = trial.mark(encoder.voice(clips))
        log.info("best %3.0f%% (%d recordings): %s", share * 100, len(clips), _said(mark))
        tried.append((mark.match, clips))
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


def search(
    score: Callable[[NDArray[np.float64], int], float], size: int, rounds: int, *, seed: int = 0
) -> NDArray[np.float64]:
    """Return the point of `size` numbers near 0 that `score` (point, round) likes best.

    Each round tries points around the middle, in mirrored pairs, and moves the middle to the best
    of them; a direction in which those lie wide is searched wider.
    """
    rng = np.random.default_rng(seed)
    middle, wide, step = np.zeros(size), np.ones(size), FIRST_STEP
    weights = np.log(KEPT + 0.5) - np.log(np.arange(1, KEPT + 1))
    weights /= weights.sum()
    for nth in range(rounds):
        half = rng.standard_normal((TRIED // 2, size))
        moves = np.concatenate([half, -half])
        scores = np.array([score(middle + step * wide * move, nth) for move in moves])
        best = moves[np.argsort(-scores)[:KEPT]]
        middle += step * wide * (weights @ best)
        wide = np.clip(wide * np.exp(0.15 * (weights @ best**2 - 1)), 0.2, 3)
        step *= SMALLER
    return middle


def fit(trial: Trial, encoder: Encoder, clips: Sequence[Clip], rounds: int = 30) -> Style:
    """Return the voice of `clips` brought closer to the person, or as it was if that failed.

    The referee and the kept-out recordings decide: the fitted voice is used only when both find
    it closer.
    """
    mixes = encoder.mixes(clips, 2 * max(OWN_WAYS, 12))
    first = average(mixes)
    ways, start = directions(mixes, encoder.stock), first.flat
    real = [voiced(clip.samples, clip.rate) for clip in trial.heard[:HEARD]]
    target = [model.together(real) for model in trial.judges.match]

    def score(point: NDArray[np.float64], nth: int) -> float:
        style = first.like(start + point @ ways)
        takes = [trial.speak(style, line, FIT_SEED + nth) for line in FIT_LINES]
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
    return fitted if closer else first
