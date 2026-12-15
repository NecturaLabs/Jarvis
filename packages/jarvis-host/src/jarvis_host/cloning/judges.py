"""Models that judge speech and know nothing of BlueTTS: how clean, how natural, and whose it is.

DNSMOS and UTMOS predict the marks listeners would give, 1 to 5. Three speaker models say how
alike two voices are, 1 being the same. `match` is the pair a voice is fitted to; `referee` takes
no part in fitting, so its mark shows whether the voice came closer or only pleased the pair.
"""

import concurrent.futures
import math
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import numpy as np
import onnxruntime as ort

from jarvis_host.audio.base import RATE, quiet_session_options
from jarvis_host.audio.fbank import fbank
from jarvis_host.cloning.recordings import Clip, at_16k, spoken

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis_host.audio.fbank import Window

JUDGES = "voices/cloning"  # under `data_dir`
NOISE, NATURAL, REFEREE = "dnsmos.onnx", "utmos.onnx", "ecapa512.onnx"
# Each speaker model, the window it was trained behind and the scale of its samples.
MATCH: tuple[tuple[str, Window, float], ...] = (
    ("campplus.onnx", "povey", 1.0),
    ("resnet34.onnx", "hamming", 32768.0),
)
FILES = (NOISE, NATURAL, REFEREE, *(name for name, _, _ in MATCH))
THREADS = 8
TREBLE, TELEPHONE = (4000, 7500), (300, 3400)  # in Hz
NOISE_S = 9.01  # what DNSMOS hears at once
# DNSMOS's own curves from what the model says to a mark: speech, background, overall.
MARKS = (
    (-0.08397278, 1.22083953, 0.0052439),
    (-0.13166888, 1.60915514, -0.39604546),
    (-0.06766283, 1.11546468, 0.04602535),
)


class Quality(NamedTuple):
    """How a recording sounds: marks from 1 to 5, its treble, and how high its sound reaches."""

    speech: float
    background: float
    overall: float
    natural: float
    treble_db: float
    top_hz: float


class Acoustics(NamedTuple):
    """Pitch, pitch range, harmonic clarity and 24-band spectral envelope (80 Hz to 14 kHz)."""

    f0_med: float
    f0_iqr_st: float
    hnr: float
    ltas: NDArray[np.float64]


def unit(vector: NDArray[np.float32]) -> NDArray[np.float32]:
    """Return `vector` at length 1."""
    return vector / np.linalg.norm(vector)


class Speaker:
    """One speaker model: sound in, a unit vector for who is speaking out."""

    def __init__(
        self, model: Path, window: Window, scale: float, *, threads: int = THREADS
    ) -> None:
        """Load `model`, trained on bands behind `window` of samples up to `scale`."""
        super().__init__()
        self._session = _session(model, threads)
        self._window: Window = window
        self._scale = np.float32(scale)

    def __call__(self, samples: NDArray[np.float32]) -> NDArray[np.float32]:
        """Return who speaks in 16 kHz `samples`."""
        bands = fbank(samples * self._scale, RATE, window=self._window)
        centred = (bands - bands.mean(axis=0))[None]
        name = self._session.get_inputs()[0].name
        return unit(np.asarray(self._session.run(None, {name: centred})[0], np.float32).ravel())

    def together(self, sounds: Iterable[NDArray[np.float32]]) -> NDArray[np.float32]:
        """Return who speaks in all of `sounds`, which hold one person."""
        return unit(np.mean([self(sound) for sound in sounds], axis=0))


def _session(model: Path, threads: int = THREADS) -> ort.InferenceSession:
    return ort.InferenceSession(
        str(model), quiet_session_options(threads), providers=["CPUExecutionProvider"]
    )


