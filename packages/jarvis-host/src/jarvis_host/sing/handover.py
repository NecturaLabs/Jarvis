"""Handing a song from the chat window to the voice service (ADR 0018, amended 2026-12-03).

The chat renders the song and writes it as a WAV into `songs/` in Jarvis's state folder (the folder
0700, the file 0600 and the owner's); the voice service reads it, plays it through the voice loop
and removes it. One process plays audio, so the wake word, `jarvisctl hush` and a pause stop a
chat's song as they stop a spoken one. The control socket's `play_song` command
(`jarvis_host.control`)
names the file; this module is the file's format, its folder, and the service's waiting songs.

The WAV is 16-bit mono PCM. After its data it carries one more chunk, `jlyr`: the words with
the seconds each is sung in, and how many times the song plays, which the speaker's check for its
own wake word reads (`Sound.lyrics`, `Sound.times`). A reader that does not know the chunk skips it.

`take` is the service's side and trusts nothing: the path must be a file of the exact form
`songs/song-<16 hex digits>.wav` in the folder (no `..`, no link, not a file with a second link),
opened without following links, a regular file of this user with mode 0600 and a bounded size,
and a WAV it can read within the song limits. The file is removed as soon as it was read, played
or not, so nothing is left to remove once the song has played.
"""

import contextlib
import io
import json
import logging
import math
import os
import re
import secrets
import stat
import struct
import threading
import time
import wave
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

from jarvis import paths
from jarvis.jsonutil import obj
from jarvis.operations import Lyric, Sound
from jarvis_host.sing.ops import MAX_LOOP_SECONDS, MAX_TIMES
from jarvis_host.sing.score import MAX_SECONDS, MAX_WORD_CHARS

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

FOLDER = "songs"
NAME = re.compile(r"song-[0-9a-f]{16}\.wav")
LYRICS_CHUNK = b"jlyr"
MAX_BYTES = 8 * 1024 * 1024  # a 35 s song at 48 kHz is 3.4 MB
MIN_RATE, MAX_RATE = 8000, 48000
MAX_SONG_SECONDS = MAX_SECONDS + 5.0  # one pass: what a singer may overshoot is a fraction
MAX_META_BYTES = 32 * 1024
MAX_WORDS = 256
LYRIC_SLACK_S = 0.25  # how far a word may end past the song's length: a singer's rounding
MAX_CHUNKS = 64
LYRIC_FIELDS = 3  # a word: start, end, text
CACHE_S = 3.0  # how long "does the voice service run?" is remembered
MAX_WAITING = 4  # songs waiting to be played
WAIT_S = 60.0  # how long a song waits (while the owner dictates, say) before it is dropped
SWEEP_AGE_S = 120.0  # a song file older than this at the service's start was left behind
STOPPED = (
    "the owner stopped the song (hushed it, spoke over it or paused Jarvis): sing no more of "
    "it unless asked again"
)
DROPPED = (
    "the song waited too long to be played and was dropped (the voice was busy): sing no more "
    "of it unless asked again"
)


class _Audit(Protocol):
    def record(self, event: str, **fields: object) -> None: ...


class SongRefusedError(Exception):
    """The voice service would not take a song; the message says why.

    `stopped` is set when the owner ended the singing (hush, speech over it, a pause), so the
    request that is singing it knows to stop.
    """

    wordless = True

    def __init__(self, message: str, *, stopped: bool = False) -> None:
        """Keep the reason and whether the owner stopped the song."""
        super().__init__(message)
        self.stopped = stopped


def songs_dir() -> Path:
    """Return the folder songs are handed over in, inside Jarvis's state folder."""
    return paths.state_dir() / FOLDER


def _chunk(ident: bytes, body: bytes) -> bytes:
    return ident + struct.pack("<I", len(body)) + body + (b"\0" if len(body) % 2 else b"")


