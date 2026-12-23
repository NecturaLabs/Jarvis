"""Speech turned into words while it is said: the web chat's microphone over a WebSocket.

The page sends its microphone as 16 kHz mono 16-bit samples in binary messages and
`{"type": "stop"}` when the person is done; closing the socket drops what was said. It is sent
`ready`, `words` (all that is heard so far, which a later one may correct) and last `final`, with
the recording's clip. One thread serves a socket: while a pass runs, the sound waits in the
socket's own buffer.
"""

import base64
import binascii
import contextlib
import json
import logging
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING

from wsproto.connection import Connection, ConnectionType
from wsproto.events import BytesMessage, CloseConnection, Message, Ping, TextMessage
from wsproto.frame_protocol import CloseReason
from wsproto.utilities import ProtocolError, generate_accept_token

from jarvis import contract
from jarvis_host.audioerror import HearingError
from jarvis_host.webchat.speech import MAX_HEARD_S, SpeechBusyError, SpeechError, reason
from jarvis_host.webchat.weblog import speech_timed

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterator
    from email.message import Message as Headers
    from pathlib import Path

    from jarvis_host.speechproc.base import Listening
    from jarvis_host.webchat.speech import Speech
    from jarvis_host.webchat.wake_listen import WakeListener

log = logging.getLogger(__name__)

LIMITS = contract.LIMITS["listen"]
IDLE_S: float = LIMITS["idle_s"]  # a page that sends nothing for this long is gone
POLL_S = 0.2
WRITE_S = 10.0
LATE_S: float = LIMITS["late_s"]  # a dictation may stay open this much longer than its sound lasts
CHECK_S: float = LIMITS["check_s"]  # how often the person's sign-in is checked again
MAX_TEXT: int = LIMITS["text_bytes"]
KEY_BYTES = 16
BUSY = HTTPStatus.TOO_MANY_REQUESTS, "Jarvis is already listening to you."
DOWN = HTTPStatus.SERVICE_UNAVAILABLE, "Jarvis can't listen live here."


class GoneError(Exception):
    """The page closed the socket, broke the protocol or stopped sending."""


def accept_token(headers: Headers) -> str:
    """Return the answer to a WebSocket handshake, or "" when `headers` are not one."""
    key = headers.get("Sec-WebSocket-Key", "")
    upgrades = headers.get("Connection", "").lower().replace(" ", "").split(",")
    try:
        whole = len(base64.b64decode(key, validate=True)) == KEY_BYTES
    except binascii.Error, ValueError:
        whole = False
    if (
        not whole
        or headers.get("Upgrade", "").lower() != "websocket"
        or "upgrade" not in upgrades
        or headers.get("Sec-WebSocket-Version") != "13"
    ):
        return ""
    return generate_accept_token(key.encode()).decode()


class Link:
    """One WebSocket: messages in, events out."""

    def __init__(
        self,
        sock: socket.socket,
        token: str,
        *,
        max_text: int = MAX_TEXT,
        binary: bool = True,
        max_binary: int = 0,
    ) -> None:
        """Answer the page's handshake on `sock` with `token`.

        A page that is gone raises `GoneError`, here as in every method.
        """
        super().__init__()
        self._sock = sock
        self._lock = threading.Lock()
        self._frames = Connection(ConnectionType.SERVER)
        self._text: list[str] = []
        self._size = 0
        self._bytes: list[bytes] = []
        self._bytes_size = 0
        self._max_text = max_text
        self._binary = binary
        self._max_binary = max_binary
        self._write(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + token.encode() + b"\r\n\r\n"
        )

    def receive(self) -> list[bytes | str]:
        """Return what arrived within `POLL_S`: pieces of sound, and whole text messages."""
        return self._read(POLL_S)

    def receive_nowait(self) -> list[bytes | str]:
        """Return any complete frames already buffered on `sock` without waiting."""
        with self._lock:
            return self._read(0.0)

    def _read(self, timeout: float) -> list[bytes | str]:
        self._sock.settimeout(timeout)
        try:
            data = self._sock.recv(65_536)
        except BlockingIOError, TimeoutError:
            return []
        except OSError as exc:
            raise GoneError from exc
        if not data:
            raise GoneError
        try:
            self._frames.receive_data(data)
            return [piece for event in self._frames.events() if (piece := self._take(event))]
        except ProtocolError as exc:
            raise GoneError from exc

    def _take_bytes(self, event: BytesMessage) -> bytes | None:
        if not self._binary:
            raise GoneError
        chunk = bytes(event.data)
        if not self._max_binary:
            return chunk
        self._bytes_size += len(chunk)
        if self._bytes_size > self._max_binary:
            raise GoneError
        self._bytes.append(chunk)
        if not event.message_finished:
            return None
        payload = b"".join(self._bytes)
        self._bytes.clear()
        self._bytes_size = 0
        return payload

    def _take(self, event: object) -> bytes | str | None:
        if isinstance(event, BytesMessage):
            return self._take_bytes(event)
        if isinstance(event, TextMessage):
            self._size += len(event.data.encode())
            if self._size > self._max_text:
                raise GoneError
            self._text.append(event.data)
            if not event.message_finished:
                return None
            text = "".join(self._text)
            self._text.clear()
            self._size = 0
            return text
        if isinstance(event, Ping):
            self._write(self._frames.send(event.response()))
        elif isinstance(event, CloseConnection):
            with contextlib.suppress(GoneError, ProtocolError):
                self._write(self._frames.send(event.response()))
            raise GoneError
        return None

    def send(self, kind: str, /, **values: object) -> None:
        """Send one event.

        A page that is gone raises `GoneError`.
        """
        with self._lock:
            self._write(self._frames.send(Message(data=json.dumps({"type": kind, **values}))))

    def send_raw_text(self, text: str) -> None:
        """Send an already-serialized JSON text frame without re-encoding."""
        with self._lock:
            self._write(self._frames.send(Message(data=text)))

    def close(self, why: str = "") -> None:
        """End the conversation, telling the page why."""
        with self._lock, contextlib.suppress(GoneError, ProtocolError):
            self._write(self._frames.send(CloseConnection(CloseReason.NORMAL_CLOSURE, why)))

    def _write(self, data: bytes) -> None:
        self._sock.settimeout(WRITE_S)
        try:
            self._sock.sendall(data)
        except OSError as exc:
            raise GoneError from exc