class Judges:
    """Every judge, loaded once."""

    def __init__(self, folder: Path, *, threads: int = THREADS) -> None:
        """Load the models in `folder` (`JUDGES` under `data_dir`)."""
        super().__init__()
        self.folder = folder
        self._noise = _session(folder / NOISE, threads)
        self._natural = _session(folder / NATURAL, threads)
        self.match = [
            Speaker(folder / name, window, scale, threads=threads) for name, window, scale in MATCH
        ]
        self.referee = Speaker(folder / REFEREE, "hamming", 32768.0, threads=threads)

    def noise(self, samples: NDArray[np.float32]) -> tuple[float, float, float]:
        """Return the marks for speech, background and overall of 16 kHz `samples`."""
        heard = np.resize(samples, int(NOISE_S * RATE))[None]  # a short one is repeated
        raw = np.asarray(self._noise.run(None, {"input_1": heard})[0])[0]
        speech, background, overall = (
            float(np.polyval(curve, mark)) for curve, mark in zip(MARKS, raw, strict=True)
        )
        return speech, background, overall

    def natural(self, samples: NDArray[np.float32]) -> float:
        """Return how natural 16 kHz `samples` sound."""
        return float(np.asarray(self._natural.run(None, {"wave": samples[None]})[0]).item())

    def quality(self, clip: Clip) -> Quality:
        """Return how `clip` sounds."""
        samples = at_16k(clip.samples, clip.rate)
        return Quality(*self.noise(samples), self.natural(samples), *_reach(samples))


def _reach(samples: NDArray[np.float32]) -> tuple[float, float]:
    """Return the treble (4 to 7.5 kHz against a telephone's band) and the top 99.5 % lies under."""
    padded = np.pad(samples, (0, max(0, 512 - len(samples))))
    frames = np.lib.stride_tricks.sliding_window_view(padded, 512)[::256]
    power = (np.abs(np.fft.rfft(frames * np.hanning(512), axis=1)) ** 2).sum(axis=0)
    hz = np.fft.rfftfreq(512, 1 / RATE)
    treble, telephone = (
        power[(hz >= low) & (hz < high)].sum() + 1e-12 for low, high in (TREBLE, TELEPHONE)
    )
    top = hz[np.argmax(np.cumsum(power) >= 0.995 * power.sum())]
    return float(10 * np.log10(treble / telephone)), float(top)


def best_first(qualities: Sequence[Quality]) -> list[int]:
    """Return the recordings' numbers from the best sounding to the worst.

    Noise in the background does not count: cleaning takes it away. A telephone's narrow sound
    does, as nothing brings the rest back.
    """
    marks = np.array(
        [(q.speech, q.overall, q.natural, q.treble_db, q.top_hz) for q in qualities]
    ).reshape(len(qualities), -1)
    spread = np.maximum(marks.std(axis=0), 1e-9)
    score = ((marks - marks.mean(axis=0)) / spread).sum(axis=1)
    return [int(i) for i in np.argsort(-score, kind="stable")]


def best_first_curated(
    qualities: Sequence[Quality],
    speaker_sims: Sequence[float],
    durations: Sequence[float],
) -> list[int]:
    """Rank clips by speech cleanliness, naturalness, speaker centrality and duration."""
    if not qualities:
        return []
    marks = np.array(
        [
            (
                q.speech,
                q.background,
                q.overall,
                q.natural,
                sim,
                math.log(min(max(dur, 0.5), 10.0)),
            )
            for q, sim, dur in zip(qualities, speaker_sims, durations, strict=True)
        ],
        dtype=np.float64,
    )
    spread = np.maximum(marks.std(axis=0), 1e-9)
    weights = np.array([1.2, 1.2, 1.5, 1.0, 2.5, 0.8], dtype=np.float64)
    score = ((marks - marks.mean(axis=0)) / spread) @ weights
    return [int(i) for i in np.argsort(-score, kind="stable")]


_MIN_VOICED_F0 = 5
_HNR_VALID_DB = -100.0


