"""BlueV3's reference encoder: recordings in, the numbers BlueTTS speaks in that voice from out."""

import json
import math
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import numpy as np
import onnxruntime as ort

from jarvis_host.audio.base import quiet_session_options
from jarvis_host.cloning.recordings import Clip, total_seconds

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from numpy.typing import NDArray

ENCODER = "reference_encoder.onnx"  # in BlueTTS's folder
RATE = 44100
BLOCK = 3072  # in whole numbers of these samples
REF_FRAMES = 144  # full duration-predictor window (144 * 3072 / 44100 ~= 10.03 s; ttl uses 129)
REFERENCE_S = REF_FRAMES * BLOCK / RATE
GAP_S = 0.1  # between two recordings of one mix
FADE_MS = 15.0  # cosine edge fade at each clip splice, avoiding spectral clicks
REF_LEVEL_DB = -20.0  # optimal input RMS for BlueV3's reference encoder
MIXES = 36  # random mixes averaged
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


def sinc_resampled(
    samples: NDArray[np.float32], rate: int, to: int, *, lobes: int, beta: float
) -> NDArray[np.float32]:
    """Return `samples` at `to`, through a polyphase Kaiser-windowed sinc filter.

    `lobes` is how many zero crossings it reaches on each side, `beta` the window's shape.
    Samples already at `to` come back as they are.
    """
    divisor = math.gcd(rate, to)
    down, up = rate // divisor, to // divisor
    if down == up:
        return samples
    base = min(down, up) * 0.9475937167399596
    width = math.ceil(lobes * down / base)
    position = np.arange(-width, width + down) / down
    t = np.clip((-np.arange(up)[:, None] / up + position) * base, -lobes, lobes)
    window = np.i0(beta * np.sqrt(1 - (t / lobes) ** 2)) / np.i0(beta)
    taps = (np.sinc(t) * window * (base / down)).astype(np.float32)
    padded = np.pad(samples, (width, width + down))
    frames = np.lib.stride_tricks.sliding_window_view(padded, taps.shape[1])[::down]
    return (frames @ taps.T).reshape(-1)[: math.ceil(up * len(samples) / down)]


def resampled_as_trained(samples: NDArray[np.float32], rate: int) -> NDArray[np.float32]:
    """Return `samples` at `RATE`, through the very filter BlueV3 was trained behind.

    The encoder reads the faint residue the filter leaves above the recording's range: through
    another one the same voice comes out different (upstream measured a cosine of 0.8, not 0.997).
    """
    return sinc_resampled(samples, rate, RATE, lobes=64, beta=14.769656459379492)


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


def fade_edges(
    samples: NDArray[np.float32], rate: int, fade_ms: float = FADE_MS
) -> NDArray[np.float32]:
    """Apply a short raised-cosine fade-in/out so concatenated clips do not click."""
    count = min(int(rate * fade_ms / 1000.0), len(samples) // 4)
    if count <= 1:
        return samples
    out = samples.copy()
    ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, count, dtype=np.float32)))
    out[:count] *= ramp
    out[-count:] *= ramp[::-1]
    return out


_MIN_EQ_SAMPLES = 64
_EQ_BANDS: tuple[tuple[float, float], ...] = (
    (80, 350),
    (350, 1200),
    (1200, 3500),
    (3500, 8000),
    (8000, 16000),
)


def eq_tilt(
    samples: NDArray[np.float32], rate: int, low_hz: float, high_hz: float, gain_db: float
) -> NDArray[np.float32]:
    """Apply a smooth log-frequency raised-cosine EQ boost or cut in the FFT domain."""
    if len(samples) < _MIN_EQ_SAMPLES:
        return samples
    spec = np.fft.rfft(samples)
    hz = np.fft.rfftfreq(len(samples), 1.0 / rate)
    log_hz = np.log2(np.maximum(hz, 1.0))
    log_lo, log_hi = math.log2(low_hz), math.log2(high_hz)
    mid = 0.5 * (log_lo + log_hi)
    half = max(0.25, 0.5 * (log_hi - log_lo))
    weight = np.clip(1.0 - np.abs(log_hz - mid) / (half * 1.5), 0.0, 1.0)
    weight = 0.5 * (1.0 - np.cos(np.pi * weight))
    out = np.fft.irfft(spec * (10.0 ** ((gain_db * weight) / 20.0)), len(samples)).astype(
        np.float32
    )
    rms = float(np.sqrt((out**2).mean())) if out.size else 0.0
    if rms > 0:
        out *= np.float32(10 ** (REF_LEVEL_DB / 20.0) / rms)
    return out


