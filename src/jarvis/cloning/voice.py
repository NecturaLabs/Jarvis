"""BlueV3's reference encoder: recordings in, the numbers BlueTTS speaks in that voice from out."""

import json
import math
from typing import TYPE_CHECKING, Any, NamedTuple

import numpy as np
import onnxruntime as ort

from jarvis.audio.base import quiet_session_options
from jarvis.cloning.recordings import Clip, total_seconds

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from numpy.typing import NDArray

ENCODER = "reference_encoder.onnx"  # in BlueTTS's folder
RATE = 44100
REFERENCE_S = 9.1  # the encoder hears about this much
BLOCK = 3072  # in whole numbers of these samples
GAP_S = 0.1  # between two recordings of one mix
MIXES = 24  # random mixes averaged; more than about 12 changed nothing that was measured
SAME_SPEAKER = 0.61  # measured: one person's clips scored 0.64 and up, others' 0.58 and down
THREADS = 8
VOICED_HZ = (1000, 8000)
NARROW_HZ, NARROW_SHARE = 8500, 1e-4
TREBLE_DB = -6.0  # of the rebuilt 8 to 16 kHz band


class Style(NamedTuple):
    """A voice as BlueTTS reads it: how it sounds, and how long it takes over each sound."""

    ttl: NDArray[np.float32]
    dp: NDArray[np.float32]

    @property
    def flat(self) -> NDArray[np.float64]:
        """Both as one vector."""
        return np.concatenate([self.ttl.ravel(), self.dp.ravel()]).astype(np.float64)

    def like(self, flat: NDArray[np.float64]) -> Style:
        """Return the voice a vector of `flat`'s kind stands for."""
        cut = self.ttl.size
        ttl, dp = flat[:cut].astype(np.float32), flat[cut:].astype(np.float32)
        return Style(ttl.reshape(self.ttl.shape), dp.reshape(self.dp.shape))

    def payload(self) -> dict[str, Any]:
        """Return the voice file's content."""
        parts = {"style_ttl": self.ttl, "style_dp": self.dp}
        return {
            name: {"data": part.tolist(), "dims": list(part.shape)} for name, part in parts.items()
        }


def read_style(text: str) -> Style:
    """Return the voice in a BlueTTS voice file's `text`."""
    saved = json.loads(text)
    ttl, dp = (
        np.asarray(saved[name]["data"], np.float32).reshape(saved[name]["dims"])
        for name in ("style_ttl", "style_dp")
    )
    return Style(ttl, dp)


def resampled_as_trained(samples: NDArray[np.float32], rate: int) -> NDArray[np.float32]:
    """Return `samples` at `RATE`, through the very filter BlueV3 was trained behind.

    The encoder reads the faint residue the filter leaves above the recording's range: through
    another one the same voice comes out different (upstream measured a cosine of 0.8, not 0.997).
    """
    divisor = math.gcd(rate, RATE)
    down, up = rate // divisor, RATE // divisor
    if down == up:
        return samples
    lobes, beta = 64, 14.769656459379492
    base = min(down, up) * 0.9475937167399596
    width = math.ceil(lobes * down / base)
    position = np.arange(-width, width + down) / down
    t = np.clip((-np.arange(up)[:, None] / up + position) * base, -lobes, lobes)
    window = np.i0(beta * np.sqrt(1 - (t / lobes) ** 2)) / np.i0(beta)
    taps = (np.sinc(t) * window * (base / down)).astype(np.float32)
    padded = np.pad(samples, (width, width + down))
    frames = np.lib.stride_tricks.sliding_window_view(padded, taps.shape[1])[::down]
    return (frames @ taps.T).reshape(-1)[: math.ceil(up * len(samples) / down)]


def is_narrow(samples: NDArray[np.float32], rate: int) -> bool:
    """Whether next to nothing lies above 8 kHz, as in a 16 kHz recording in any file."""
    power = np.abs(np.fft.rfft(samples)) ** 2
    hz = np.fft.rfftfreq(len(samples), 1 / rate)
    voiced = power[(hz > VOICED_HZ[0]) & (hz < VOICED_HZ[1])].sum()
    return bool(power[hz > NARROW_HZ].sum() < NARROW_SHARE * voiced)


