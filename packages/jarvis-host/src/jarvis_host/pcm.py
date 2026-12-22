"""Samples as every voice makes them: float to 16-bit PCM, and its pieces as one.

Full scale (1.0) becomes 32767. Neither clips: the caller keeps the samples within [-1, 1],
past which they would wrap around.
"""

from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Iterable

    from numpy.typing import NDArray


def nothing() -> None:
    """Do nothing: a voice's `between` when nobody waits for it or stops it."""


def joined(pieces: Iterable[NDArray[np.int16]]) -> NDArray[np.int16]:
    """Return the pieces a voice speaks as one, empty when it said nothing."""
    parts = list(pieces)
    return np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)


def to_int16(samples: NDArray[np.floating]) -> NDArray[np.int16]:
    """Return `samples` as 16-bit PCM, truncated toward zero, as every voice speaks."""
    return (samples * 32767).astype(np.int16)


def to_int16_rounded(samples: NDArray[np.floating]) -> NDArray[np.int16]:
    """Return `samples` as 16-bit PCM, rounded to the nearest step, as voice cloning does."""
    return np.rint(samples * 32767).astype(np.int16)
