"""The float to 16-bit PCM conversions the voices share, sample for sample."""

import numpy as np

from jarvis_host.pcm import to_int16, to_int16_rounded

SAMPLES = np.array([-1.0, -0.99999, -0.5, -1e-9, 0.0, 0.5, 0.99999, 1.0], np.float32)


def test_voices_truncate_toward_zero() -> None:
    converted = to_int16(SAMPLES)

    assert converted.dtype == np.int16
    assert converted.tolist() == [-32767, -32766, -16383, 0, 0, 16383, 32766, 32767]


def test_clone_takes_round_to_the_nearest_step() -> None:
    converted = to_int16_rounded(SAMPLES)

    assert converted.dtype == np.int16
    assert converted.tolist() == [-32767, -32767, -16384, 0, 0, 16384, 32767, 32767]
