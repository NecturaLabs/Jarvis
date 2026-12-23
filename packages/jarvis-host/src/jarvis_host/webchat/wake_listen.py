"""Unified server-side VAD-gated wake-listen and STT over one WebSocket (ADR 0062).

Serves BOTH `WS /api/wake-listen` (Jarvis Web browser cookie) and `WS /gateway/v1/wake-listen`
(`jarvis` CLI Bearer token). Clients run public MIT Silero VAD locally and stream ONLY speech
bursts (16 kHz mono 16-bit PCM). Private wake models stay strictly on the server:
  - One persistent wake detector per connection (`noreset` across bursts, matching offline sim).
  - Non-matching bursts are dropped immediately in memory — never logged, saved, or transcribed.
  - On wake match, the server sends `{"type": "wake", "phrase": ...}` and transitions seamlessly
    on the same socket into STT dictation (`words` -> `final`), then returns to wake-wait.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, override

from jarvis import contract
from jarvis_host.audioerror import HearingError
from jarvis_host.webchat.listen import (
    BUSY,
    CHECK_S,
    DOWN,
    MAX_TEXT,
    GoneError,
    Link,
    accept_token,
    could_not_hear,
    finish,
)
from jarvis_host.webchat.speech import MAX_HEARD_S, RATE, VAD_SETTINGS, SpeechBusyError, SpeechError

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable
    from email.message import Message as Headers
    from pathlib import Path

    from jarvis_host.speechproc.base import Listening, WakeEar
    from jarvis_host.webchat.speech import Speech

log = logging.getLogger(__name__)

LIMITS: Final = contract.LIMITS["wake_listen"]
FRAME_BYTES: Final[int] = LIMITS["frame_samples"] * 2  # `audio.base.FRAME`, 80 ms at 16 kHz
KEEPALIVE_S: Final[float] = LIMITS["alive_s"]
BURST_CAP_S: Final[int] = LIMITS["burst_s"]
BURST_CAP_BYTES: Final = BURST_CAP_S * RATE * 2
DICTATE_IDLE_S: Final[float] = contract.LIMITS["listen"]["idle_s"]
DICTATE_LATE_S: Final[float] = contract.LIMITS["listen"]["late_s"]
WAKE_IDLE_S: Final[float] = LIMITS[
    "idle_s"
]  # client sends ping or audio within 3 min, else disconnect
# What a client is told that gets no wake word listened for, and one whose detector fails for good.
WAKE_BUSY: Final = HTTPStatus.TOO_MANY_REQUESTS, "Jarvis is already listening for a wake word."
WAKE_DOWN: Final = (
    HTTPStatus.SERVICE_UNAVAILABLE,
    "Wake-word listening is not available here.",
)
WAKE_LOST: Final = "Jarvis stopped listening for its wake word."


@dataclass(frozen=True, slots=True)
class WakeListener:
    """Who is listening for a wake word on this socket."""

    speech: Speech
    root: Path
    alive: Callable[[], bool]
    keep_pending: bool = True


def serve(
    sock: socket.socket, headers: Headers, listener: WakeListener
) -> tuple[HTTPStatus, str] | None:
    """Handle one VAD-gated wake-listen WebSocket; return `(status, error)` if refused early."""
    if not (token := accept_token(headers)):
        return HTTPStatus.BAD_REQUEST, "Wake-listen audio is sent here over a WebSocket."
    try:
        with (
            listener.speech.wake_session(listener.root) as ear,
            contextlib.suppress(GoneError),
        ):
            _listen(_WakeLink(sock, token), ear, listener)
    except SpeechBusyError:
        return WAKE_BUSY
    except SpeechError:
        return WAKE_DOWN
    return None


def _listen(link: _WakeLink, ear: WakeEar, listener: WakeListener) -> None:
    """Listen until the client leaves; when the detector fails for good, say so and end."""
    try:
        _loop(link, ear, listener)
    except HearingError as exc:
        log.warning("wake-word listening ended: %s", exc)
        link.send("error", error=WAKE_LOST)
        link.close("stopped listening")


def _parse_control(text: str) -> str:
    if len(text) > MAX_TEXT:
        return ""
    try:
        data = json.loads(text)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    kind = data.get("type")
    return kind if isinstance(kind, str) else ""


def _check_session(link: Link, listener: WakeListener) -> None:
    if not listener.alive():
        link.close("signed out")
        raise GoneError


class _WakeLink(Link):
    """Keep unread messages across the switch from detection to dictation."""

    @override
    def receive(self) -> list[bytes | str]:
        if self.pending:
            pending, self.pending = self.pending, []
            return pending
        return super().receive()

    def __init__(self, sock: socket.socket, token: str) -> None:
        super().__init__(sock, token)
        self.pending: list[bytes | str] = []


class _Burst:
    """Buffer incomplete frames and cap each speech burst without resetting the detector.

    Audio outside a burst is dropped: it is what the client still sent of the last request when
    that ended.
    """

    def __init__(self) -> None:
        self.buf = bytearray()
        self.size = 0
        self.speaking = False

    def clear(self, *, speaking: bool = False) -> None:
        self.buf.clear()
        self.size = 0
        self.speaking = speaking

    def feed(self, piece: bytes, ear: WakeEar) -> bytes | None:
        if not self.speaking:
            return None
        self.size += len(piece)
        if self.size > BURST_CAP_BYTES:
            self.buf.clear()
            return None
        self.buf.extend(piece)
        whole = len(self.buf) // FRAME_BYTES * FRAME_BYTES
        if not whole:
            return None
        if (frame := ear.heard(bytes(self.buf[:whole]))) is not None:
            tail = bytes(self.buf[(frame + 1) * FRAME_BYTES :])
            self.clear()
            return tail
        del self.buf[:whole]
        return None


def _control(link: Link, burst: _Burst, message: str) -> bool:
    cmd = _parse_control(message)
    if cmd == "stop":
        link.close("stopped")
        return True
    if cmd == "ping":
        link.send("pong")
    if cmd in {"burst_start", "burst_end"}:
        burst.clear(speaking=cmd == "burst_start")
    return False


def _loop(link: _WakeLink, ear: WakeEar, listener: WakeListener) -> None:
    """Alternate between `wake` scoring (in memory) and `dictate` (STT) on one socket.

    Raises:
        GoneError: The client disconnected, became idle or lost its session.
    """
    burst = _Burst()
    checked = pinged = heard_from = time.monotonic()
    link.send("ready", mode="wake", vad=dict(VAD_SETTINGS))

    while True:
        pieces = link.receive()
        now = time.monotonic()
        if pieces:
            heard_from = now
        if now - checked >= CHECK_S:
            checked = now
            _check_session(link, listener)
        if now - pinged >= KEEPALIVE_S:
            pinged = now
            link.send("alive")
        if now - heard_from > WAKE_IDLE_S:
            link.close("idle")
            raise GoneError

        for index, piece in enumerate(pieces):
            if isinstance(piece, str):
                if _control(link, burst, piece):
                    return
            elif (tail := burst.feed(piece, ear)) is not None:
                link.pending = pieces[index + 1 :]
                link.send("wake", phrase=ear.phrase())
                _dictate_turn(link, listener, tail)
                heard_from = pinged = checked = time.monotonic()
                link.send("ready", mode="wake", vad=dict(VAD_SETTINGS))
                break


def _dictate_turn(link: Link, listener: WakeListener, initial_pcm: bytes) -> None:
    """Run one post-wake STT turn on the same socket, then return to wake-wait."""
    speech = listener.speech
    try:
        with speech.dictation(listener.root, request=True) as dictation:
            if _collect(link, listener, initial_pcm, dictation):
                finish(link, listener, dictation)
    except HearingError as exc:
        could_not_hear(link, listener, exc)
    except SpeechBusyError:
        link.send("error", error=BUSY[1])
    except SpeechError:
        link.send("error", error=DOWN[1])


def _consume(link: Link, dictation: Listening, pieces: list[bytes | str]) -> str:
    for piece in pieces:
        if isinstance(piece, bytes):
            dictation.add(piece)
            continue
        cmd = _parse_control(piece)
        if cmd in {"cancel", "stop"}:
            return cmd
        if cmd == "ping":
            link.send("pong")
    return ""


def _collect(link: Link, listener: WakeListener, initial_pcm: bytes, dictation: Listening) -> bool:
    if initial_pcm:
        dictation.add(initial_pcm)
    shown = ""
    came = checked = began = time.monotonic()
    while (
        dictation.seconds < MAX_HEARD_S and time.monotonic() - began < MAX_HEARD_S + DICTATE_LATE_S
    ):
        pieces = link.receive()
        now = time.monotonic()
        if pieces:
            came = now
        elif now - came > DICTATE_IDLE_S:
            break
        if now - checked >= CHECK_S:
            checked = now
            _check_session(link, listener)
        command = _consume(link, dictation, pieces)
        if command == "cancel":
            link.send("cancelled")
            return False
        if command == "stop":
            break
        heard = dictation.hear()
        if heard.words and heard.words != shown:
            shown = heard.words
            link.send("words", text=shown)
        if heard.ended:
            break

    return True