def _ltas_24(active: NDArray[np.float32], rate: int) -> NDArray[np.float64]:
    # A fixed time window keeps frequency bins aligned at different sample rates.
    n_fft = max(4, round(rate * 0.064))
    hop = n_fft // 4
    padded = np.pad(active, (0, max(0, n_fft - len(active))))
    frames = np.lib.stride_tricks.sliding_window_view(padded, n_fft)[::hop]
    win = np.hanning(n_fft).astype(np.float32)
    power = (np.abs(np.fft.rfft(frames * win, axis=1)) ** 2).mean(axis=0)
    hz = np.fft.rfftfreq(n_fft, 1.0 / rate)
    edges = np.geomspace(80.0, 14000.0, 25)
    ltas = np.array(
        [
            10.0 * math.log10(float(power[(hz >= edges[i]) & (hz < edges[i + 1])].sum()) + 1e-12)
            for i in range(24)
            if edges[i + 1] <= rate / 2
        ],
        dtype=np.float64,
    )
    if not ltas.size:
        msg = "sample rate too low for spectral analysis"
        raise ValueError(msg)
    # Use the same low-frequency reference even when the upper bands are unavailable.
    ltas -= ltas[:16].mean()
    return ltas


def mean_spectrum(spectra: Sequence[NDArray[np.float64]]) -> NDArray[np.float64]:
    """Average only full bands present at every sample rate."""
    width = min(map(len, spectra))
    return np.mean([s[:width] for s in spectra], axis=0)


def spectral_distance(a: NDArray[np.float64], b: NDArray[np.float64]) -> float:
    """Compare spectral shape on the shared bands, independent of overall gain."""
    width = min(len(a), len(b))
    delta = a[:width] - b[:width]
    return float(np.std(delta))


def acoustics(samples: NDArray[np.float32], rate: int) -> Acoustics:
    """Return F0 median, F0 IQR (semitones), HNR (dB) and 24-band LTAS (80 Hz to 14 kHz)."""
    import parselmouth
    from parselmouth import praat

    active = spoken(samples, rate)
    if len(active) < int(0.3 * rate):
        active = samples
    snd = parselmouth.Sound(active.astype(np.float64), sampling_frequency=float(rate))
    pitch = snd.to_pitch(time_step=0.015, pitch_floor=55.0, pitch_ceiling=350.0)
    f0 = pitch.selected_array["frequency"]
    f0 = f0[f0 > 0]
    if len(f0) >= _MIN_VOICED_F0:
        f0_med = float(np.median(f0))
        q25, q75 = np.percentile(f0, [25, 75])
        f0_iqr = float(12.0 * math.log2(max(float(q75), 1.0) / max(float(q25), 1.0)))
    else:
        f0_med, f0_iqr = 0.0, 0.0
    harm = cast("Any", praat.call(snd, "To Harmonicity (cc)", 0.015, 60.0, 0.1, 1.0))
    hvals = np.asarray(harm.values[0], dtype=np.float64)
    hvals = hvals[hvals > _HNR_VALID_DB]
    hnr = float(np.mean(hvals)) if len(hvals) else 0.0
    return Acoustics(f0_med, f0_iqr, hnr, _ltas_24(active, rate))


class ParallelJudges:
    """Thread-parallel single-thread judge workers for faster candidate batch scoring."""

    def __init__(self, folder: Path, workers: int = 8) -> None:
        """Create `workers` 1-thread match/natural/noise judge stacks from `folder`."""
        super().__init__()
        self._workers = [Judges(folder, threads=1) for _ in range(max(1, workers))]
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(self._workers))

    def map_candidates[T](
        self,
        fn: Callable[[Judges, Sequence[NDArray[np.float32]]], T],
        batches: Sequence[Sequence[NDArray[np.float32]]],
    ) -> list[T]:
        """Run `fn(worker_judges, takes)` over `batches` in parallel."""
        n = len(self._workers)
        return list(
            self._pool.map(
                lambda pair: fn(self._workers[pair[0] % n], pair[1]),
                enumerate(batches),
            )
        )

    def close(self) -> None:
        """Shut down the worker thread pool."""
        self._pool.shutdown(wait=False)


def voiced(samples: NDArray[np.float32], rate: int) -> NDArray[np.float32]:
    """Return what the speaker models are given of `samples`: 16 kHz, without pauses."""
    return spoken(at_16k(samples, rate), RATE)
