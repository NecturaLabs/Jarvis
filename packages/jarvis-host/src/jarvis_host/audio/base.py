"""What the audio modules share: the sample rate and frame, the errors, resampling to 16 kHz."""

import functools
import math
from typing import TYPE_CHECKING

import numpy as np
import onnxruntime as ort

from jarvis import contract

if TYPE_CHECKING:
    from numpy.typing import NDArray


RATE: int = contract.LIMITS["audio"]["rate_hz"]
FRAME = 1280  # 80 ms, the wake model's step
STOP_WAIT_S = 5.0  # how long a capture process gets to exit before it is killed


def quiet_session_options(threads: int = 1) -> ort.SessionOptions:
    """Return ONNX Runtime options that never spin-wait: one thread, for a small streaming model.

    The defaults start a thread per core that spins between calls, which kept about three cores
    busy while Jarvis only waited for the wake word.
    """
    options = ort.SessionOptions()
    options.inter_op_num_threads = 1
    options.intra_op_num_threads = threads
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.add_session_config_entry("session.inter_op.allow_spinning", "0")
    return options


class AudioError(Exception):
    """The microphone, transcriber or speaker failed."""


class AudioProgramStoppedError(AudioError):
    """An audio program was ended because its request was cancelled."""


class ControlTimeoutError(AudioError):
    """A sound or media command was sent and did not answer in time: it may have taken effect."""


RESAMPLE_ZERO_CROSSINGS = 32  # sinc lobes each side of a sample: a transition band about 1 kHz wide
RESAMPLE_BETA = 8.6  # Kaiser window shape: stopband about 80 dB down
RESAMPLE_BLOCK = 8000  # output samples worked on at a time


@functools.lru_cache(maxsize=4)
def _resampling_filter(rate: int, target: int) -> tuple[int, int, int, NDArray[np.float32]]:
    """Return (up, down, half, weights) to resample to `target` with a windowed-sinc low-pass.

    Output sample n sits at input time n * down / up. `weights[r]` holds the `2 * half` taps for
    the outputs whose position is r / up past an input sample, each row summing to 1.
    """
    divisor = math.gcd(target, rate)
    up, down = target // divisor, rate // divisor
    cutoff = 0.45 * min(1.0, target / rate)  # 90% of the lower Nyquist rate
    half = math.ceil(RESAMPLE_ZERO_CROSSINGS / (2 * cutoff))
    t = np.arange(1 - half, half + 1)[None, :] - (np.arange(up)[:, None] / up)
    window = np.i0(RESAMPLE_BETA * np.sqrt(np.clip(1 - (t / half) ** 2, 0, None)))
    weights = np.sinc(2 * cutoff * t) * window / np.i0(RESAMPLE_BETA)
    weights /= weights.sum(axis=1, keepdims=True)
    return up, down, half, weights.astype(np.float32)


def to_16k(pcm: bytes, rate: int) -> NDArray[np.int16]:
    """Return int16 `pcm` at `rate` resampled to 16 kHz with a low-pass first.

    Whatever the voice puts above 8 kHz is filtered out (a plain interpolation would fold it into
    the band the wake model listens to), so the check hears what the microphone would.
    """
    return resample_pcm(pcm, rate, RATE)


def resample_pcm(pcm: bytes | bytearray, rate: int, target: int) -> NDArray[np.int16]:
    """Return mono int16 samples at `target`, filtering out frequencies above its range."""
    samples = np.frombuffer(pcm, dtype=np.int16)
    if rate == target or samples.size == 0:
        return samples.copy()
    up, down, half, weights = _resampling_filter(rate, target)
    count = samples.size * up // down
    padded = np.pad(samples.astype(np.float32), (half, half + 1))
    taps = np.arange(2 * half)
    out = np.empty(count, dtype=np.float32)
    for first in range(0, count, RESAMPLE_BLOCK):
        n = np.arange(first, min(first + RESAMPLE_BLOCK, count)) * down
        window = padded[(n // up)[:, None] + taps[None, :] + 1]
        out[first : first + n.size] = np.einsum("nk,nk->n", window, weights[n % up])
    return np.clip(np.rint(out), -32768, 32767).astype(np.int16)
