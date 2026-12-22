"""Quiet web chat sessions, compressed: their transcript and recordings, restored when needed.

A session no file of which changed for `COLD_AFTER_S` is frozen: its transcript becomes
`<session>.jsonl.zst` (`transcript.freeze_transcript`, Zstandard) and each recording in its
speech folder `<name>.<rate>.opus` (Opus at 32 kbit/s, by FFmpeg, about a twelfth of the WAV).
Nothing is lost that the page or Jarvis needs: the transcript is read compressed and restored
when the chat is opened or written to, and a recording is restored to WAV when it is played
(`restore_recording`). Without FFmpeg the recordings stay as they are.

A reply's speech goes to a page that plays Opus in the same format (`opus_from_wav`), so it keeps
up on a slow link: WAV is many times the size, and the reply's text waits behind it there.
"""

import contextlib
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import wave
from typing import TYPE_CHECKING

from jarvis.transcript import SESSION_ID, SUFFIX, freeze_transcript, session_of

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

log = logging.getLogger(__name__)

COLD_AFTER_S = 7 * 86_400
SWEEP_EVERY_S = 6 * 3600
FIRST_SWEEP_S = 300  # after the service starts, so starting stays quick
OPUS_BITRATE = "32k"  # mono speech: near the original to the ear, about 1/12 of 24 kHz WAV
FFMPEG_TIMEOUT_S = 120
_ENCODING = threading.BoundedSemaphore(2)  # a page's speech encoded at once, beside games
_OPUS = re.compile(r"(?P<stem>[\w.-]+)\.(?P<rate>[1-9]\d{3,5})\.opus")
_BASE = ("-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1")
_TO_OPUS = (
    "-map_metadata", "-1", "-ac", "1", "-c:a", "libopus", "-b:a", OPUS_BITRATE,
    "-application", "voip", "-f", "ogg",
)  # fmt: skip


def _newest(paths: list[Path]) -> float:
    newest = 0.0
    for path in paths:
        with contextlib.suppress(OSError):
            newest = max(newest, path.lstat().st_mtime)
    return newest


def _recordings(folder: Path) -> list[Path]:
    if not folder.is_dir() or folder.is_symlink():
        return []
    return [p for p in folder.iterdir() if p.is_file() and not p.is_symlink()]


def freeze_quiet_sessions(profiles: Path, now: float | None = None) -> int:
    """Freeze every web profile's sessions quiet for `COLD_AFTER_S`; return how many were."""
    cutoff = (time.time() if now is None else now) - COLD_AFTER_S
    ffmpeg = shutil.which("ffmpeg")
    frozen = 0
    for state in sorted(profiles.glob("*/state/jarvis")):
        transcripts, speech = state / "transcripts", state / "speech"
        if not transcripts.is_dir() or transcripts.is_symlink():
            continue
        for path in sorted(transcripts.glob(f"*{SUFFIX}")):
            session = session_of(path)
            if not session or path.is_symlink():
                continue
            clips = _recordings(speech / session)
            if _newest([path, *clips]) > cutoff:
                continue
            if freeze_transcript(path):
                frozen += 1
            if ffmpeg:
                for clip in clips:
                    if clip.suffix == ".wav":
                        _freeze_recording(ffmpeg, clip)
    return frozen


def _ffmpeg(ffmpeg: str, *args: str) -> bool:
    try:
        done = subprocess.run(
            [ffmpeg, *_BASE, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=FFMPEG_TIMEOUT_S,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return done.returncode == 0


def _freeze_recording(ffmpeg: str, clip: Path) -> bool:
    """Encode one WAV recording to Opus beside it, keeping its sample rate in the name."""
    try:
        with wave.open(str(clip), "rb") as wav:
            rate = wav.getframerate()
    except OSError, EOFError, wave.Error:
        return False
    opus = clip.with_name(f"{clip.stem}.{rate}.opus")
    temporary = clip.with_name(f".{clip.stem}.{os.getpid()}.opus.tmp")
    encoded = _ffmpeg(ffmpeg, "-i", str(clip), *_TO_OPUS, str(temporary))
    try:
        if not encoded or temporary.stat().st_size == 0:
            return False
        temporary.chmod(0o600)
        temporary.replace(opus)
        clip.unlink()
    except OSError as exc:
        log.warning("a quiet recording could not be compressed: %s", exc)
        return False
    finally:
        temporary.unlink(missing_ok=True)
    return True


def opus_from_wav(wav: bytes) -> bytes | None:
    """Return WAV audio as Ogg Opus, as a quiet recording is kept; None if FFmpeg cannot."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or not wav:
        return None
    try:
        with _ENCODING:
            done = subprocess.run(
                [ffmpeg, *_BASE, "-f", "wav", "-i", "pipe:0", *_TO_OPUS, "pipe:1"],
                input=wav,
                capture_output=True,
                timeout=FFMPEG_TIMEOUT_S,
                check=False,
            )
    except OSError, subprocess.TimeoutExpired:
        return None
    return done.stdout if done.returncode == 0 and done.stdout else None


def restore_recording(clip: Path) -> bool:
    """Restore a frozen recording to the WAV `clip` names; True when it was."""
    if clip.exists() or clip.suffix != ".wav" or not SESSION_ID.fullmatch(clip.parent.name):
        return False
    found = [
        (p, int(m["rate"]))
        for p in clip.parent.glob(f"{clip.stem}.*.opus")
        if (m := _OPUS.fullmatch(p.name)) and m["stem"] == clip.stem and not p.is_symlink()
    ]
    ffmpeg = shutil.which("ffmpeg")
    if not found or ffmpeg is None:
        return False
    opus, rate = found[0]
    temporary = clip.with_name(f".{clip.stem}.{os.getpid()}.wav.tmp")
    decoded = _ffmpeg(
        ffmpeg, "-i", str(opus), "-map_metadata", "-1", "-fflags", "+bitexact", "-ac", "1",
        "-ar", str(rate), "-c:a", "pcm_s16le", "-f", "wav", str(temporary),
    )  # fmt: skip
    try:
        if not decoded or temporary.stat().st_size == 0:
            return False
        temporary.chmod(0o600)
        temporary.replace(clip)
        opus.unlink()
    except OSError as exc:
        log.warning("a compressed recording could not be restored: %s", exc)
        return False
    finally:
        temporary.unlink(missing_ok=True)
    return True


def start_sweeper(
    profiles: Path, stop: threading.Event, forget_unsent: Callable[[Path], None]
) -> threading.Thread:
    """Freeze quiet sessions soon after the service starts, then every `SWEEP_EVERY_S`.

    `forget_unsent` deletes the recordings below `profiles` that waited too long to be sent.
    """

    def sweep() -> None:
        wait = FIRST_SWEEP_S
        while not stop.wait(wait):
            forget_unsent(profiles)
            try:
                if frozen := freeze_quiet_sessions(profiles):
                    log.info("compressed %d quiet web chat sessions", frozen)
            except OSError as exc:
                log.warning("quiet web chat sessions could not be compressed: %s", exc)
            wait = SWEEP_EVERY_S

    thread = threading.Thread(target=sweep, name="jarvis-webchat-cold", daemon=True)
    thread.start()
    return thread
