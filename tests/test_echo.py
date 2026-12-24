"""The echo check (#86): a microphone request that the speakers played is told from the owner's."""

import numpy as np
import pytest

from jarvis_host.audio import RATE
from jarvis_host.echo import MIN_PEAK, MIN_SHARE, echo_of


def _speech(seconds: float, seed: int, level: float = 6000.0) -> np.ndarray:
    """Speech-like sound: voiced syllables with a moving pitch, some noisy ones, short gaps."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(seconds * RATE))
    at = 0
    while at < out.size:
        length = min(int(rng.uniform(0.12, 0.35) * RATE), out.size - at)
        t = np.arange(length)
        pitch = rng.uniform(90, 240) * (1 + 0.1 * np.sin(2 * np.pi * rng.uniform(1, 4) * t / RATE))
        phase = 2 * np.pi * np.cumsum(pitch) / RATE
        if rng.random() < 0.3:
            syllable = rng.normal(size=length) * 0.6
        else:
            syllable = sum(np.sin(k * phase) * rng.uniform(0.3, 1.0) / k for k in range(1, 25))
        out[at : at + length] = syllable * np.sin(np.pi * t / max(1, length)) ** 0.7
        at += length + int(rng.uniform(0.03, 0.15) * RATE)
    return out * level / np.sqrt(np.mean(out**2))


def _room(
    sound: np.ndarray,
    seed: int,
    *,
    delay_s: float,
    gain: float,
    tail_s: float = 0.4,
    tail_db: float = 0.0,
) -> np.ndarray:
    """Play `sound` into a room: delayed, quieter, reverberant and dulled by a small speaker.

    The reverberation dies away by 60 dB over `tail_s`, `tail_db` louder than the direct sound.
    """
    rng = np.random.default_rng(seed)
    tail_n = int(tail_s * RATE)
    tail = rng.normal(size=tail_n) * np.exp(-6.9 * np.arange(tail_n) / tail_n)
    tail *= 10 ** (tail_db / 20) / np.sqrt(np.sum(tail**2))
    response = np.zeros(int(delay_s * RATE) + tail_n)
    response[int(delay_s * RATE)] = 1.0
    response[int(delay_s * RATE) :] += tail
    size = 1 << (sound.size + response.size).bit_length()
    heard = np.fft.irfft(np.fft.rfft(sound, size) * np.fft.rfft(response, size), size)
    return np.convolve(heard[: sound.size], np.ones(5) / 5, "same") * gain


def _int16(sound: np.ndarray) -> np.ndarray:
    return np.clip(sound, -32768, 32767).astype(np.int16)


def _noise(size: int, seed: int, rms: float) -> np.ndarray:
    return np.random.default_rng(seed).normal(size=size) * rms


PC = _speech(10, seed=1)
PLAYED = PC[int(5.5 * RATE) : int(10 * RATE)]  # the last 4.5 s, heard again by the microphone


@pytest.mark.parametrize(
    ("delay_s", "gain", "snr_db"),
    [(0.04, 0.08, 20.0), (0.003, 0.5, 20.0), (0.15, 0.01, 10.0)],
)
def test_an_echo_of_pc_audio_in_the_microphone_is_caught(
    delay_s: float, gain: float, snr_db: float
) -> None:
    wet = _room(PLAYED, 7, delay_s=delay_s, gain=gain)
    mic = wet + _noise(wet.size, 8, np.sqrt(np.mean(wet**2)) / 10 ** (snr_db / 20))

    found = echo_of(_int16(mic), _int16(PC))

    assert found.echo
    assert found.peak >= MIN_PEAK
    assert found.share >= MIN_SHARE
    assert found.lag_s == pytest.approx(delay_s, abs=0.03)


@pytest.mark.parametrize("seed", [9, 10])
def test_an_echo_in_a_room_whose_reverberation_outlasts_a_syllable_is_caught(seed: int) -> None:
    # A 0.7 s tail, louder than the direct sound: the share is taken over spans long enough to
    # explain much of it, so the tail does not read as the owner's own voice.
    wet = _room(PLAYED, seed, delay_s=0.02, gain=0.02, tail_s=0.7, tail_db=3.0)
    mic = wet + _noise(wet.size, 8, np.sqrt(np.mean(wet**2)) / 10)

    found = echo_of(_int16(mic), _int16(PC))

    assert found.echo
    assert found.share >= MIN_SHARE


def test_an_echo_caught_after_the_pc_audio_ended_too() -> None:
    # The microphone's capture runs on past the PC audio kept: the echo is found where it overlaps.
    wet = _room(PLAYED, 7, delay_s=0.04, gain=0.08)
    mic = np.concatenate((wet, np.zeros(RATE)))
    mic += _noise(mic.size, 9, 40)

    assert echo_of(_int16(mic), _int16(PC)).echo


@pytest.mark.parametrize("seed", [11, 12, 13])
def test_independent_speech_is_not_an_echo(seed: int) -> None:
    own = _speech(4.5, seed, level=3000) + _noise(int(4.5 * RATE), seed, 30)

    found = echo_of(_int16(own), _int16(PC))

    assert not found.echo
    assert found.peak < MIN_PEAK


def test_silence_is_not_an_echo() -> None:
    quiet = _int16(_noise(int(4.5 * RATE), 3, 5))

    assert not echo_of(quiet, _int16(PC)).echo  # nothing said at the microphone
    assert not echo_of(_int16(PLAYED), _int16(_noise(PC.size, 4, 5))).echo  # nothing played
    assert not echo_of(np.zeros(0, np.int16), np.zeros(0, np.int16)).echo


@pytest.mark.parametrize("below_db", [-20.0, -10.0, -6.0])
def test_the_owner_speaking_over_quiet_pc_audio_is_not_an_echo(below_db: float) -> None:
    # The speakers' sound under the owner's voice lines up with the PC audio, but explains little.
    own = _speech(4.5, 21, level=3000)
    wet = _room(PLAYED, 7, delay_s=0.04, gain=1.0)
    wet *= np.sqrt(np.mean(own**2) / np.mean(wet**2)) * 10 ** (below_db / 20)
    mic = own + wet + _noise(own.size, 22, 20)

    found = echo_of(_int16(mic), _int16(PC))

    assert not found.echo
    assert found.share < MIN_SHARE


def test_a_request_shorter_than_the_least_overlap_is_never_an_echo() -> None:
    short = _room(PLAYED[: RATE // 4], 7, delay_s=0.04, gain=0.5)

    assert not echo_of(_int16(short), _int16(PC)).echo