def _praat_perturb(
    samples: NDArray[np.float32], rate: int, *, pitch_st: float = 0.0, formant_ratio: float = 1.0
) -> NDArray[np.float32]:
    import parselmouth
    from parselmouth import praat

    snd = parselmouth.Sound(samples.astype(np.float64), sampling_frequency=float(rate))
    pitch_factor = 2.0 ** (pitch_st / 12.0)
    manip = cast(
        "Any",
        praat.call(snd, "Change gender", 60.0, 350.0, formant_ratio, 0.0, pitch_factor, 1.0),
    )
    out = np.asarray(manip.values[0], dtype=np.float32)
    rms = float(np.sqrt((out**2).mean())) if out.size else 0.0
    if rms > 0:
        out *= np.float32(10 ** (REF_LEVEL_DB / 20.0) / rms)
    return out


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

    def __call__(
        self,
        samples: NDArray[np.float32],
        rate: int,
        *,
        treble: bool = False,
        level_db: float | None = None,
    ) -> Style:
        """Return the voice in the first `REF_FRAMES` blocks of `samples`; `treble` rebuilds top."""
        wide = resampled_as_trained(samples, rate)
        if treble:
            wide = rebuild_treble(wide)
        if level_db is not None and wide.size:
            rms = float(np.sqrt((wide**2).mean()))
            if rms > 0:
                wide = wide.copy()
                wide *= np.float32(10 ** (level_db / 20.0) / rms)
        gain = min(1.0, 0.95 / max(float(np.abs(wide).max()), 1e-6))
        heard = (np.rint(wide * gain * 32767) / 32767)[: REF_FRAMES * BLOCK]
        padded = np.pad(heard, (0, -len(heard) % BLOCK))[None].astype(np.float32)
        ttl, dp = self._session.run(None, {"wav": padded})
        return Style(np.asarray(ttl, np.float32), np.asarray(dp, np.float32))

    def who(self, clip: Clip) -> NDArray[np.float32]:
        """Return a unit vector for who is speaking: how the voice differs from the average one."""
        times = math.ceil(REFERENCE_S / clip.seconds)
        vector = (self(np.tile(clip.samples, times), clip.rate).ttl - self._mean).ravel()
        return vector / np.linalg.norm(vector)

    def mixes(
        self,
        clips: Sequence[Clip],
        count: int = MIXES,
        *,
        seed: int = 0,
        level_db: float = REF_LEVEL_DB,
    ) -> list[Style]:
        """Return the voice of `clips` as heard in `count` random mixes of them.

        Every clip is resampled to `RATE` once with soft edge fades so archives with mixed sample
        rates keep all clips without splice clicks.

        Raises:
            ValueError: there are no clips.
        """
        if not clips:
            msg = "no recordings to make a voice from"
            raise ValueError(msg)
        wide_clips = [
            (
                fade_edges(resampled_as_trained(clip.samples, clip.rate), RATE),
                is_narrow(clip.samples, clip.rate),
            )
            for clip in clips
        ]
        gap = np.zeros(int(GAP_S * RATE), np.float32)
        target = REF_FRAMES * BLOCK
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
            heard.append(
                self(reference, RATE, treble=narrow_samples > length / 2, level_db=level_db)
            )
        return heard

    @staticmethod
    def _concat_ref(wide_clips: Sequence[NDArray[np.float32]], seed: int) -> NDArray[np.float32]:
        gap = np.zeros(int(GAP_S * RATE), np.float32)
        target = int(11.0 * RATE)
        parts: list[NDArray[np.float32]] = []
        length = 0
        for idx in np.random.default_rng(seed).permutation(len(wide_clips)):
            clip = wide_clips[int(idx)]
            parts += [clip, gap]
            length += len(clip) + len(gap)
            if length >= target:
                break
        return np.concatenate(parts)

    def acoustic_tangents(self, clips: Sequence[Clip]) -> list[Style]:
        """Return on-manifold style encodings of pitch, formant, EQ and loudness perturbations."""
        if not clips:
            return []
        wide_clips = [
            fade_edges(resampled_as_trained(clip.samples, clip.rate), RATE) for clip in clips
        ]
        out: list[Style] = []
        for seed_i in (101, 102):
            ref = self._concat_ref(wide_clips, seed_i)
            out.extend(
                self(_praat_perturb(ref, RATE, pitch_st=st), RATE, level_db=REF_LEVEL_DB)
                for st in (-2.0, -1.0, 1.0, 2.0, 3.0)
            )
            out.extend(
                self(_praat_perturb(ref, RATE, formant_ratio=fr), RATE, level_db=REF_LEVEL_DB)
                for fr in (0.94, 0.97, 1.03, 1.06)
            )
            out.extend(
                self(eq_tilt(ref, RATE, lo, hi, gdb), RATE, level_db=REF_LEVEL_DB)
                for lo, hi in _EQ_BANDS
                for gdb in (-4.0, 4.0)
            )
            out.extend(self(ref, RATE, level_db=ldb) for ldb in (-28.0, -25.0, -17.0, -14.0))
        return out

    def voice(self, clips: Sequence[Clip]) -> Style:
        """Return the voice of `clips`: the average of random mixes of them."""
        return average(self.mixes(clips))


def average(styles: Sequence[Style]) -> Style:
    """Return the voice in the middle of `styles`."""
    return styles[0].like(np.mean([style.flat for style in styles], axis=0))


def enough(clips: Sequence[Clip]) -> bool:
    """Whether `clips` fill one reference; with less speech the clone is less alike."""
    return total_seconds(clips) >= REFERENCE_S
