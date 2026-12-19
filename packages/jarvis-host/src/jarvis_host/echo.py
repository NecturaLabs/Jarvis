"""Tell a microphone request that is PC audio played through the speakers (#86).

Jarvis hears the microphone and the PC's audio apart and cancels no echo (ADR 0003), so a voice in
a call that the speakers play can reach the microphone as if the owner said it. `PcEcho` keeps the
last `RING_S` seconds the PC-audio watcher already reads, in RAM only, one copy per frame; once per
microphone request `echo_of` compares the request with them. Nothing runs while idle.

`echo_of` is a pure function in two steps:

1. GCC-PHAT finds the delay at which the PC audio best lines up with the microphone, whatever the
   gain and the room's delay. A peak standing `MIN_PEAK` times over the correlation's spread says
   the speakers played what the microphone heard, at least in part.
2. A peak alone cannot tell a caller's echo from the owner speaking while a quiet call plays: the
   faint echo under the owner's voice lines up too. So, at that delay, it measures the share of
   the microphone's power that a linear filter of the PC audio explains (the frequency-domain
   form of an echo canceller's double-talk statistic: the sum of |Sxy|^2 / Sxx over the sum of
   Syy). An echo alone explains most of it; the owner's own voice over it explains little.

Only both together make an echo (`Echo.echo`). The thresholds and how they were chosen are in
`docs/reference/voice-and-audio.md`.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from jarvis_host.audio import FRAME, RATE

if TYPE_CHECKING:
    from collections.abc import Callable

    from numpy.typing import NDArray

RING_S = 10.0  # how much of the PC audio is kept to compare a request with
OVERLAP_S = 10.0  # PC audio this recent marks a microphone request `pc_overlap`
BAND_HZ = (200.0, 3800.0)  # speech, without the hum and hiss each device adds of its own
MIN_PEAK = 12.0  # GCC-PHAT's peak over the spread of its other lags
MIN_SHARE = 0.5  # of the microphone's power in the band, the part the PC audio explains
MIN_OVERLAP_S = 0.5  # the least of the request the PC audio must cover to be weighed
SILENT_RMS = 30.0  # int16 (about -61 dBFS): a signal this quiet holds nothing to compare
SOUND_PEAK = 328  # int16 (about -40 dBFS): a PC frame louder than this played sound
# 128 ms at 16 kHz: the share's spectra are averaged over segments this long, so a room's
# reverberation that outlasts a syllable is still mostly explained by the PC audio.
SEGMENT = 2048
MIN_SEGMENTS = 2


@dataclass(frozen=True, slots=True)
class Echo:
    """What `echo_of` found: whether the request is an echo, and the numbers it decided by."""

    echo: bool
    peak: float = 0.0  # GCC-PHAT's peak over its spread
    share: float = 0.0  # of the microphone's power, the part the PC audio explains
    lag_s: float = 0.0  # how long after the PC audio the microphone heard it


NO_ECHO = Echo(echo=False)


def _fast_size(n: int) -> int:
    """Return the smallest size at least `n` with no prime factor above 5 (a fast FFT)."""
    best = 1 << max(0, (n - 1).bit_length())
    five = 1
    while five < best:
        three = five
        while three < best:
            two = three
            while two < n:
                two *= 2
            best = min(best, two)
            three *= 3
        five *= 5
    return best


def _rms(signal: NDArray[np.float32]) -> float:
    return float(np.sqrt(np.mean(signal * signal))) if signal.size else 0.0


def _share(mic: NDArray[np.float32], pc: NDArray[np.float32]) -> float:
    """Return the part of `mic`'s power in the band that a linear filter of `pc` explains.

    Both are the same length and lined up. Welch averages over half-overlapping Hann segments.
    """
    count = 1 + (mic.size - SEGMENT) // (SEGMENT // 2)
    if count < MIN_SEGMENTS:  # one segment always looks fully explained
        return 0.0
    starts = np.arange(count) * (SEGMENT // 2)
    window = np.hanning(SEGMENT).astype(np.float32)
    index = starts[:, None] + np.arange(SEGMENT)[None, :]
    spectra_y = np.fft.rfft(mic[index] * window, axis=1)
    spectra_x = np.fft.rfft(pc[index] * window, axis=1)
    freqs = np.fft.rfftfreq(SEGMENT, 1 / RATE)
    band = (freqs >= BAND_HZ[0]) & (freqs <= BAND_HZ[1])
    sxx = np.mean(np.abs(spectra_x[:, band]) ** 2, axis=0)
    syy = np.mean(np.abs(spectra_y[:, band]) ** 2, axis=0)
    sxy = np.mean(spectra_y[:, band] * np.conj(spectra_x[:, band]), axis=0)
    total = float(np.sum(syy))
    if total <= 0:
        return 0.0
    explained = float(np.sum(np.abs(sxy) ** 2 / np.maximum(sxx, total * 1e-12)))
    return min(1.0, explained / total)


def _gcc_phat(y: NDArray[np.float32], x: NDArray[np.float32]) -> tuple[float, int]:
    """Return GCC-PHAT's peak over its spread, and the lag L that lines `y[j]` up with `x[j + L]`.

    Every lag at which the two overlap is weighed: from -(len(y) - 1) to len(x) - 1.
    """
    size = _fast_size(x.size + y.size - 1)
    cross = np.fft.rfft(x, size) * np.conj(np.fft.rfft(y, size))
    freqs = np.fft.rfftfreq(size, 1 / RATE)
    band = (freqs >= BAND_HZ[0]) & (freqs <= BAND_HZ[1])
    magnitude = np.abs(cross)
    weighted = np.where(band & (magnitude > 0), cross / np.maximum(magnitude, 1e-30), 0)
    correlation = np.fft.irfft(weighted, size)
    lags = np.concatenate((correlation[size - (y.size - 1) :], correlation[: x.size]))
    best = int(np.argmax(np.abs(lags)))
    spread = float(np.std(lags))
    peak = float(abs(lags[best]) / spread) if spread > 0 else 0.0
    return peak, best - (y.size - 1)


def echo_of(mic: NDArray[np.int16], pc: NDArray[np.int16]) -> Echo:
    """Return whether `mic`, a captured request, is `pc`, PC audio, played through the speakers.

    `pc` is the PC audio kept up to the end of the capture (16 kHz, as `mic`). Every delay at
    which the two overlap is weighed, so neither needs to be lined up beforehand.
    """
    y = mic.astype(np.float32)
    x = pc.astype(np.float32)
    y -= y.mean() if y.size else 0.0
    x -= x.mean() if x.size else 0.0
    if _rms(y) < SILENT_RMS or _rms(x) < SILENT_RMS:
        return NO_ECHO
    peak, lag = _gcc_phat(y, x)
    start = max(0, -lag)
    end = min(y.size, x.size - lag)
    lag_s = round((x.size - lag - y.size) / RATE, 3)  # PC end to mic end, at this delay
    if end - start < MIN_OVERLAP_S * RATE:
        return Echo(echo=False, peak=peak, lag_s=lag_s)
    share = _share(y[start:end], x[start + lag : end + lag])
    return Echo(echo=peak >= MIN_PEAK and share >= MIN_SHARE, peak=peak, share=share, lag_s=lag_s)


class PcEcho:
    """The last `RING_S` seconds of PC audio, to compare microphone requests with (`echo_of`).

    `feed` takes each frame the PC-audio watcher reads, with one copy into a ring and one peak
    check. `snapshot` returns what is kept, oldest first, and frames older than `RING_S` are left
    out of it. As a microphone capture ends, `keep_for` copies what is kept for that request, and
    its check takes the copy out (`taken_for`); a copy no check took goes once it is `RING_S` old
    (`expire`). When the stream ends (`end`) the ring is held `RING_S` longer, for a microphone
    capture of its last words still being taken, then `expire` drops it. `forget` drops the ring
    and every copy at once. RAM only: nothing is written or transcribed.
    """

    def __init__(self, clock: Callable[[], float]) -> None:
        """Time frames by `clock` (the voice loop's)."""
        super().__init__()
        self._clock = clock
        self._slots = round(RING_S * RATE / FRAME)
        self._ring = np.zeros((self._slots, FRAME), dtype=np.int16)
        self._times = np.full(self._slots, -np.inf)
        self._next = 0
        self._lock = threading.Lock()
        # Each copy by the request it was taken for and when, the newest last; two at most.
        self._copies: deque[tuple[NDArray[np.int16], NDArray[np.int16], float]] = deque(maxlen=2)
        self._ended_at: float | None = None  # when the stream ended, while the ring outlives it
        self.sound_at: float | None = None  # when the PC audio last played sound

    def feed(self, frame: NDArray[np.int16], *, quiet: bool = False) -> None:
        """Keep `frame`; with `quiet` keep silence in its place (Jarvis's own voice in it)."""
        now = self._clock()
        with self._lock:
            self._ended_at = None
            slot = self._next
            if quiet or frame.size != FRAME:
                self._ring[slot] = 0
            else:
                self._ring[slot] = frame
                if frame.max() > SOUND_PEAK or frame.min() < -SOUND_PEAK:
                    self.sound_at = now
            self._times[slot] = now
            self._next = (slot + 1) % self._slots

    def forget(self) -> None:
        """Drop every frame and copy kept (Jarvis paused, the PC slept, the stream ended)."""
        with self._lock:
            self._wipe()

    def _wipe(self) -> None:  # under the lock
        self._ring[:] = 0
        self._times[:] = -np.inf
        self._next = 0
        self._copies.clear()
        self._ended_at = None

    def end(self) -> None:
        """The stream ended: hold what is kept `RING_S` longer, then `expire` drops it."""
        with self._lock:
            self._ended_at = self._clock()

    def expire(self) -> None:
        """Drop a copy no check took once it is `RING_S` old, and the ring `RING_S` after `end`."""
        if self._ended_at is None and not self._copies:
            return  # nothing to drop: the usual case, cheap enough for every microphone frame
        now = self._clock()
        with self._lock:
            while self._copies and now - self._copies[0][2] >= RING_S:
                self._copies.popleft()
            if self._ended_at is not None and now - self._ended_at >= RING_S:
                self._wipe()

    @property
    def copies(self) -> int:
        """How many copies kept for requests are held."""
        with self._lock:
            return len(self._copies)

    def keep_for(self, request: NDArray[np.int16]) -> None:
        """Copy what is kept now for `request`, a microphone capture that just ended."""
        self.expire()
        now = self._clock()
        # One hold of the lock, so a `forget` lands before the copy is taken or after it is kept.
        with self._lock:
            self._copies.append((request, self._fresh(now), now))

    def taken_for(self, request: NDArray[np.int16]) -> NDArray[np.int16]:
        """Take out the copy kept for `request`, with any older one; with none, what is kept now."""
        with self._lock:
            while self._copies:
                heard, copy, _kept_at = self._copies.popleft()
                if heard is request:
                    return copy
        return self.snapshot()

    def snapshot(self) -> NDArray[np.int16]:
        """Return the frames of the last `RING_S` seconds, oldest first, as one signal."""
        now = self._clock()
        with self._lock:
            return self._fresh(now)

    def _fresh(self, now: float) -> NDArray[np.int16]:  # under the lock
        order = np.roll(np.arange(self._slots), -self._next)
        fresh = order[self._times[order] > now - RING_S - FRAME / RATE]
        return self._ring[fresh].reshape(-1)