def rebuild_treble(samples: NDArray[np.float32]) -> NDArray[np.float32]:
    """Copy 4 to 8 kHz up into the two bands above it, which a 16 kHz recording lacks.

    Without it a clone sounds muffled: -49 dB of treble, where BlueTTS's own voices have -12 to -17.
    """
    count = len(samples)
    spectrum, hz = np.fft.rfft(samples), np.fft.rfftfreq(count, 1 / RATE)
    low, top = np.searchsorted(hz, (4000, 8000))
    octave = top - low
    gain = 10 ** (TREBLE_DB / 20)
    for nth, share in ((1, 1.0), (2, 0.5)):
        first = low + nth * octave
        last = min(first + octave, len(spectrum))
        spectrum[first:last] += gain * share * spectrum[low : low + last - first]
    return np.fft.irfft(spectrum, count).astype(np.float32)


class Encoder:
    """The reference encoder, and the average of BlueTTS's own voices to tell people apart by."""

    def __init__(self, model_dir: Path) -> None:
        """Load the encoder in BlueTTS's folder, and the voices beside it."""
        super().__init__()
        self._session = ort.InferenceSession(
            str(model_dir / ENCODER),
            quiet_session_options(THREADS),
            providers=["CPUExecutionProvider"],
        )
        self.stock = [
            read_style(path.read_text(encoding="utf-8"))
            for path in sorted((model_dir / "voices").glob("*.json"))
        ]
        self._mean = np.mean([voice.ttl for voice in self.stock], axis=0)

    def __call__(self, samples: NDArray[np.float32], rate: int, *, treble: bool = False) -> Style:
        """Return the voice in the first `REFERENCE_S` of `samples`; `treble` rebuilds the top."""
        wide = resampled_as_trained(samples, rate)
        if treble:
            wide = rebuild_treble(wide)
        gain = min(1.0, 0.95 / max(float(np.abs(wide).max()), 1e-6))
        heard = (np.rint(wide * gain * 32767) / 32767)[: int(REFERENCE_S * RATE)]
        padded = np.pad(heard, (0, -len(heard) % BLOCK))[None].astype(np.float32)
        ttl, dp = self._session.run(None, {"wav": padded})
        return Style(np.asarray(ttl, np.float32), np.asarray(dp, np.float32))

    def who(self, clip: Clip) -> NDArray[np.float32]:
        """Return a unit vector for who is speaking: how the voice differs from the average one."""
        times = math.ceil(REFERENCE_S / clip.seconds)
        vector = (self(np.tile(clip.samples, times), clip.rate).ttl - self._mean).ravel()
        return vector / np.linalg.norm(vector)

    def mixes(self, clips: Sequence[Clip], count: int = MIXES, *, seed: int = 0) -> list[Style]:
        """Return the voice of `clips` as heard in `count` random mixes of them.

        Every clip is resampled to `RATE` once so archives with mixed sample rates keep all clips.

        Raises:
            ValueError: there are no clips.
        """
        if not clips:
            msg = "no recordings to make a voice from"
            raise ValueError(msg)
        wide_clips = [
            (resampled_as_trained(clip.samples, clip.rate), is_narrow(clip.samples, clip.rate))
            for clip in clips
        ]
        gap = np.zeros(int(GAP_S * RATE), np.float32)
        target = int(REFERENCE_S * RATE)
        heard: list[Style] = []
        for nth in range(count if len(wide_clips) > 1 else 1):
            order = np.random.default_rng((seed, nth)).permutation(len(wide_clips))
            parts: list[NDArray[np.float32]] = []
            length = 0
            narrow_samples = 0
            for idx in order:
                samples, narrow = wide_clips[int(idx)]
                parts += [samples, gap]
                length += len(samples) + len(gap)
                if narrow:
                    narrow_samples += len(samples)
                if length >= target:
                    break
            reference = np.concatenate(parts)
            heard.append(self(reference, RATE, treble=narrow_samples > length / 2))
        return heard

    def voice(self, clips: Sequence[Clip]) -> Style:
        """Return the voice of `clips`: the average of random mixes of them."""
        return average(self.mixes(clips))


def average(styles: Sequence[Style]) -> Style:
    """Return the voice in the middle of `styles`."""
    return styles[0].like(np.mean([style.flat for style in styles], axis=0))


def enough(clips: Sequence[Clip]) -> bool:
    """Whether `clips` fill one reference; with less speech the clone is less alike."""
    return total_seconds(clips) >= REFERENCE_S