@dataclass(frozen=True, slots=True)
class Listener:
    """Who is listened to, and how."""

    speech: Speech
    root: Path  # the person's profile folder
    alive: Callable[[], bool]  # whether they are still signed in
    # One request said after the wake word: it ends by itself when the person stops talking, as
    # the voice service's do.
    request: bool = False
    # The page names the kept recording when it sends the request. A computer sends only the
    # words, so its recording is not kept.
    keep_pending: bool = True


def serve(
    sock: socket.socket, headers: Headers, listener: Listener
) -> tuple[HTTPStatus, str] | None:
    """Turn what a page says on `sock` into words; return why not when it was never begun.

    `headers` are the page's handshake.
    """
    if not (token := accept_token(headers)):
        return HTTPStatus.BAD_REQUEST, contract.TEXTS["voice"]["socket"]
    try:
        with (
            listener.speech.dictation(listener.root, request=listener.request) as dictation,
            contextlib.suppress(GoneError),
        ):
            _converse(Link(sock, token), dictation, listener)
    except SpeechBusyError:
        return BUSY
    except SpeechError:
        return DOWN
    return None


def _converse(link: Link, dictation: Listening, listener: Listener) -> None:
    link.send("ready")
    try:
        _follow(link, dictation, listener.alive)
        finish(link, listener, dictation)
    except HearingError as exc:
        could_not_hear(link, listener, exc)
    link.close()


def _follow(link: Link, dictation: Listening, alive: Callable[[], bool]) -> None:
    """Send the words as they are heard, until the recording ends."""
    shown = ""
    for _ in _until_stopped(link, dictation, alive):
        heard = dictation.hear()
        if heard.words and heard.words != shown:
            shown = heard.words
            link.send("words", text=shown)
        if heard.ended:
            break


def finish(link: Link, listener: Listener | WakeListener, dictation: Listening) -> None:
    """Send the words of the whole recording, kept until its request is sent.

    A recording that can't be made out, or kept, is told to the page (`could_not_hear`).
    """
    try:
        with speech_timed("dictate"):
            words = dictation.finish()
        clip = (
            listener.speech.keep_pending(listener.root, dictation.recording(), words)
            if words and listener.keep_pending
            else ""
        )
    except (HearingError, OSError) as exc:
        could_not_hear(link, listener, exc)
    else:
        link.send("final", text=words, clip=clip)


def could_not_hear(link: Link, listener: Listener | WakeListener, why: Exception) -> None:
    """Tell the page that nothing came of its recording."""
    link.send("error", error=not_heard(listener.speech, why))


def not_heard(speech: Speech, why: Exception) -> str:
    """Return what is said when nothing came of a recording."""
    log.warning("a dictation could not be finished: %s", reason(why))
    if isinstance(why, HearingError):
        return speech.not_heard()[1]
    return "Jarvis couldn't make out that recording."


def _until_stopped(link: Link, dictation: Listening, alive: Callable[[], bool]) -> Iterator[None]:
    """Yield after each piece of the conversation until the page stops or has said enough.

    Raises:
        GoneError: nothing came for `IDLE_S`, or the person was signed out.
    """
    came = checked = began = time.monotonic()
    while dictation.seconds < MAX_HEARD_S and time.monotonic() - began < MAX_HEARD_S + LATE_S:
        pieces = link.receive()
        now = time.monotonic()
        if pieces:
            came = now
        elif now - came > IDLE_S:
            raise GoneError
        if now - checked >= CHECK_S:
            checked = now
            if not alive():
                link.close("signed out")
                raise GoneError
        for piece in pieces:
            if isinstance(piece, bytes):
                dictation.add(piece)
            elif _asks_to_stop(piece):
                return
        yield


def _asks_to_stop(text: str) -> bool:
    try:
        said = json.loads(text)
    except ValueError:
        return False
    return isinstance(said, dict) and said.get("type") == "stop"
