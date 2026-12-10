"""Log mel filter banks as Kaldi computes them, which speech models are trained on."""

import functools
from typing import TYPE_CHECKING, Literal

import numpy as np

if TYPE_CHECKING:
    from numpy.typing import NDArray

PREEMPHASIS = 0.97
LOW_HZ = 20.0
FLOOR = float(np.finfo(np.float32).eps)

type Window = Literal["povey", "hamming"]


def _mel(hz: NDArray[np.float64] | float) -> NDArray[np.float64]:
    return 1127.0 * np.log1p(np.asarray(hz, np.float64) / 700.0)


@functools.cache
def _bank(rate: int, fft: int, bins: int) -> NDArray[np.float64]:
    """Return `bins` triangles, evenly spaced in mel, over the `fft // 2 + 1` frequencies."""
    low, high = _mel(LOW_HZ), _mel(rate / 2)
    edges = low + (high - low) / (bins + 1) * np.arange(bins + 2)
    mel = _mel(np.arange(fft // 2) * rate / fft)
    left, centre, right = (edges[i : i + bins, None] for i in range(3))
    rising, falling = (mel - left) / (centre - left), (right - mel) / (right - centre)
    triangles = np.maximum(0.0, np.minimum(rising, falling))
    return np.pad(triangles, ((0, 0), (0, 1)))  # Kaldi leaves the highest frequency out


def fbank(  # ruff: ignore[too-many-parameters] - Kaldi's own options, by name
    samples: NDArray[np.float32],
    rate: int,
    *,
    bins: int = 80,
    frame: int | None = None,
    hop: int | None = None,
    window: Window = "povey",
) -> NDArray[np.float32]:
    """Return `samples`' log mel energies, one row of `bins` for each frame that fits whole.

    `frame` and `hop` are in samples; left out, they are 25 and 10 ms. No noise is added
    (Kaldi's dither), so the same sound always gives the same numbers.
    """
    frame, hop = frame or rate * 25 // 1000, hop or rate // 100
    if len(samples) < frame:
        return np.zeros((0, bins), np.float32)
    shape = np.hamming(frame) if window == "hamming" else np.hanning(frame) ** 0.85
    fft = 1 << (frame - 1).bit_length()
    frames = np.lib.stride_tricks.sliding_window_view(samples.astype(np.float64), frame)[::hop]
    cut = frames - frames.mean(axis=1, keepdims=True)
    cut -= PREEMPHASIS * np.concatenate([cut[:, :1], cut[:, :-1]], axis=1)
    power = np.abs(np.fft.rfft(cut * shape, fft, axis=1)) ** 2
    return np.log(np.maximum(power @ _bank(rate, fft, bins).T, FLOOR)).astype(np.float32)
