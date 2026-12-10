"""Models that judge speech and know nothing of BlueTTS: how clean, how natural, and whose it is.

DNSMOS and UTMOS predict the marks listeners would give, 1 to 5. Three speaker models say how
alike two voices are, 1 being the same. `match` is the pair a voice is fitted to; `referee` takes
no part in fitting, so its mark shows whether the voice came closer or only pleased the pair.
"""

from typing import TYPE_CHECKING, NamedTuple

import numpy as np
import onnxruntime as ort

from jarvis.audio.base import RATE, quiet_session_options
from jarvis.audio.fbank import fbank
from jarvis.cloning.recordings import Clip, at_16k, spoken

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis.audio.fbank import Window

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


def unit(vector: NDArray[np.float32]) -> NDArray[np.float32]:
    """Return `vector` at length 1."""
    return vector / np.linalg.norm(vector)


class Speaker:
    """One speaker model: sound in, a unit vector for who is speaking out."""

    def __init__(self, model: Path, window: Window, scale: float) -> None:
        """Load `model`, trained on bands behind `window` of samples up to `scale`."""
        super().__init__()
        self._session = _session(model)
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


def _session(model: Path) -> ort.InferenceSession:
    return ort.InferenceSession(
        str(model), quiet_session_options(THREADS), providers=["CPUExecutionProvider"]
    )


class Judges:
    """Every judge, loaded once."""

    def __init__(self, folder: Path) -> None:
        """Load the models in `folder` (`JUDGES` under `data_dir`)."""
        super().__init__()
        self._noise = _session(folder / NOISE)
        self._natural = _session(folder / NATURAL)
        self.match = [Speaker(folder / name, window, scale) for name, window, scale in MATCH]
        self.referee = Speaker(folder / REFEREE, "hamming", 32768.0)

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


def voiced(samples: NDArray[np.float32], rate: int) -> NDArray[np.float32]:
    """Return what the speaker models are given of `samples`: 16 kHz, without pauses."""
    return spoken(at_16k(samples, rate), RATE)