def encode(sound: Sound) -> bytes:
    """Return `sound` as a WAV: 16-bit mono PCM, then the words and repeat count in a `jlyr` chunk.

    It is checked with `decode` before it is returned, so a sound the service would refuse is
    refused here (`SongRefusedError`).
    """
    meta = json.dumps(
        {"times": sound.times, "lyrics": [[a, b, text] for a, b, text in sound.lyrics]}
    ).encode()
    pcm = sound.pcm[: len(sound.pcm) - len(sound.pcm) % 2]
    fmt = struct.pack("<HHIIHH", 1, 1, sound.rate, sound.rate * 2, 2, 16)
    body = b"WAVE" + _chunk(b"fmt ", fmt) + _chunk(b"data", pcm) + _chunk(LYRICS_CHUNK, meta)
    data = b"RIFF" + struct.pack("<I", len(body)) + body
    decode(data)  # what is written is what the service accepts, or nothing is written
    return data


def _check_folder(fd: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        msg = "the songs folder is not a private folder of this user"
        raise SongRefusedError(msg)


def _open_folder(folder: Path) -> int:
    """Open `folder` without following a link at its end; it must be this user's and private.

    Raises:
        SongRefusedError: it cannot be opened or is not this user's private folder.
    """
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        msg = f"the songs folder cannot be opened: {exc.strerror}"
        raise SongRefusedError(msg) from exc
    try:
        _check_folder(fd)
    except Exception:
        os.close(fd)
        raise
    return fd


def write(sound: Sound, folder: Path | None = None) -> Path:
    """Write `sound` as a new private file in the songs folder (made 0700 if missing); return it.

    A sound the service would refuse is refused here (`SongRefusedError`, from `encode`).

    Raises:
        OSError: the folder or file could not be made.
    """
    data = encode(sound)
    folder = folder or songs_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    dir_fd = os.open(folder, flags)
    try:
        if os.fstat(dir_fd).st_uid != os.getuid():
            msg = f"{folder} is not a folder of this user"
            raise OSError(msg)
        os.fchmod(dir_fd, 0o700)
        for _ in range(8):
            name = f"song-{secrets.token_hex(8)}.wav"
            try:
                fd = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=dir_fd,
                )
            except FileExistsError:
                continue
            break
        else:
            msg = "no free name for the song file"
            raise OSError(msg)
        try:
            with os.fdopen(fd, "wb") as out:  # owns `fd` from here: it is closed whatever happens
                os.fchmod(out.fileno(), 0o600)
                out.write(data)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=dir_fd)
            raise
        return folder / name
    finally:
        os.close(dir_fd)


def _checked(fd: int) -> None:
    """Check what `fd` is before anything is read from it.

    Raises:
        SongRefusedError: it is not a regular, private, single-link file of this user, or is big.
    """
    try:
        info = os.fstat(fd)
    except OSError as exc:
        msg = f"the song file cannot be checked: {exc.strerror}"
        raise SongRefusedError(msg) from exc
    if not stat.S_ISREG(info.st_mode):
        msg = "the song is not a regular file"
        raise SongRefusedError(msg)
    if info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        msg = "the song file is not a private file of this user"
        raise SongRefusedError(msg)
    if info.st_size > MAX_BYTES:
        msg = f"the song file is too big (at most {MAX_BYTES // 1024} KB)"
        raise SongRefusedError(msg)


def _read(dir_fd: int, name: str) -> bytes:
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd
        )
    except OSError as exc:
        msg = f"the song file cannot be opened: {exc.strerror}"
        raise SongRefusedError(msg) from exc
    try:
        _checked(fd)  # before a file object is made: what is not a file is closed here, unread
    except BaseException:
        os.close(fd)
        raise
    try:
        with os.fdopen(fd, "rb", buffering=0) as handle:  # closes `fd`, whatever happens
            data = handle.read(MAX_BYTES + 1) or b""
    except OSError as exc:
        msg = f"the song file cannot be read: {exc.strerror}"
        raise SongRefusedError(msg) from exc
    if len(data) > MAX_BYTES:
        msg = f"the song file is too big (at most {MAX_BYTES // 1024} KB)"
        raise SongRefusedError(msg)
    return data


