"""Every activation said to Jarvis, kept for training (`audio.keep_request_audio`, ADR 0044).

Off by default, since it records the microphone and PC audio. Only an activation keyword starts
a recording, at the microphone and in PC audio alike; a follow-up without one is not recorded.
Each activation makes two WAV files (16 kHz mono) that share one id, with a JSON sidecar and a
line in its day's `index.jsonl` (`YYYY-MM-DD`, UTC):

- `<id>.wake.wav`: the frames read before the detection, a continuous `LEAD_FRAMES` (about 5 s
  before the keyword, then the keyword, which ends as it is detected), then about a second after.
- `<id>.request.wav`: every frame the request's capture read after the keyword, to the end of
  what was said.

The sidecar says where it was heard, the wake word and its scores, the time, the session, how
the request ended and its transcript, the label. Recordings are written on a thread of their own,
`SETTLE_S` after the activation ended, so a wake PC audio reports late still marks it; a failure is
logged and goes no further. Past the size cap the oldest go first. `privacy.keep_days` does not
expire the library; forgetting deletes it (`privacy.forget_voice_library`).
"""

import io
import json
import logging
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

import numpy as np

from jarvis.files import write_atomic_bytes
from jarvis.secretfile import private_folder, write_private
from jarvis_host.audio import FRAME, RATE, write_wav

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis_host.audio import Detection

log = logging.getLogger(__name__)

# How a request ended: answered; cut off (interrupted, hushed, paused, failed, speech to text
# included, or not admitted); nothing said (no speech, no words, or a known say-nothing
# hallucination); or dropped as the microphone's copy of a request a PC-audio capture holds (#115).
type RequestEnd = Literal["answered", "cut_off", "no_request", "duplicate"]
type Source = Literal["mic", "pc"]

GIB = 1 << 30
LEAD_S = 5.0  # of the wake recording, before the keyword
KEYWORD_S = 1.0  # the longest a keyword takes: it ends as it is detected
# The frames read up to a detection that a wake recording starts with: a ring of references to
# frames already read, so it costs one append a frame and no copy.
LEAD_FRAMES = math.ceil((LEAD_S + KEYWORD_S) * RATE / FRAME)
AFTER_FRAMES = math.ceil(RATE / FRAME)  # of the wake recording, after the keyword: about 1 s
# A recording is written this long after its activation ended, so that PC audio reporting the same
# wake late (`voice.WAKE_DEDUPE_S`) can still mark it.
SETTLE_S = 2.0
MAX_PENDING = 8  # the most recordings waiting to be written; more are dropped, never waited for
INDEX = "index.jsonl"
VERSION = 2  # of the sidecar; version 1 (#125's first form) was one file, `request-<ns>.wav`
_ID = re.compile(r"(\d+)")


@dataclass(slots=True, eq=False)
class Recording:
    """One activation as the library keeps it, filled in while its request runs."""

    source: Source
    lead: list[NDArray[np.int16]]  # the frames read up to the detection, `LEAD_FRAMES` at most
    request: list[NDArray[np.int16]] = field(default_factory=list[np.ndarray])
    detection: Detection | None = None  # its scores; None for Azure's, which reports none
    wake_at: float | None = None  # the voice loop's name for the wake
    app: str | None = None  # the app PC audio was heard from, when it is known
    origin: str = ""  # how Jarvis took it: "owner_speech" or "pc_audio"
    text: str = ""
    outcome: RequestEnd = "cut_off"  # until the request says otherwise
    session: str = ""  # the transcript session it was kept in ("" when none)
    heard_in_pc_audio: bool = False  # PC audio heard the same wake word (a microphone wake)
    ns: int = field(default_factory=time.time_ns)  # when the keyword was heard, on the wall clock

    def kept_in(self, session: str) -> None:
        """Note the transcript session the request is kept in (`Hooks.session`)."""
        self.session = session

    def wake_audio(self) -> list[NDArray[np.int16]]:
        """Return the wake recording's frames: the lead-in, then about a second after it."""
        return [*self.lead, *self.request[:AFTER_FRAMES]]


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


def _seconds(frames: list[NDArray[np.int16]]) -> float:
    return round(sum(frame.size for frame in frames) / RATE, 3)


