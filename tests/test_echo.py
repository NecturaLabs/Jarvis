"""The echo check (#86): a microphone request that the speakers played is told from the owner's."""

from typing import TYPE_CHECKING

import numpy as np
import pytest

from jarvis_host.audio import FRAME, RATE
from jarvis_host.echo import MIN_PEAK, MIN_SHARE, RING_S, SOUND_PEAK, PcEcho, echo_of

if TYPE_CHECKING:
    from collections.abc import Callable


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


class _Clock:
    def __init__(self) -> None:
        super().__init__()
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _frame(value: int) -> np.ndarray:
    return np.full(FRAME, value, dtype=np.int16)


def test_the_ring_keeps_the_last_seconds_in_order() -> None:
    clock = _Clock()
    ring = PcEcho(clock)
    slots = round(RING_S * RATE / FRAME)
    for value in range(slots + 3):
        ring.feed(_frame(value))

    kept = ring.snapshot().reshape(-1, FRAME)[:, 0]

    assert kept.tolist() == list(range(3, slots + 3))


def test_the_ring_leaves_out_frames_older_than_it_keeps() -> None:
    clock = _Clock()
    ring = PcEcho(clock)
    ring.feed(_frame(1))
    clock.now += RING_S + 1
    ring.feed(_frame(2))

    assert ring.snapshot().reshape(-1, FRAME)[:, 0].tolist() == [2]


def test_the_ring_forgets_everything() -> None:
    ring = PcEcho(_Clock())
    ring.feed(_frame(5))

    ring.forget()

    assert ring.snapshot().size == 0


def test_the_ring_keeps_silence_for_a_quiet_frame_and_notes_when_sound_played() -> None:
    clock = _Clock()
    ring = PcEcho(clock)
    ring.feed(_frame(SOUND_PEAK))  # not louder than the floor
    assert ring.sound_at is None

    ring.feed(_frame(SOUND_PEAK + 1), quiet=True)  # Jarvis's own voice in it
    assert ring.sound_at is None
    clock.now = 105.0
    ring.feed(_frame(-SOUND_PEAK - 1))

    assert ring.sound_at == pytest.approx(105.0)
    assert ring.snapshot().reshape(-1, FRAME)[:, 0].tolist() == [SOUND_PEAK, 0, -SOUND_PEAK - 1]


def test_the_copy_kept_for_a_request_is_what_played_when_its_capture_ended() -> None:
    ring = PcEcho(_Clock())
    request = np.ones(8, dtype=np.int16)
    ring.feed(_frame(1))
    ring.keep_for(request)
    ring.feed(_frame(2))  # played after the capture ended: not the request's

    assert ring.copies == 1
    assert ring.taken_for(request).reshape(-1, FRAME)[:, 0].tolist() == [1]
    assert ring.copies == 0  # held no longer than its check


class _PausedWhenFirstLetGo(PcEcho):
    """A ring whose pause lands the moment its lock is first let go, as another thread's would."""

    def __init__(self, clock: Callable[[], float], monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(clock)
        self.armed = False
        self._real = self._lock
        monkeypatch.setattr(self, "_lock", self)

    def __enter__(self) -> None:
        self._real.acquire()

    def __exit__(self, *exc: object) -> None:
        self._real.release()
        if self.armed:
            self.armed = False
            self.forget()


def test_a_pause_that_lands_while_a_copy_is_kept_drops_that_copy_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A capture ends as Jarvis is paused: the copy it keeps would be the call's audio (ADR 0015).
    ring = _PausedWhenFirstLetGo(_Clock(), monkeypatch)
    ring.feed(_frame(1))
    ring.armed = True

    ring.keep_for(np.ones(8, dtype=np.int16))

    assert ring.copies == 0
    assert ring.snapshot().size == 0


def test_taking_a_copy_drops_older_ones_left_unchecked_and_falls_back_to_what_is_kept() -> None:
    ring = PcEcho(_Clock())
    dropped, request, other = (np.ones(8, dtype=np.int16) for _ in range(3))
    ring.feed(_frame(1))
    ring.keep_for(dropped)  # a capture never answered
    ring.keep_for(request)

    ring.taken_for(request)

    assert ring.copies == 0
    assert ring.taken_for(other).reshape(-1, FRAME)[:, 0].tolist() == [1]  # none kept: now's


def test_forgetting_drops_the_copies_kept_for_requests_too() -> None:
    # A pause or the end of the stream: the call's audio goes, not only the ring (ADR 0015).
    ring = PcEcho(_Clock())
    request = np.ones(8, dtype=np.int16)
    ring.feed(_frame(1))
    ring.keep_for(request)

    ring.forget()
    ring.feed(_frame(2))

    assert ring.copies == 0
    assert ring.taken_for(request).reshape(-1, FRAME)[:, 0].tolist() == [2]


def test_the_ring_outlives_the_end_of_the_stream_by_its_own_length_then_goes() -> None:
    # A clip or a call that ends with the caller's words: the microphone's capture of their echo
    # ends after the stream does, and its check still needs them (#86).
    clock = _Clock()
    ring = PcEcho(clock)
    ring.feed(_frame(1))
    ring.end()
    clock.now += RING_S - 1
    ring.expire()
    assert ring.snapshot().reshape(-1, FRAME)[:, 0].tolist() == [1]  # still held

    clock.now += 2
    ring.expire()
    clock.now -= RING_S + 1  # look back to when it played
    assert ring.snapshot().size == 0  # gone from memory, not only out of reach


def test_a_copy_kept_after_the_stream_ended_is_still_there_for_its_check() -> None:
    clock = _Clock()
    ring = PcEcho(clock)
    request = np.ones(8, dtype=np.int16)
    ring.feed(_frame(1))
    ring.keep_for(request)
    ring.end()
    clock.now += 2
    ring.expire()

    assert ring.taken_for(request).reshape(-1, FRAME)[:, 0].tolist() == [1]


def test_a_new_stream_keeps_the_ring_from_expiring() -> None:
    clock = _Clock()
    ring = PcEcho(clock)
    ring.end()
    ring.feed(_frame(3))
    clock.now += RING_S + 1
    ring.expire()
    clock.now -= RING_S + 1

    assert ring.snapshot().reshape(-1, FRAME)[:, 0].tolist() == [3]


def test_a_copy_left_unchecked_goes_once_it_is_as_old_as_the_ring() -> None:
    # A capture that never became a request (too short, an answer): others' words are not kept.
    clock = _Clock()
    ring = PcEcho(clock)
    ring.feed(_frame(1))
    ring.keep_for(np.ones(8, dtype=np.int16))
    clock.now += RING_S - 1
    ring.expire()
    assert ring.copies == 1

    clock.now += 2
    ring.expire()

    assert ring.copies == 0
