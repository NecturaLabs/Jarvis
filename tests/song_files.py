"""Writes a song for the voice service as a front end does: a private WAV in the songs folder."""

import json
import struct
from typing import TYPE_CHECKING

from jarvis_host.sing import handover

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.operations import Sound

NAME = "song-0123456789abcdef.wav"


def _chunk(ident: bytes, body: bytes) -> bytes:
    return ident + struct.pack("<I", len(body)) + body + (b"\0" if len(body) % 2 else b"")


def wav(
    pcm: bytes,
    *,
    rate: int = 24000,
    channels: int = 1,
    bits: int = 16,
    meta: bytes | None = b'{"times": 1, "lyrics": []}',
) -> bytes:
    """Return a song's file; without `meta` it has no words."""
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * 2, 2, bits)
    body = b"WAVE" + _chunk(b"fmt ", fmt) + _chunk(b"data", pcm)
    if meta is not None:
        body += _chunk(handover.LYRICS_CHUNK, meta)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def folder() -> Path:
    """Return the songs folder, made so that only the user may enter it."""
    made = handover.songs_dir()
    made.mkdir(mode=0o700, parents=True, exist_ok=True)
    made.chmod(0o700)
    return made


def put(data: bytes, name: str = NAME, mode: int = 0o600) -> Path:
    """Write `data` into the songs folder."""
    path = folder() / name
    path.write_bytes(data)
    path.chmod(mode)
    return path


def write(sound: Sound) -> Path:
    """Write `sound` with its words."""
    meta = {"times": sound.times, "lyrics": [[a, b, text] for a, b, text in sound.lyrics]}
    return put(wav(sound.pcm, rate=sound.rate, meta=json.dumps(meta).encode()))