def _remove(dir_fd: int, name: str) -> bool:
    """Remove `name` from the folder: a file, or an empty folder made to look like one.

    Returns whether it was removed.
    """
    try:
        os.unlink(name, dir_fd=dir_fd)
    except IsADirectoryError, PermissionError:
        try:
            os.rmdir(name, dir_fd=dir_fd)
        except OSError:
            return False
    except OSError:
        return False
    return True


def sweep(folder: Path | None = None, clock: Callable[[], float] = time.time) -> int:
    """Remove song files left in the folder (a chat that died mid-handover); return how many.

    Run when the voice service starts, so it never raises: a folder that cannot be opened or
    listed leaves what it holds. Only a name the chat writes, this user's own, and older than
    `SWEEP_AGE_S` goes, so a song being handed over right now is left alone. The count is of what
    was removed.
    """
    try:
        dir_fd = _open_folder(folder or songs_dir())
    except SongRefusedError:
        return 0
    except OSError as exc:
        log.warning("the songs folder cannot be checked to sweep it: %s", exc.strerror)
        return 0
    removed = 0
    try:
        try:
            names = os.listdir(dir_fd)  # ruff: ignore[os-listdir] - lists the folder by descriptor, never by a name an attacker could swap
        except OSError as exc:
            log.warning("the songs folder cannot be listed to sweep it: %s", exc.strerror)
            return 0
        for name in names:
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if not NAME.fullmatch(name) or info.st_uid != os.getuid():
                    continue
                if clock() - info.st_mtime < SWEEP_AGE_S:
                    continue
            except OSError:
                continue
            removed += _remove(dir_fd, name)
    finally:
        os.close(dir_fd)
    if removed:
        log.info("swept %d song file(s) left behind", removed)
    return removed


def take(path: str, folder: Path | None = None) -> Sound:
    """Read the song the file `path` holds and remove the file; the service's side.

    Only a file named `song-<16 hex digits>.wav` directly in the songs folder is read; for any
    other path nothing is touched. Once the name is accepted the file is removed whatever the
    outcome, so a refused song leaves nothing behind either.

    Raises:
        SongRefusedError: the path, the file or the WAV is not acceptable; the message says why.
    """
    folder = folder or songs_dir()
    target = Path(path)
    if "\0" in path or target.parent != folder or not NAME.fullmatch(target.name):
        msg = "that is not a song file Jarvis made"
        raise SongRefusedError(msg)
    dir_fd = _open_folder(folder)
    try:
        try:
            resolved = Path(os.path.realpath(target))
            if resolved != Path(os.path.realpath(folder)) / target.name:
                msg = "the song file is a link"
                raise SongRefusedError(msg)
            data = _read(dir_fd, target.name)
        finally:
            _remove(dir_fd, target.name)
    finally:
        os.close(dir_fd)
    return decode(data)


def _meta(data: bytes, seconds: float) -> tuple[tuple[Lyric, ...], int]:
    """Return the words and repeat count of the `jlyr` chunk of a WAV (none: no words, once).

    `seconds` is the song's length, one pass: a word is sung within it.

    Raises:
        SongRefusedError: the chunk is too long, cut short or not in the form `encode` writes.
    """
    at = 12
    for _ in range(MAX_CHUNKS):
        if at + 8 > len(data):
            break
        ident = data[at : at + 4]
        (size,) = struct.unpack_from("<I", data, at + 4)
        if ident == LYRICS_CHUNK:
            body = data[at + 8 : at + 8 + size]
            if size > MAX_META_BYTES or len(body) != size:
                msg = "the song's words are too long or cut short"
                raise SongRefusedError(msg)
            return _words(body, seconds)
        at += 8 + size + size % 2
    return (), 1


