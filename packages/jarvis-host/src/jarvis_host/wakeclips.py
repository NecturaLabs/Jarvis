"""The audio of microphone wakes, kept to retrain the wake word (`audio.keep_wake_clips`, ADR 0038).

Off by default, since it records the microphone. A clip is what the detector scored up to a wake
(`audio.Detection`) and about a second of the microphone after it, as a WAV file with a JSON file
beside it: the wake word, its score, the score it needed, the time and how the wake ended. The
newest `KEPT` stay. The tries before a wake that fell short of its score (`audio.NearMiss`) are
written beside it as `near-` clips with `kind: "near_miss"`, the newest `NEAR_KEPT` of them. A wake
PC audio heard too is dropped, never written, with its tries. Clips are written on a thread of
their own, and a failure is logged and goes no further.

Each try heard while idle is also counted for the audit (`WakeClips.peak`), numbers only.
"""

import io
import json
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, Protocol

import numpy as np

from jarvis.files import write_atomic_bytes
from jarvis.secretfile import private_folder, write_private
from jarvis_host.audio import FRAME, RATE, AudioError, write_wav

if TYPE_CHECKING:
    import collections
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis_host.audio import Detection

log = logging.getLogger(__name__)

type WakeEnd = Literal["no_request", "cut_off", "answered"]  # how a wake ended

KEPT = 200  # the newest clips kept
AFTER_FRAMES = math.ceil(RATE / FRAME)  # the microphone kept after a wake: about a second
# A clip is written this long after its wake ended, so that PC audio reporting the same wake late
# (`voice.WAKE_DEDUPE_S`) can still drop it.
SETTLE_S = 2.0
MAX_PENDING = 8  # the most wakes held in memory at once
NEAR_KEPT = 200  # the newest near-miss clips kept, counted apart from the wakes
NEAR_AUDIT_S = 5.0  # a try is audited at most this often


class _Audit(Protocol):
    def record(self, event: str, **fields: object) -> None: ...


class _Mic(Protocol):
    def frames(self) -> Iterator[NDArray[np.int16]]: ...
    def drain(self) -> None: ...


@dataclass(slots=True, eq=False)
class _Clip:
    wake_at: float  # the voice loop's name for the wake
    detection: Detection
    ns: int  # when it was heard, on the wall clock
    frames: list[NDArray[np.int16]]
    room: int = AFTER_FRAMES  # frames still to be added after the wake
    outcome: WakeEnd | None = None  # None while the wake has not ended


def _wait(event: threading.Event, seconds: float) -> bool:
    return event.wait(seconds)


class TappedMic:
    """A microphone whose frames the wake clips see too: what follows a wake is part of it."""

    def __init__(
        self,
        mic: _Mic,
        clips: WakeClips | None,
        forget: Callable[[], None],
        dictating: Callable[[], bool | None],
        ring: collections.deque[NDArray[np.int16]] | None = None,
    ) -> None:
        """Read `mic`, showing each frame to `clips` (None: no clips, only `forget` is called).

        `ring` keeps the last frames read for the voice library's wake recordings: references to
        frames already read, one append a frame. It holds only an unbroken run of them: emptied
        at a drain and a failed capture, and while and after the owner dictates.

        `forget` drops the audio the detector kept: it is called where the audio so far must not
        lead a later wake's clip or recording (`jarvis_host.voicelibrary`), at a drain, a failed
        capture and while and after `dictating`.
        """
        super().__init__()
        self._mic = mic
        self._clips = clips
        self._forget = forget
        self._dictating = dictating
        self._dictated = False  # the last frame was read while the owner dictated
        self._ring = ring

    def frames(self) -> Iterator[NDArray[np.int16]]:
        """Yield the microphone's frames; a capture that fails ends what a clip is given.

        Raises:
            AudioError: as the microphone's own `frames` does.
        """
        try:
            for frame in self._mic.frames():  # a plain loop: closing this closes nothing else
                self._show(frame)
                yield frame
        except AudioError:
            self._forget()
            if self._ring is not None:
                self._ring.clear()
            if self._clips is not None:
                self._clips.cut()
            raise

    def _show(self, frame: NDArray[np.int16]) -> None:
        dictated = self._dictating() is True
        if dictated or self._dictated:
            self._forget()
        self._dictated = dictated
        if self._ring is not None:
            if dictated:
                self._ring.clear()
            else:
                self._ring.append(frame)
        if self._clips is None:
            return
        if dictated:
            self._clips.cut()
        else:
            self._clips.feed(frame)

    def drain(self) -> None:
        """Drop the frames captured so far, which no clip or wake recording is given."""
        self._forget()
        if self._ring is not None:
            self._ring.clear()
        if self._clips is not None:
            self._clips.cut()
        self._mic.drain()


