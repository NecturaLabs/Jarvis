"""Minimal cross-platform WebSocket client (`wsproto` + stdlib `socket`/`ssl`) with Bearer auth."""

from __future__ import annotations

import contextlib
import json
import socket
import ssl
import time
from typing import TYPE_CHECKING, Any, Final, Self
from urllib.parse import urlsplit

from wsproto import WSConnection
from wsproto.connection import ConnectionType
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Message,
    Ping,
    RejectConnection,
    Request,
    TextMessage,
)
from wsproto.frame_protocol import CloseReason
from wsproto.utilities import ProtocolError

from jarvis.voice_client import VoiceClientError

if TYPE_CHECKING:
    from types import TracebackType
    from urllib.parse import SplitResult

_LOOPBACK: Final = frozenset({"127.0.0.1", "localhost", "::1"})
_DEFAULT_PORTS: Final = {"ws": 80, "wss": 443}
_HANDSHAKE_TIMEOUT_S: Final = 15.0
_WRITE_TIMEOUT_S: Final = 10.0


def build_ws_url(server_url: str, path: str) -> str:
    """Convert an `https://` (or loopback `http://`) server URL + `path` into `wss://` or `ws://`.

    Raises:
        VoiceClientError: non-HTTPS remote URL or malformed address.
    """
    parts = urlsplit(server_url.strip().rstrip("/"))
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        scheme = "wss"
    elif parts.scheme == "http" and host in _LOOPBACK:
        scheme = "ws"
    else:
        msg = "Voice streaming requires an https:// server (plain http:// is allowed on localhost)."
        raise VoiceClientError(msg)
    base_path = parts.path.rstrip("/")
    rel = path if path.startswith("/") else f"/{path}"
    return f"{scheme}://{parts.netloc}{base_path}{rel}"


class UpgradeRefusedError(VoiceClientError):
    """The server answered the upgrade with an HTTP status."""

    def __init__(self, status: int) -> None:
        """Keep the status, never the access token or response body."""
        self.status = status
        super().__init__(f"Gateway rejected WebSocket upgrade (HTTP {status}).")