def _lyric(item: object, seconds: float) -> Lyric:
    """Return one word of the song's words: `[start, end, text]`, in bounds.

    It starts and ends within the song's `seconds` (give or take `LYRIC_SLACK_S`). The text holds
    only printable characters (no control, format, surrogate, unassigned, private-use or
    separator character; an ordinary space is allowed).

    Raises:
        ValueError: it is not.
    """
    if not isinstance(item, list) or len(cast("list[object]", item)) != LYRIC_FIELDS:
        raise ValueError
    start, end, text = cast("list[object]", item)
    if not (
        isinstance(start, int | float)
        and isinstance(end, int | float)
        and not isinstance(start, bool)
        and not isinstance(end, bool)
        and math.isfinite(start)
        and math.isfinite(end)
        and 0 <= start <= end <= seconds + LYRIC_SLACK_S
        and isinstance(text, str)
        and len(text) <= MAX_WORD_CHARS
        and text.isprintable()
    ):
        raise ValueError
    return Lyric(float(start), float(end), text)


def _lyrics(items: object, seconds: float) -> tuple[Lyric, ...]:
    if not isinstance(items, list) or len(cast("list[object]", items)) > MAX_WORDS:
        raise ValueError
    return tuple(_lyric(item, seconds) for item in cast("list[object]", items))


