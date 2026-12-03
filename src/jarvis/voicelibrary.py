"""Every request said to Jarvis, kept for training (`audio.keep_request_audio`, ADR 0044).

Off by default, since it records the microphone and PC audio. A recording is the audio from the
start of the wake (what the detector scored before it, `audio.Detection`) through the end of the
request capture that was transcribed, as one 16 kHz mono WAV file, with a JSON sidecar beside it:
where it was heard, the wake word and its scores, the sample where the wake ended and the request
began, the time, the session, how the request ended and its transcript, the label. A follow-up
request heard without a wake word is kept too, marked. Each day's recordings sit in their own
folder (`YYYY-MM-DD`, UTC) with an `index.jsonl` that lists them.

Recordings are written on a thread of their own, `SETTLE_S` after the request ended, so a wake
PC audio reports late still marks it; a failure is logged and goes no further. Past the size cap
the oldest go first. `privacy.keep_days` does not expire the library; forgetting deletes it
(`privacy.forget_voice_library`).
"""

import io
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

import numpy as np

from jarvis.audio import RATE, write_wav
from jarvis.files import write_atomic_bytes
from jarvis.secretfile import private_folder, write_private

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis.audio import Detection

log = logging.getLogger(__name__)

# How a request ended: answered; cut off (interrupted, hushed, paused, failed, speech to text
# included); nothing said (no words, or a known say-nothing hallucination); or dropped as the
# microphone's copy of a request a PC-audio capture holds (#115).
type RequestEnd = Literal["answered", "cut_off", "no_request", "duplicate"]
type Source = Literal["mic", "pc"]

GIB = 1 << 30
# A recording is written this long after its request ended, so that PC audio reporting the same
# wake late (`voice.WAKE_DEDUPE_S`) can still mark it.
SETTLE_S = 2.0
MAX_PENDING = 8  # the most recordings waiting to be written; more are dropped, never waited for
INDEX = "index.jsonl"
PREFIX = "request-"


@dataclass(slots=True, eq=False)
class Recording:
    """One request as the library keeps it, filled in while the request runs."""

    source: Source
    request: NDArray[np.int16]  # the capture that was transcribed
    lead_in: Detection | None = None  # the wake it began with; None for a follow-up or Azure's
    wake_at: float | None = None  # the voice loop's name for the wake
    follow_up: bool = False
    app: str | None = None  # the app PC audio was heard from, when it is known
    origin: str = ""  # how Jarvis took it: "owner_speech" or "pc_audio"
    text: str = ""
    outcome: RequestEnd = "cut_off"  # until the request says otherwise
    session: str = ""  # the transcript session it was kept in ("" when none)
    heard_in_pc_audio: bool = False  # PC audio heard the same wake word (a microphone request)
    ns: int = field(default_factory=time.time_ns)  # when the capture ended, on the wall clock

    def kept_in(self, session: str) -> None:
        """Note the transcript session the request is kept in (`Hooks.session`)."""
        self.session = session


def _wait(event: threading.Event, seconds: float) -> bool:
    return event.wait(seconds)


class VoiceLibrary:
    """Holds each request until it has settled, then writes it to `folder` on its own thread."""

    def __init__(
        self,
        folder: Path,
        max_bytes: int,
        *,
        settle_s: float = SETTLE_S,
        wait: Callable[[threading.Event, float], bool] = _wait,
    ) -> None:
        """Keep recordings in `folder`, at most `max_bytes` of them, each `settle_s` after it ended.

        No thread runs until the first recording is kept.
        """
        super().__init__()
        self._folder = folder
        self._max_bytes = max_bytes
        self._settle_s = settle_s
        self._wait = wait
        self._lock = threading.Lock()
        self._held: list[Recording] = []  # not yet written, oldest first
        self._closing = threading.Event()
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-voice-library")

    def keep(self, recording: Recording) -> None:
        """Write `recording` once it settles; never waits, and drops it when too many wait."""
        due = time.monotonic() + self._settle_s
        with self._lock:
            if self._closing.is_set():
                return
            if len(self._held) >= MAX_PENDING:
                log.warning("dropped a request from the voice library: too many wait to be written")
                return
            self._held.append(recording)
            self._writer.submit(self._write, recording, due)

    def heard_in_pc(self, matches: Callable[[float], bool]) -> None:
        """Mark each microphone recording not yet written whose wake time `matches`."""
        with self._lock:
            for recording in self._held:
                if recording.source == "mic" and recording.wake_at is not None:
                    recording.heard_in_pc_audio |= matches(recording.wake_at)

    def close(self) -> None:
        """Take no more recordings, and write those held now, settled or not."""
        with self._lock:
            self._closing.set()
        self._writer.shutdown(wait=True)

    def _write(self, recording: Recording, due: float) -> None:
        left = due - time.monotonic()
        if left > 0:
            self._wait(self._closing, left)  # closing: written at once, as far as it is known
        try:
            save(self._folder, recording)
            prune(self._folder, self._max_bytes)
        except Exception:
            log.exception("could not keep a request in the voice library")
        finally:
            with self._lock:  # held until written, so a stuck writer holds `MAX_PENDING` at most
                self._held.remove(recording)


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


