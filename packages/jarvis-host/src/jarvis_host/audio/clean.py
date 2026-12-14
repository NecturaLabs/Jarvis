"""Removes background noise from speech with MossFormer2 on ONNX Runtime, on this PC's CPU.

MossFormer2_SE_48K (ClearerVoice-Studio, Apache-2.0) hears 48 kHz sound as mel bands and answers
how much of each frequency is speech; the rest is turned down. Nothing is generated, so who is
speaking stays the same. `tools/export_speech_models.py` makes the model file.
"""

import functools
import logging
import math
from typing import TYPE_CHECKING

import numpy as np
import onnxruntime as ort

from jarvis_host.audio.base import RATE, quiet_session_options
from jarvis_host.audio.fbank import fbank

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from numpy.typing import NDArray

log = logging.getLogger(__name__)

CLEANER_MODEL = "clean/mossformer2_se_48k.onnx"  # under `data_dir`
CLEAN_RATE = 48000  # what the model hears and answers in

BANDS = 60
FRAME, HOP = 1920, 384  # 40 ms and 8 ms, in samples at CLEAN_RATE
WINDOW_S, OVERLAP_S = 20, 2  # a longer recording is cleaned in parts that fade into each other
LEVEL = 0.9  # the peak a recording is brought to first: the model learned from speech, not murmurs
DELTA = np.arange(-2, 3, dtype=np.float32) / 10  # how the bands change, over five frames
THREADS = 4
# The share of the original left in a recording for speech to text: Whisper made fewest mistakes
# with half, in noise and out of it (docs/models.md, Cleaning a recording).
HEARING_KEEP = 0.5


@functools.cache
def _session(model: str) -> ort.InferenceSession:
    """Load the model once per process; a session may run from several threads at once."""
    return ort.InferenceSession(
        model, quiet_session_options(THREADS), providers=["CPUExecutionProvider"]
    )


def _length(count: int, rate: int, to: int) -> int:
    return count * to // rate


def resampled(samples: NDArray[np.float32], rate: int, to: int) -> NDArray[np.float32]:
    """Return `samples` at `to` Hz with every frequency both rates hold.

    `base.resample_pcm` leaves out the top tenth, where a sharp s is: the wake word does without it.
    """
    if rate == to:
        return samples
    step = rate // math.gcd(rate, to)
    edge = step * -(-rate // 50 // step)  # 20 ms of silence each side, for the filter's ringing
    padded = np.pad(samples, (edge, edge + -len(samples) % step))
    count = len(padded) * to // rate
    spectrum = np.fft.rfft(padded)[: count // 2 + 1]
    wide = np.fft.irfft(spectrum, count) * (to / rate)
    skip = edge * to // rate
    return wide[skip : skip + _length(len(samples), rate, to)].astype(np.float32)


def _slope(bands: NDArray[np.float32]) -> NDArray[np.float32]:
    around = np.pad(bands, ((2, 2), (0, 0)), mode="edge")
    slope = np.lib.stride_tricks.sliding_window_view(around, 5, axis=0) @ DELTA
    return slope.astype(np.float32)


class Cleaner:
    """MossFormer2 speech enhancement: speech in, the same speech with less behind it out."""

    def __init__(self, model: Path) -> None:
        """Load the model file (`CLEANER_MODEL` under `data_dir`), about 0.3 GB of RAM."""
        super().__init__()
        self._session = _session(str(model))

    def __call__(
        self, samples: NDArray[np.int16], rate: int, *, to: int | None = None, keep: float = 0.0
    ) -> NDArray[np.int16]:
        """Return mono `samples` cleaned, at `to` Hz (`rate` when left out) and as loud as before.

        `keep` is the share of the original sound mixed back in. Speech recognition does best
        with some (docs/models.md): what cleaning takes of a faint word is still there.
        """
        to = to or rate
        peak = float(np.abs(samples.astype(np.float32)).max(initial=0))
        if peak == 0:
            return np.zeros(_length(len(samples), rate, to), np.int16)
        gain = LEVEL * 32767 / peak
        wide = resampled(samples * np.float32(gain), rate, CLEAN_RATE)
        mixed = keep * wide + (1 - keep) * self._cleaned(wide)
        back = resampled(mixed, CLEAN_RATE, to)[: _length(len(samples), rate, to)]
        return np.clip(np.rint(back / gain), -32768, 32767).astype(np.int16)

    def _cleaned(self, wide: NDArray[np.float32]) -> NDArray[np.float32]:
        window, overlap = WINDOW_S * CLEAN_RATE, OVERLAP_S * CLEAN_RATE
        out = np.zeros_like(wide)
        fade = np.linspace(0, 1, overlap, dtype=np.float32)
        for first in range(0, max(1, len(wide) - overlap), window - overlap):
            part = self._part(wide[first : first + window])
            if first:
                part[:overlap] *= fade
                out[first : first + overlap] *= 1 - fade
            out[first : first + len(part)] += part
        return out

    def _part(self, wide: NDArray[np.float32]) -> NDArray[np.float32]:
        # Silence after the end, so that every sample lies in a whole frame.
        frames = max(1, -((FRAME - len(wide)) // HOP) + 1)
        padded = np.pad(wide, (0, (frames - 1) * HOP + FRAME - len(wide)))
        # The model was trained on sound with this much noise added (Kaldi's dither): without it the
        # empty band above a 16 kHz recording's range reads as a hole, and speech is cut with it.
        noise = np.random.default_rng(0).standard_normal(len(padded), np.float32)
        bands = fbank(
            padded + noise, CLEAN_RATE, bins=BANDS, frame=FRAME, hop=HOP, window="hamming"
        )
        slope = _slope(bands)
        heard = np.concatenate([bands, slope, _slope(slope)], axis=1)[None]
        mask = np.asarray(self._session.run(None, {"fbank": heard})[0], np.float32)[0]
        shape = np.hamming(FRAME).astype(np.float32)
        cut = np.lib.stride_tricks.sliding_window_view(padded, FRAME)[::HOP]
        spoken = np.fft.irfft(np.fft.rfft(cut * shape, axis=1) * mask, FRAME, axis=1) * shape
        out, weight = np.zeros(len(padded)), np.zeros(len(padded))
        for i, frame in enumerate(spoken):
            out[i * HOP : i * HOP + FRAME] += frame
            weight[i * HOP : i * HOP + FRAME] += shape**2
        return (out / weight)[: len(wide)].astype(np.float32)


def for_hearing(data_dir: Path) -> Callable[[NDArray[np.int16]], NDArray[np.int16]] | None:
    """Return what readies a 16 kHz recording for speech to text, None without a usable model.

    The model is loaded here, so the first request does not wait for it.
    """
    model = data_dir / CLEANER_MODEL
    if not model.is_file():
        return None
    try:
        cleaner = Cleaner(model)
        cleaner(np.ones(RATE // 2, np.int16), RATE)  # the first run takes longest
    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - ONNX Runtime's own errors share no base class
        log.warning("recordings are not cleaned before transcribing: %s", exc)
        return None

    def ready(samples: NDArray[np.int16]) -> NDArray[np.int16]:
        try:
            return cleaner(samples, RATE, keep=HEARING_KEEP)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - a request is heard as it is instead
            log.warning("a recording is transcribed as it is: cleaning it failed: %s", exc)
            return samples

    return ready