class GatewayWebSocket:
    """Bearer-authenticated client WebSocket built on `wsproto`."""

    def __init__(
        self,
        url: str,
        bearer: str,
        *,
        timeout_s: float = _HANDSHAKE_TIMEOUT_S,
        max_text: int | None = None,
    ) -> None:
        """Connect to `url` with `Authorization: Bearer <bearer>` and complete the WS handshake.

        Raises:
            VoiceClientError: connection, TLS, or WebSocket handshake failed.
        """
        self._max_text = max_text
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname or ""
        if scheme not in _DEFAULT_PORTS or not host:
            msg = f"Invalid WebSocket URL: {url}"
            raise VoiceClientError(msg)
        if scheme == "ws" and host.lower() not in _LOOPBACK:
            msg = "Plain ws:// is only allowed on localhost; use wss:// for remote servers."
            raise VoiceClientError(msg)
        target = parts.path or "/"
        if parts.query:
            target = f"{target}?{parts.query}"

        try:
            with contextlib.ExitStack() as cleanup:
                self._connect(parts, timeout_s, cleanup)
                self._handshake(parts.netloc, target, bearer, timeout_s)
                cleanup.pop_all()
        except (OSError, ProtocolError) as exc:
            msg = f"Could not connect to {url}: {exc}"
            raise VoiceClientError(msg) from exc

    def _connect(self, parts: SplitResult, timeout_s: float, cleanup: contextlib.ExitStack) -> None:
        host = parts.hostname or ""
        port = parts.port or _DEFAULT_PORTS[parts.scheme]
        self._sock = socket.create_connection((host, port), timeout=timeout_s)
        cleanup.callback(self._sock.close)
        if parts.scheme == "wss":
            ctx = ssl.create_default_context()
            self._sock = ctx.wrap_socket(self._sock, server_hostname=host)
            cleanup.callback(self._sock.close)

    def _handshake(self, host_header: str, target: str, bearer: str, timeout_s: float) -> None:
        self._conn = WSConnection(ConnectionType.CLIENT)
        self._text_buf: list[str] = []
        self._text_size = 0
        self._closed = False
        extra_headers: list[tuple[bytes, bytes]] = []
        if bearer:
            extra_headers.append((b"Authorization", f"Bearer {bearer}".encode("ascii")))
        req = Request(host=host_header, target=target, extra_headers=extra_headers)
        self._sendall(self._conn.send(req))
        self._await_accept(timeout_s)

    def _await_accept(self, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while (remaining := deadline - time.monotonic()) > 0:
            self._sock.settimeout(remaining)
            chunk = self._sock.recv(16_384)
            if not chunk:
                msg = "Server closed connection during WebSocket handshake."
                raise VoiceClientError(msg)
            self._conn.receive_data(chunk)
            for event in self._conn.events():
                if isinstance(event, AcceptConnection):
                    return
                if isinstance(event, RejectConnection):
                    raise UpgradeRefusedError(event.status_code)
        raise TimeoutError("WebSocket upgrade timed out.")

    def _sendall(self, data: bytes, timeout_s: float = _WRITE_TIMEOUT_S) -> None:
        if self._closed or not data:
            return
        self._sock.settimeout(timeout_s)
        try:
            self._sock.sendall(data)
        except OSError as exc:
            self._closed = True
            msg = f"Voice connection lost: {exc}"
            raise VoiceClientError(msg) from exc

    def send_json(self, payload: dict[str, Any], *, timeout_s: float = _WRITE_TIMEOUT_S) -> None:
        """Send one JSON text message."""
        if self._closed:
            return
        self._sendall(self._conn.send(Message(data=json.dumps(payload))), timeout_s)

    def send_bytes(self, data: bytes) -> None:
        """Send one binary PCM message."""
        if self._closed or not data:
            return
        self._sendall(self._conn.send(Message(data=data)))

    def receive(self, *, timeout_s: float = 0.2) -> list[dict[str, Any]]:
        """Read JSON events arriving within `timeout_s`; return `[]` on poll timeout.

        Raises:
            VoiceClientError: the remote closed or broke the WebSocket connection.
        """
        if self._closed:
            msg = "Voice connection is closed."
            raise VoiceClientError(msg)
        try:
            # The HTTP upgrade and first WebSocket frame can arrive together.
            if buffered := self._messages():
                return buffered
            self._read_frames(timeout_s)
            return self._messages()
        except TimeoutError:
            return []
        except OSError as exc:
            self._closed = True
            msg = f"Voice connection closed: {exc}"
            raise VoiceClientError(msg) from exc
        except ProtocolError as exc:
            self._closed = True
            msg = f"Voice protocol error: {exc}"
            raise VoiceClientError(msg) from exc

    def _read_frames(self, timeout_s: float) -> None:
        self._sock.settimeout(timeout_s)
        chunk = self._sock.recv(65_536)
        if not chunk:
            self._closed = True
            msg = "Voice gateway closed the connection."
            raise VoiceClientError(msg)
        self._conn.receive_data(chunk)

    def _messages(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for event in self._conn.events():
            if isinstance(event, TextMessage):
                if (message := self._text(event)) is not None:
                    out.append(message)
            elif isinstance(event, BytesMessage) and self._max_text is not None:
                raise VoiceClientError("Gateway WebSocket sent unexpected binary data.")
            elif isinstance(event, Ping):
                self._sendall(self._conn.send(event.response()))
            elif isinstance(event, CloseConnection):
                self._closed = True
                # The final transcript and close frame can share one TCP read.
                if out:
                    return out
                msg = f"Voice gateway closed ({event.reason or 'normal'})."
                raise VoiceClientError(msg)
        return out

    def _text(self, event: TextMessage) -> dict[str, Any] | None:
        self._text_size += len(event.data.encode())
        if self._max_text is not None and self._text_size > self._max_text:
            raise VoiceClientError("Gateway WebSocket message is too large.")
        self._text_buf.append(event.data)
        if not event.message_finished:
            return None
        raw = "".join(self._text_buf)
        self._text_buf.clear()
        self._text_size = 0
        try:
            parsed = json.loads(raw)
        except ValueError, RecursionError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed
        if self._max_text is not None:
            raise VoiceClientError("Gateway WebSocket sent invalid JSON.")
        return None

    @property
    def closed(self) -> bool:
        """Whether the socket has already reported a close."""
        return self._closed

    def abort(self) -> None:
        """Drop the connection and interrupt an in-progress read without waiting for a reply."""
        self._closed = True
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self._sock.close()

    def close(self) -> None:
        """Release the socket even after a peer close or a failed read."""
        if not self._closed:
            self._closed = True
            with contextlib.suppress(OSError, ProtocolError):
                self._sock.settimeout(2.0)
                self._sock.sendall(self._conn.send(CloseConnection(CloseReason.NORMAL_CLOSURE)))
        with contextlib.suppress(OSError):
            self._sock.close()

    def __enter__(self) -> Self:
        """Enter the stream context."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Release the stream on exit."""
        self.close()