def _iso(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1e9, UTC).isoformat(timespec="milliseconds")


def sidecar(recording: Recording, name: str) -> dict[str, object]:
    """Return what the JSON file beside the recording `name` says of it."""
    wake = recording.lead_in
    lead = 0 if wake is None else sum(frame.size for frame in wake.frames)
    return {
        "file": name,
        "source": recording.source,
        "app": recording.app,
        "origin": recording.origin,
        "follow_up": recording.follow_up,
        "wake_word": None if wake is None else wake.model,
        "score": None if wake is None else wake.score,
        "threshold": None if wake is None else wake.threshold,
        "wake_end_sample": lead,
        "duration_s": round((lead + recording.request.size) / RATE, 3),
        "time": _iso(recording.ns),
        "session": recording.session,
        "outcome": recording.outcome,
        "text": recording.text,
        "heard_in_pc_audio": recording.heard_in_pc_audio,
    }


def save(root: Path, recording: Recording) -> Path:
    """Write the recording's WAV file and sidecar in its day's folder, and list it in the index.

    Return the WAV file.

    Raises:
        OSError: a folder is not private, or a file could not be written (a WAV file whose
            sidecar failed is deleted again).
    """
    _private(root)
    day = root / datetime.fromtimestamp(recording.ns / 1e9, UTC).date().isoformat()
    _private(day)
    wav = day / f"{PREFIX}{recording.ns}.wav"
    lead = [] if recording.lead_in is None else list(recording.lead_in.frames)
    audio = io.BytesIO()
    write_wav(audio, np.concatenate([*lead, recording.request]))
    write_atomic_bytes(wav, audio.getvalue(), 0o600)
    about = sidecar(recording, wav.name)
    line = json.dumps(about)
    try:
        write_private(wav.with_suffix(".json"), line)
    except OSError:
        wav.unlink(missing_ok=True)
        raise
    _append(day / INDEX, line + "\n")
    return wav


def _append(path: Path, text: str) -> None:
    """Add `text` to the end of the file at `path`, made 0600 if new; a link is never followed."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if os.fstat(fd).st_mode & 0o077:
            os.fchmod(fd, 0o600)
        os.write(fd, text.encode())
    finally:
        os.close(fd)


def _days(root: Path) -> list[Path]:
    """Return the library's day folders, oldest first; no link among them."""
    return sorted(path for path in root.iterdir() if path.is_dir() and not path.is_symlink())


def _size(path: Path) -> int:
    try:
        return path.lstat().st_size
    except FileNotFoundError:
        return 0


def prune(root: Path, max_bytes: int) -> int:
    """Delete the oldest recordings until the library holds at most `max_bytes`; return how many.

    A day left with none goes whole; a day that lost some has them taken out of its index.
    """
    days = _days(root)
    total = sum(_size(path) for day in days for path in day.iterdir())
    if total <= max_bytes:
        return 0
    lines = {day: _index_sizes(day) for day in days}
    gone = 0
    touched: list[Path] = []
    for day in days:
        for wav in sorted(day.glob(f"{PREFIX}*.wav")):
            if total <= max_bytes:
                break
            for path in (wav, wav.with_suffix(".json")):
                total -= _size(path)
                path.unlink(missing_ok=True)
            total -= lines[day].get(wav.name, 0)
            gone += 1
            if day not in touched:
                touched.append(day)
    for day in touched:
        _tidy(day)
    return gone


def _index_sizes(day: Path) -> dict[str, int]:
    """Return, by file name, how many bytes each recording's line in the day's index takes."""
    sizes: dict[str, int] = {}
    try:
        lines = (day / INDEX).read_bytes().splitlines(keepends=True)
    except OSError:
        return sizes
    for line in lines:
        try:
            sizes[str(json.loads(line)["file"])] = len(line)
        except ValueError, KeyError, TypeError:
            continue
    return sizes


def _tidy(day: Path) -> None:
    """Take the recordings that are gone out of the day's index; delete a day left with none."""
    left = {wav.name for wav in day.glob(f"{PREFIX}*.wav")}
    index = day / INDEX
    if not left:
        index.unlink(missing_ok=True)
        try:
            day.rmdir()
        except OSError:
            log.warning("a day of the voice library could not be removed: %s", day.name)
        return
    try:
        lines = index.read_text(encoding="utf-8").splitlines(keepends=True)
    except OSError:
        return
    kept: list[str] = []
    for line in lines:
        try:
            if str(json.loads(line)["file"]) in left:
                kept.append(line)
        except ValueError, KeyError, TypeError:
            continue
    write_private(index, "".join(kept))
