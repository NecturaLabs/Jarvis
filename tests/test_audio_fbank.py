"""Mel filter banks against the numbers Kaldi's own code gives for the same sound."""

import numpy as np
import pytest

from jarvis_host.audio.fbank import fbank

T = np.arange(1600) / 16000
TONES = (0.3 * np.sin(2 * np.pi * 440 * T) + 0.1 * np.sin(2 * np.pi * 3000 * T)).astype(np.float32)


def test_the_default_bands_are_kaldis() -> None:
    bands = fbank(TONES, 16000)

    assert bands.shape == (8, 80)  # whole frames only
    # kaldi-native-fbank 1.23.3, no dither
    assert bands[3, [0, 10, 20, 40, 60, 79]] == pytest.approx(
        [-11.968, -5.592, -8.375, -15.645, -14.086, -15.942], abs=0.01
    )


def test_other_frames_and_a_hamming_window_are_kaldis_too() -> None:
    bands = fbank(TONES, 16000, bins=60, frame=640, hop=128, window="hamming")

    assert bands.shape == (8, 60)
    # torchaudio 2.11.1 `compliance.kaldi.fbank`, 40 ms and 8 ms, no dither
    assert bands[2, [0, 10, 20, 40, 59]] == pytest.approx(
        [-7.264, 4.777, -6.630, 4.155, -6.783], abs=0.01
    )


def test_sound_shorter_than_a_frame_has_no_bands() -> None:
    assert fbank(TONES[:399], 16000).shape == (0, 80)
