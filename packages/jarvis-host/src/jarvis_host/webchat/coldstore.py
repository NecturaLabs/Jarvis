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
import stat
import subprocess
import threading
import time
import wave
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from jarvis.transcript import SUFFIX, freeze_transcript, session_of
from jarvis_host.webchat.profilefiles import held

if TYPE_CHECKING:
    from collections.abc import Callable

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
    return [p for p in folder.iterdir() if p.is_file(follow_symlinks=False)]


def freeze_quiet_sessions(profiles: Path, now: float | None = None) -> int:
    """Freeze every web profile's sessions quiet for `COLD_AFTER_S`; return how many were."""
    cutoff = (time.time() if now is None else now) - COLD_AFTER_S
    ffmpeg = shutil.which("ffmpeg")
    frozen = 0
    for profile in sorted(profiles.glob("*/")):
        with (
            contextlib.suppress(OSError),  # nothing was said there yet, or a link is in the way
            held(profile, profile / "state/jarvis/transcripts", make=False) as transcripts,
        ):
            for path in sorted(transcripts.glob(f"*{SUFFIX}")):
                session = session_of(path)
                if session and not path.is_symlink():
                    try:
                        frozen += _freeze_session(profile, path, cutoff, ffmpeg)
                    except OSError:
                        log.warning("a quiet session's recordings could not be reached")
    return frozen


def _freeze_session(profile: Path, path: Path, cutoff: float, ffmpeg: str | None) -> bool:
    """Compress a session's transcript and recordings if none changed since `cutoff`."""
    speech = profile / "state/jarvis/speech" / session_of(path)
    with contextlib.ExitStack() as opened:
        try:
            clips = _recordings(opened.enter_context(held(profile, speech, make=False)))
        except FileNotFoundError:
            clips = []  # nothing was spoken in it
        if _newest([path, *clips]) > cutoff:
            return False
        frozen = freeze_transcript(path)
        for clip in clips:
            if ffmpeg and clip.suffix == ".wav":
                _freeze_recording(ffmpeg, clip)
        return frozen


def _convert(source: Path, into: Path, before: tuple[str, ...], after: tuple[str, ...]) -> bool:
    """Have FFmpeg make `into` from `source`, then delete `source`; both are in an open folder.

    FFmpeg is given the two files already open and no name a sandbox could have taken: `source` a
    regular file, not a link, and the new one of a fresh name, the owner's only. An `OSError`
    means that a file cannot be opened, made or renamed.
    """
    ffmpeg, *read = before
    temporary = into.with_name(f".{into.name}.{uuid4().hex}")
    flags = os.O_CLOEXEC | os.O_NOFOLLOW
    old = os.open(source, os.O_RDONLY | os.O_NONBLOCK | flags)
    try:
        if not stat.S_ISREG(os.fstat(old).st_mode):
            return False
        new = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | flags, 0o600)
        try:
            done = subprocess.run(
                [ffmpeg, *_BASE, "-y", *read, "-i", f"/proc/self/fd/{old}", *after,
                 f"/proc/self/fd/{new}"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=FFMPEG_TIMEOUT_S,
                check=False,
                pass_fds=(old, new),
            )  # fmt: skip
            made = done.returncode == 0 and os.fstat(new).st_size > 0
            if made:
                temporary.replace(into)
                source.unlink()
        except subprocess.TimeoutExpired:
            return False
        else:
            return made
        finally:
            os.close(new)
            temporary.unlink(missing_ok=True)
    finally:
        os.close(old)


def _freeze_recording(ffmpeg: str, clip: Path) -> bool:
    """Encode one WAV recording to Opus beside it, keeping its sample rate in the name."""
    try:
        fd = os.open(clip, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as file, wave.open(file, "rb") as wav:
            rate = wav.getframerate()
        opus = clip.with_name(f"{clip.stem}.{rate}.opus")
        return _convert(clip, opus, (ffmpeg, "-f", "wav"), _TO_OPUS)
    except EOFError, wave.Error:
        return False
    except OSError as exc:
        log.warning("a quiet recording could not be compressed: %s", exc)
        return False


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


def restore_recording(folder: int, name: str) -> bool:
    """Restore a frozen recording to the WAV `name` in the open `folder`; True when it was."""
    clip = Path(f"/proc/self/fd/{folder}") / name
    if os.path.lexists(clip) or clip.suffix != ".wav":
        return False
    found = [
        (p, m["rate"])
        for p in clip.parent.glob(f"{clip.stem}.*.opus")
        if (m := _OPUS.fullmatch(p.name)) and m["stem"] == clip.stem and not p.is_symlink()
    ]
    ffmpeg = shutil.which("ffmpeg")
    if not found or ffmpeg is None:
        return False
    opus, rate = found[0]
    to_wav = (
        "-map_metadata", "-1", "-fflags", "+bitexact", "-ac", "1", "-ar", rate,
        "-c:a", "pcm_s16le", "-f", "wav",
    )  # fmt: skip
    try:
        return _convert(opus, clip, (ffmpeg, "-f", "ogg"), to_wav)
    except OSError as exc:
        log.warning("a compressed recording could not be restored: %s", exc)
        return False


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