class WakeClips:
    """Holds each microphone wake until it has ended, then writes it to `folder`."""

    def __init__(
        self,
        folder: Path,
        *,
        settle_s: float = SETTLE_S,
        wait: Callable[[threading.Event, float], bool] = _wait,
        audit: _Audit | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Keep clips in `folder`, each written `settle_s` after its wake ended.

        Tries heard while idle (`peak`) are recorded to `audit`, at most one every
        `NEAR_AUDIT_S` of `clock`'s seconds.
        """
        super().__init__()
        self._folder = folder
        self._settle_s = settle_s
        self._wait = wait
        self._audit = audit
        self._clock = clock
        self._audited_at: float | None = None  # when the last try was audited
        self._skipped = 0  # tries not audited since
        self._lock = threading.Lock()
        self._clips: list[_Clip] = []  # not yet written, oldest first
        self._closing = threading.Event()
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-wake-clips")

    def tap(
        self,
        mic: _Mic,
        forget: Callable[[], None] = lambda: None,
        dictating: Callable[[], bool | None] = lambda: False,
    ) -> TappedMic:
        """Return `mic` with its frames shown to these clips too (`TappedMic`)."""
        return TappedMic(mic, self, forget, dictating)

    def peak(self, model: str, score: float) -> None:
        """Count a try at the wake word that fell short while idle: numbers only, rate-limited.

        One `wake_near_miss` audit event for the first, then for the first `NEAR_AUDIT_S` later,
        with how many tries were left out since the last (`skipped`).
        """
        if self._audit is None:
            return
        now = self._clock()
        with self._lock:
            if self._audited_at is not None and now - self._audited_at < NEAR_AUDIT_S:
                self._skipped += 1
                return
            skipped, self._skipped, self._audited_at = self._skipped, 0, now
        self._audit.record("wake_near_miss", model=model, score=round(score, 2), skipped=skipped)

    def heard(self, wake_at: float, detection: Detection) -> None:
        """Hold the wake at `wake_at` until `end` says how it ended."""
        clip = _Clip(wake_at, detection, time.time_ns(), list(detection.frames))
        with self._lock:
            self._clips = [*self._clips, clip][-MAX_PENDING:]

    def feed(self, frame: NDArray[np.int16]) -> None:
        """Add a microphone frame to each clip still short of its second after the wake."""
        with self._lock:
            for clip in self._clips:
                if clip.room:
                    clip.frames.append(frame)
                    clip.room -= 1

    def cut(self) -> None:
        """Add nothing more to the clips held: the frames that come next do not follow on."""
        with self._lock:
            for clip in self._clips:
                clip.room = 0

    def drop(self, matches: Callable[[float], bool]) -> None:
        """Forget, unwritten, each wake held whose time `matches`."""
        with self._lock:
            self._clips = [clip for clip in self._clips if not matches(clip.wake_at)]

    def end(self, outcome: WakeEnd, wake_at: float | None = None) -> None:
        """Note how the wake at `wake_at` ended (None: every wake not ended yet) and write it."""
        due = time.monotonic() + self._settle_s
        with self._lock:
            if self._closing.is_set():
                return
            for clip in self._clips:
                if clip.outcome is None and wake_at in {None, clip.wake_at}:
                    clip.outcome = outcome
                    self._writer.submit(self._write, clip, due)

    def close(self) -> None:
        """Take no more wakes; write those settled, and drop the rest unwritten.

        A wake not yet `settle_s` past its end may still be one PC audio is about to report.
        """
        with self._lock:
            self._closing.set()
        self._writer.shutdown(wait=True)

    def _write(self, clip: _Clip, due: float) -> None:
        left = due - time.monotonic()
        if left > 0 and self._wait(self._closing, left):
            return  # closed before it settled: never written
        with self._lock:
            if clip not in self._clips:
                return  # dropped meanwhile
            self._clips.remove(clip)
        try:
            _save(self._folder, clip)
            _prune(self._folder)
        except Exception:
            log.exception("could not keep a wake clip")


def _private(folder: Path) -> None:
    """Make `folder` a 0700 folder of the owner's own.

    Raises:
        PermissionError: it is a link, someone else's, or stays open to others.
    """
    if folder.is_symlink():  # never narrow or fill what a link points at
        msg = f"{folder} must be a folder, not a link"
        raise PermissionError(msg)
    private_folder(folder)
    status = folder.stat()
    if status.st_uid != os.geteuid() or status.st_mode & 0o077:
        msg = f"{folder} must be owned by you and accessible only to you"
        raise PermissionError(msg)


def _save(folder: Path, clip: _Clip) -> None:
    """Write the clip's WAV file and JSON file, then those of its near misses."""
    _private(folder)
    _write_pair(
        folder / f"wake-{clip.ns}.wav",
        np.concatenate(clip.frames),
        {
            "wake_word": clip.detection.model,
            "score": clip.detection.score,
            "threshold": clip.detection.threshold,
            "time": _iso(clip.ns),
            "outcome": clip.outcome,
        },
    )
    for near in clip.detection.near_misses:
        ns = clip.ns - round(near.seconds_before * 1e9)
        _write_pair(
            folder / f"near-{ns}.wav",
            np.concatenate(near.frames),
            {
                "kind": "near_miss",
                "wake_word": near.model,
                "score": near.score,
                "threshold": near.threshold,
                "seconds_before": near.seconds_before,
                "time": _iso(ns),
                "wake_outcome": clip.outcome,
            },
        )


def _iso(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1e9, UTC).isoformat(timespec="milliseconds")


def _write_pair(wav: Path, samples: NDArray[np.int16], about: dict[str, object]) -> None:
    """Write `samples` as `wav` and `about` as the JSON file beside it, both 0600, or neither.

    Raises:
        OSError: one of them could not be written.
    """
    audio = io.BytesIO()
    write_wav(audio, samples)
    write_atomic_bytes(wav, audio.getvalue(), 0o600)
    try:
        write_private(wav.with_suffix(".json"), json.dumps(about))
    except OSError:
        wav.unlink(missing_ok=True)
        raise


def _prune(folder: Path) -> None:
    """Delete all but the newest `KEPT` wake and `NEAR_KEPT` near-miss clips, with their JSON."""
    # The names sort by time: `time_ns` has the same number of digits until the year 2262.
    for prefix, kept in (("wake", KEPT), ("near", NEAR_KEPT)):
        names = sorted(
            {p.stem for p in folder.glob(f"{prefix}-*") if p.suffix in {".wav", ".json"}}
        )
        for name in names[:-kept]:
            for suffix in (".wav", ".json"):
                (folder / f"{name}{suffix}").unlink(missing_ok=True)
