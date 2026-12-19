"""Per-voice spectral balance and optional pause limits for 24 kHz Pocket speech."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from numpy.typing import NDArray

_RATE = 24000
_EDGES = np.array([60, 100, 160, 250, 400, 630, 1000, 1600, 2500, 4000, 6300, 8000, 10000, 11500])
_CENTRES = np.sqrt(_EDGES[1:] * _EDGES[:-1])
_MAX_DB = 5.0
_SPEECH_LOW, _SPEECH_HIGH = 160, 4000
_MIN_PAUSE_MS = 160
_MAX_PAUSE_MS = 1000


def spectrum(samples: NDArray[np.float32], rate: int) -> NDArray[np.float64]:
    """Measure power relative to the speech band, at the original recording rate.

    Raises:
        ValueError: There is too little sound or bandwidth for a reliable measurement.
    """
    size = round(rate * 0.04)
    if rate < _RATE or len(samples) < size:
        msg = "tone matching needs speech sampled at 24 kHz or higher"
        raise ValueError(msg)
    frames = np.lib.stride_tricks.sliding_window_view(samples, size)[:: size // 4]
    window = np.hanning(size)
    power = np.zeros(size // 2 + 1)
    for start in range(0, len(frames), 256):
        power += (np.abs(np.fft.rfft(frames[start : start + 256] * window)) ** 2).sum(axis=0)
    hz = np.fft.rfftfreq(size, 1 / rate)
    speech = power[(hz >= _SPEECH_LOW) & (hz < _SPEECH_HIGH)].sum()
    if not speech > 0:
        msg = "no speech energy for tone matching"
        raise ValueError(msg)
    bands, _ = np.histogram(hz, bins=_EDGES, weights=power)
    return 10 * np.log10(np.maximum(bands / speech, 1e-10))


def _shorten(audio: NDArray[np.float32], milliseconds: int) -> NDArray[np.float32]:
    step = _RATE // 200
    if len(audio) <= milliseconds * _RATE // 1000:
        return audio
    power = (audio[: len(audio) // step * step].reshape(-1, step) ** 2).mean(axis=1)
    # Only cut sustained quiet. Leave leading and trailing margins to the decoder.
    quiet = power < min(1e-5, float(power.max()) * 1e-4)
    edges = np.flatnonzero(np.diff(np.r_[False, quiet, False]))
    target = milliseconds * _RATE // 1000
    fade = _RATE // 100
    ramp = np.linspace(0, 1, fade, dtype=np.float32)
    parts = []
    start = 0
    for first, end in edges.reshape(-1, 2):
        remove = (int(end) - int(first)) * step - target
        if not first or end == len(power) or remove < fade:
            continue
        left = int(first) * step + (target - fade) // 2
        right = left + remove
        blended = audio[left : left + fade] * (1 - ramp) + audio[right : right + fade] * ramp
        parts.extend((audio[start:left], blended))
        start = right + fade
    return np.concatenate([*parts, audio[start:]]) if parts else audio


@dataclass(frozen=True)
class Tone:
    """Settings stored with one voice. Untuned archives pass through unchanged."""

    bands: tuple[float, ...] = ()
    pause_ms: int | None = None

    def __post_init__(self) -> None:
        """Reject malformed or extreme playback settings.

        Raises:
            ValueError: A band gain or pause setting is invalid.
        """
        if self.bands and (
            len(self.bands) != len(_CENTRES)
            or any(
                isinstance(x, bool)
                or not isinstance(x, int | float)
                or not -_MAX_DB <= x <= _MAX_DB
                for x in self.bands
            )
        ):
            msg = "tone_db must contain 13 gains between -5 and 5 dB"
            raise ValueError(msg)
        if self.pause_ms is not None and (
            not isinstance(self.pause_ms, int)
            or not _MIN_PAUSE_MS <= self.pause_ms <= _MAX_PAUSE_MS
        ):
            msg = "pause_ms must be between 160 and 1000"
            raise ValueError(msg)

    @classmethod
    def read(cls, meta: Mapping[str, object]) -> Tone:
        """Read a saved profile.

        Raises:
            ValueError: The settings have an invalid type.
        """
        values = meta.get("tone_db", [])
        pause = meta.get("pause_ms")
        if not isinstance(values, list) or (pause is not None and not isinstance(pause, int)):
            msg = "invalid tone_db or pause_ms settings"
            raise ValueError(msg)
        return cls(tuple(values), pause)

    @classmethod
    def fit(
        cls,
        reference: Sequence[NDArray[np.float64]],
        rendered: Sequence[NDArray[np.float64]],
        pause_ms: int | None,
    ) -> Tone:
        """Fit broad, bounded corrections. An isolated spectral notch is rarely a voice trait."""
        delta = np.median(reference, axis=0) - np.median(rendered, axis=0)
        limited = np.clip(delta, -_MAX_DB, _MAX_DB)
        smooth = np.convolve(np.pad(limited, 1, mode="edge"), [0.25, 0.5, 0.25], "valid")
        return cls(tuple(float(x) for x in smooth), pause_ms)

    def apply(self, audio: NDArray[np.float32]) -> NDArray[np.float32]:
        """Keep the generated waveform's level. The normal playback limiter follows this."""
        if self.pause_ms is not None:
            audio = _shorten(audio, self.pause_ms)
        if not self.bands or not audio.size:
            return audio
        size = 1 << (len(audio) + 4095).bit_length()
        hz = np.maximum(np.fft.rfftfreq(size, 1 / _RATE), 1)
        gains = np.interp(np.log2(hz), np.log2(_CENTRES), self.bands)
        shaped = np.fft.irfft(np.fft.rfft(audio, size) * 10 ** (gains / 20), size)[: len(audio)]
        power = float(shaped @ shaped)
        if power:
            shaped *= np.sqrt(float(audio @ audio) / power)
        return shaped.astype(np.float32)