def sidecar(recording: Recording, ident: str) -> dict[str, object]:
    """Return what the JSON file of the activation `ident` says of it (`VERSION` 2)."""
    wake = recording.detection
    return {
        "version": VERSION,
        "id": ident,
        "wake_file": f"{ident}.wake.wav",
        "request_file": f"{ident}.request.wav" if recording.request else None,
        "source": recording.source,
        "app": recording.app,
        "origin": recording.origin,
        "wake_word": None if wake is None else wake.model,
        "score": None if wake is None else wake.score,
        "threshold": None if wake is None else wake.threshold,
        "lead_s": _seconds(recording.lead),
        "wake_s": _seconds(recording.wake_audio()),
        "request_s": _seconds(recording.request),
        "time": _iso(recording.ns),
        "session": recording.session,
        "outcome": recording.outcome,
        "text": recording.text,
        "heard_in_pc_audio": recording.heard_in_pc_audio,
    }


def _wav(path: Path, frames: list[NDArray[np.int16]]) -> None:
    audio = io.BytesIO()
    write_wav(audio, np.concatenate(frames) if frames else np.zeros(0, dtype=np.int16))
    write_atomic_bytes(path, audio.getvalue(), 0o600)


def save(root: Path, recording: Recording) -> Path:
    """Write the activation's wake and request files and its sidecar, and list it in the index.

    Return the sidecar. The request file is left out when nothing was read after the keyword (a
    request never admitted).

    Raises:
        OSError: a folder is not private, or a file could not be written (what was written of
            the activation is deleted again).
    """
    _private(root)
    day = root / datetime.fromtimestamp(recording.ns / 1e9, UTC).date().isoformat()
    _private(day)
    ident = str(recording.ns)
    about = sidecar(recording, ident)
    audio = [(day / f"{ident}.wake.wav", recording.wake_audio())]
    if recording.request:
        audio.append((day / f"{ident}.request.wav", recording.request))
    kept = day / f"{ident}.json"
    try:
        for path, frames in audio:
            _wav(path, frames)
        write_private(kept, json.dumps(about))
    except OSError:
        for path in (*(path for path, _ in audio), kept):
            path.unlink(missing_ok=True)
        raise
    _append(day / INDEX, json.dumps(about) + "\n")
    return kept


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


def activation(name: str) -> str:
    """Return the id a library file belongs to: `<ns>` now, `request-<ns>` for version 1."""
    return name.split(".", 1)[0]


def _order(ident: str) -> int:
    found = _ID.search(ident)
    return int(found.group(1)) if found else 0


def prune(root: Path, max_bytes: int) -> int:
    """Delete the oldest activations until the library holds at most `max_bytes`; return how many.

    An activation's files go together. A day left with none goes whole; a day that lost some has
    them taken out of its index.
    """
    days = _days(root)
    total = sum(_size(path) for day in days for path in day.iterdir())
    if total <= max_bytes:
        return 0
    gone = 0
    touched: list[Path] = []
    for day in days:
        lines = _index_sizes(day)
        groups: dict[str, list[Path]] = {}
        for path in day.iterdir():
            if path.name != INDEX:
                groups.setdefault(activation(path.name), []).append(path)
        for ident in sorted(groups, key=_order):
            if total <= max_bytes:
                break
            for path in groups[ident]:
                total -= _size(path)
                path.unlink(missing_ok=True)
            total -= lines.get(ident, 0)
            gone += 1
            if day not in touched:
                touched.append(day)
    for day in touched:
        _tidy(day)
    return gone


def _line_id(line: bytes | str) -> str:
    """Return the activation an index line is of: its `id`, or a version 1 line's file."""
    about = json.loads(line)
    return str(about["id"]) if "id" in about else activation(str(about["file"]))


def _index_sizes(day: Path) -> dict[str, int]:
    """Return, by activation, how many bytes its line in the day's index takes."""
    sizes: dict[str, int] = {}
    try:
        lines = (day / INDEX).read_bytes().splitlines(keepends=True)
    except OSError:
        return sizes
    for line in lines:
        try:
            sizes[_line_id(line)] = len(line)
        except ValueError, KeyError, TypeError:
            continue
    return sizes


def _tidy(day: Path) -> None:
    """Take the activations that are gone out of the day's index; delete a day left with none."""
    left = {activation(path.name) for path in day.iterdir() if path.name != INDEX}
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
            if _line_id(line) in left:
                kept.append(line)
        except ValueError, KeyError, TypeError:
            continue
    write_private(index, "".join(kept))