def _times(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TIMES:
        raise ValueError
    return value


def _words(body: bytes, seconds: float) -> tuple[tuple[Lyric, ...], int]:
    try:
        meta = obj(json.loads(body))
        return _lyrics(meta.get("lyrics"), seconds), _times(meta.get("times"))
    except (ValueError, RecursionError, OverflowError) as exc:
        msg = "the song's words are not in the form Jarvis writes"
        raise SongRefusedError(msg) from exc


def decode(data: bytes) -> Sound:
    """Return the song a WAV holds, checked against the limits of a song.

    Raises:
        SongRefusedError: it is not a 16-bit mono PCM WAV of 8 to 48 kHz, is empty, cut short,
            longer than a song may be, or its words are not in the form `encode` writes.
    """
    try:
        with wave.open(io.BytesIO(data), "rb") as reader:
            channels, width, rate = (
                reader.getnchannels(),
                reader.getsampwidth(),
                reader.getframerate(),
            )
            frames, kind = reader.getnframes(), reader.getcomptype()
            pcm = reader.readframes(frames) if frames <= MAX_BYTES else b""
    except (wave.Error, EOFError, struct.error, ValueError, RuntimeError) as exc:
        # (a chunk claiming more bytes than the file holds raises a bare RuntimeError)
        msg = "the file is not a WAV Jarvis can read"
        raise SongRefusedError(msg) from exc
    if (channels, width, kind) != (1, 2, "NONE") or not MIN_RATE <= rate <= MAX_RATE:
        msg = f"the song must be 16-bit mono PCM at {MIN_RATE} to {MAX_RATE} Hz"
        raise SongRefusedError(msg)
    if frames == 0 or len(pcm) != 2 * frames:
        msg = "the song is empty or cut short"
        raise SongRefusedError(msg)
    seconds = frames / rate
    lyrics, times = _meta(data, seconds)
    if seconds > MAX_SONG_SECONDS or seconds * times > MAX_LOOP_SECONDS + 1e-6:
        msg = f"the song is too long (one pass at most {MAX_SONG_SECONDS:g} s)"
        raise SongRefusedError(msg)
    return Sound(pcm, rate, lyrics, times)


def cached(
    probe: Callable[[], bool], seconds: float = CACHE_S, clock: Callable[[], float] = time.monotonic
) -> Callable[[], bool]:
    """Return `probe` asked at most once in `seconds`.

    Whether the voice service runs is asked in every model call and every tool call, and each
    ask is a connection to the control socket.
    """
    seen: tuple[float, bool] | None = None

    def asked() -> bool:
        nonlocal seen
        now = clock()
        if seen is None or not 0 <= now - seen[0] < seconds:
            seen = (now, probe())
        return seen[1]

    return asked


class SongQueue:
    """The songs the voice service took and has yet to play, and how often singing was stopped.

    The control socket's thread puts a song in and the voice loop takes it out between requests.
    `stop` is the owner ending the singing (`jarvisctl hush`, a pause, the wake word spoken over it,
    dictation taking the microphone): it drops what waits and counts, so a request that is
    still writing the next verse of a song is refused its next part (`put`'s `seen`) and told to
    stop, as a spoken request that was hushed is. A song that waited too long is dropped the
    same way (`DROPPED`). A song waits from when the loop could first play it: the time the
    loop spent playing the song before it does not count, so a long song's later verses live.
    A dropped song is audited as `song_dropped` (how many songs, the seconds the first waited),
    which `audit` takes; no words.
    """

    def __init__(
        self, clock: Callable[[], float] = time.monotonic, audit: _Audit | None = None
    ) -> None:
        """Hold no song yet; `audit` is told of a song that waited too long."""
        super().__init__()
        self._clock = clock
        self._audit = audit
        self._lock = threading.Lock()
        self._items: list[tuple[float, Sound]] = []
        self._stops = 0
        self._why = STOPPED
        self._playing_since: float | None = None

    @property
    def waiting(self) -> bool:
        """Whether a song may be waiting; read at every audio frame, so it takes no lock."""
        return bool(self._items)

    @property
    def stops(self) -> int:
        """How many times the singing was stopped."""
        with self._lock:
            return self._stops

    def put(self, sound: Sound, seen: int | None = None) -> int:
        """Keep `sound` to be played; return the count of stops now.

        `seen` is the count the same request was given with its earlier songs, or read when it
        began.

        Raises:
            SongRefusedError: the singing was stopped since `seen`, or too many songs wait.
        """
        with self._lock:
            if seen is not None and seen != self._stops:
                raise SongRefusedError(self._why, stopped=True)
            if len(self._items) >= MAX_WAITING:
                msg = f"{MAX_WAITING} songs are waiting already: wait for the one playing"
                raise SongRefusedError(msg)
            self._items.append((self._clock(), sound))
            return self._stops

    def take(self) -> Sound | None:
        """Return the oldest song still worth playing, or None.

        The loop asks again once the song it was given has played, so the time since it was
        given is not time the next song waited. A song that still waited more than `WAIT_S`
        (the owner dictating, a meeting) is dropped with every other waiting one, and counts
        as a stop, so the request that is writing the rest of it is told.
        """
        with self._lock:
            sound, dropped = self._next()
        if dropped is not None and self._audit is not None:  # off the lock: a write may be slow
            self._audit.record("song_dropped", songs=dropped[0], waited_s=round(dropped[1], 1))
        return sound

    def _next(self) -> tuple[Sound | None, tuple[int, float] | None]:
        """Return the song to play, or what was dropped (how many, the seconds the first waited).

        Called with the lock held.
        """
        now = self._clock()
        if self._playing_since is not None:
            began, self._playing_since = self._playing_since, None
            self._items = [
                (at + now - max(began, at) if at < now else at, sound) for at, sound in self._items
            ]
        if not self._items:
            return None, None
        at, sound = self._items.pop(0)
        if now - at > WAIT_S:
            dropped = (1 + len(self._items), now - at)
            log.info("dropped %d song(s) that waited more than %.0f s", dropped[0], WAIT_S)
            self._items.clear()
            self._stops += 1
            self._why = DROPPED
            return None, dropped
        self._playing_since = now
        return sound, None

    def stop(self) -> None:
        """Drop the waiting songs and count the stop."""
        with self._lock:
            self._items.clear()
            self._stops += 1
            self._why = STOPPED
