# SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""The native client's authenticated model WebSocket. Only completed turns reuse it."""

from __future__ import annotations

import json
import threading
import time
import weakref
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from jarvis.voice_client import VoiceClientError
from jarvis.voice_client.ws import GatewayWebSocket, UpgradeRefusedError, build_ws_url

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

    from jarvis.client.creds import Credentials

ROUTE = "/gateway/v1/chat/ws"
_HANDSHAKE_S = 4.0
_SEND_S = 30.0
_MAX_HEADER = 256
_READY = {"type": "ready", "version": 1}
_PROBE_AFTER_S = 15.0
_POLL_S = 0.1
_MAX_FRAME = 16 * 1024 * 1024
_MAX_CALL = 24 * 1024 * 1024
_MAX_ID = 2**31 - 1
_HTTP_MAX_STATUS = 599
_HEADER_LIMITS = {"retry-after", "jarvis-dispatch", "x-jarvis-usage-warning"}


class SocketConnectError(OSError):
    """Opening the socket failed before a model request could be sent."""


class SocketUnsupportedError(Exception):
    """An older gateway does not offer this route; no request was sent."""


@dataclass(slots=True)
class _Link:
    ws: GatewayWebSocket
    server: str
    access: str
    last: float = field(default_factory=time.monotonic)
    key: int = 0
    queued: deque[dict[str, Any]] = field(default_factory=deque)

    def receive(self, deadline: float) -> dict[str, Any]:
        while not self.queued:
            self.queued.extend(self.ws.receive(timeout_s=min(_POLL_S, _left(deadline))))
        return self.queued.popleft()


def _left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Chat request deadline passed.")
    return remaining


def _headers(frame: dict[str, Any]) -> dict[str, str]:
    headers = frame.get("headers")
    if not isinstance(headers, dict):
        return {}
    return {
        name: value
        for name, value in headers.items()
        if isinstance(name, str)
        and name.lower() in _HEADER_LIMITS
        and isinstance(value, str)
        and len(value) <= _MAX_HEADER
        and value.isascii()
        and value.isprintable()
    }


@dataclass(slots=True)
class _IdleSocket:
    link: _Link | None = None

    def close(self) -> None:
        if self.link is not None:
            self.link.ws.abort()
            self.link = None


class ChatSocket:
    """One reusable connection per agent session, with an exclusive lease per request."""

    def __init__(self) -> None:
        """Create a lazy socket; the first model request opens it."""
        self._lock = threading.Lock()
        self._state = threading.Lock()
        self._closed = False
        self._idle = _IdleSocket()
        self._running: set[SocketAttempt] = set()
        weakref.finalize(self, self._idle.close)

    @contextmanager
    def lease(self, owner: SocketAttempt) -> Generator[tuple[_Link | None, bool]]:
        """Take the idle socket, or run overlapped work on a separate socket.

        Raises:
            InterruptedError: this model session is closed.
        """
        pooled = self._lock.acquire(blocking=False)
        try:
            with self._state:
                if self._closed:
                    raise InterruptedError("Model session closed.")
                self._running.add(owner)
                link = self._idle.link if pooled else None
                if pooled:
                    self._idle.link = None
            yield link, pooled
        finally:
            with self._state:
                self._running.discard(owner)
            if pooled:
                self._lock.release()

    def attempt(self) -> SocketAttempt:
        """Isolate cancellation from any future owner of this socket."""
        return SocketAttempt(self)

    def keep(self, link: _Link) -> None:
        """Return a finished socket while still holding the session lease."""
        with self._state:
            if self._closed:
                link.ws.abort()
            else:
                self._idle.link = link
                link.last = time.monotonic()

    def close(self) -> None:
        """Close the idle connection and cancel model requests still in flight."""
        with self._state:
            self._closed = True
            self._idle.close()
            running = tuple(self._running)
        for owner in running:
            owner.abort()


class SocketAttempt:
    """A single owner of a socket until its final response frame or cancellation."""

    def __init__(self, pool: ChatSocket) -> None:
        """Hold only this request's abort state."""
        self._pool = pool
        self._guard = threading.Lock()
        self._active: _Link | None = None
        self._stopped = False
        self._done = False

    def _adopt(self, link: _Link) -> None:
        with self._guard:
            if self._stopped:
                link.ws.abort()
                raise InterruptedError("Chat request stopped.")
            self._active = link

    def check(self) -> None:
        """Refuse to dispatch after cancellation, including fallback to an older gateway.

        Raises:
            InterruptedError: the caller stopped waiting for this request.
        """
        with self._guard:
            if self._stopped:
                raise InterruptedError("Chat request stopped.")

    def abort(self) -> None:
        """Interrupt only this request, never a socket already returned to the session."""
        with self._guard:
            self._stopped = True
            if self._active is not None and not self._done:
                self._active.ws.abort()

    def finish(self, link: _Link) -> None:
        """Disarm cancellation as soon as a terminal frame has been received."""
        with self._guard:
            self._done = self._active is link and not self._stopped and not link.queued

    @contextmanager
    def open(
        self, credentials: Credentials, body: dict[str, Any], deadline: float
    ) -> Generator[SocketResponse]:
        """Send one request and return its first validated response frame."""
        with self._pool.lease(self) as (previous, pooled):
            link = previous
            try:
                self.check()
                link = self._choose(link, credentials, deadline)
                if link is None:
                    link = self._connect(credentials, deadline)
                self._adopt(link)
                yield self._start(link, body, deadline)
            finally:
                self._release(link, pooled=pooled)

    def _release(self, link: _Link | None, *, pooled: bool) -> None:
        if link is None:
            return
        with self._guard:
            self._active = None
            if pooled and self._done and not link.ws.closed:
                self._pool.keep(link)
            else:
                link.ws.abort()

    def _choose(
        self, link: _Link | None, credentials: Credentials, deadline: float
    ) -> _Link | None:
        if link is None:
            return None
        if (
            link.ws.closed
            or link.server != credentials.server
            or link.access != credentials.access_token
            or link.key >= _MAX_ID
        ):
            link.ws.abort()
            return None
        if time.monotonic() - link.last < _PROBE_AFTER_S:
            return link
        self._adopt(link)
        try:
            probe = min(deadline, time.monotonic() + 1.0)
            link.ws.send_json({"type": "ping"}, timeout_s=_left(probe))
            if link.receive(probe).get("type") == "pong" and not link.queued:
                return link
        except VoiceClientError, OSError:
            pass
        link.ws.abort()
        return None

    def _connect(self, credentials: Credentials, deadline: float) -> _Link:
        try:
            url = build_ws_url(credentials.server, ROUTE)
            ws = GatewayWebSocket(
                url,
                credentials.access_token,
                timeout_s=min(_HANDSHAKE_S, _left(deadline)),
                max_text=_MAX_FRAME,
            )
        except UpgradeRefusedError as exc:
            self.check()
            if exc.status in {HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED}:
                raise SocketUnsupportedError from exc
            raise
        except (VoiceClientError, OSError) as exc:
            raise SocketConnectError("Could not open model WebSocket.") from exc
        link = _Link(ws, credentials.server, credentials.access_token)
        try:
            self._adopt(link)
            self._ready(link, deadline)
        except (VoiceClientError, OSError) as exc:
            ws.abort()
            raise SocketConnectError("Model WebSocket did not become ready.") from exc
        return link

    @staticmethod
    def _ready(link: _Link, deadline: float) -> None:
        ready = link.receive(min(deadline, time.monotonic() + _HANDSHAKE_S))
        if ready != _READY or link.queued:
            raise OSError("Unsupported model WebSocket protocol.")

    def _start(self, link: _Link, body: dict[str, Any], deadline: float) -> SocketResponse:
        if len(json.dumps(body).encode()) > _MAX_CALL:
            return SocketResponse.refused(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Model request is too large."
            )
        self.check()
        link.key += 1
        try:
            link.ws.send_json(
                {"type": "generate", "id": link.key, "body": body},
                timeout_s=min(_SEND_S, _left(deadline)),
            )
            first = _frame(link, deadline)
        except (VoiceClientError, OSError) as exc:
            raise OSError("Model WebSocket reply interrupted.") from exc
        response = SocketResponse(first, link, self, deadline)
        if first.get("type") == "result":
            self.finish(link)
        return response


def _frame(link: _Link, deadline: float) -> dict[str, Any]:
    frame = link.receive(deadline)
    if type(frame.get("id")) is not int or frame.get("id") != link.key:
        raise OSError("Unexpected model WebSocket response.")
    return frame


class SocketResponse:
    """Adapt JSON frames to the existing local stream reader, not to an SSE network route."""

    def __init__(
        self,
        first: dict[str, Any],
        link: _Link | None,
        owner: SocketAttempt | None,
        deadline: float = 0.0,
    ) -> None:
        """Validate the opening frame and retain its reader.

        Raises:
            OSError: missing or invalid response metadata.
        """
        status = first.get("status")
        if type(status) is not int or not HTTPStatus.OK <= status <= _HTTP_MAX_STATUS:
            raise OSError("Invalid model WebSocket response.")
        if first.get("type") not in {"result", "start"}:
            raise OSError("Unexpected model WebSocket response.")
        self.status_code = status
        self.headers = _headers(first)
        self._first, self._link, self._owner, self._deadline = first, link, owner, deadline

    @classmethod
    def refused(cls, status: int, words: str) -> SocketResponse:
        """Represent a request refused before any generation frame was sent."""
        frame = {
            "type": "result",
            "status": int(status),
            "body": {"error": {"message": words, "type": "invalid_request"}},
        }
        return cls(frame, None, None)

    @property
    def is_error(self) -> bool:
        """Whether the gateway rejected the call."""
        return self.status_code >= HTTPStatus.BAD_REQUEST

    def interrupt(self) -> None:
        """Stop this request without tearing down a later request on the same socket."""
        if self._owner is not None:
            self._owner.abort()

    def iter_bytes(self) -> Iterator[bytes]:
        """Yield result data in the shared reader's local format.

        Raises:
            OSError: the generation stream closed or sent an invalid frame.
        """
        if self._first.get("type") == "result":
            yield json.dumps(self._first.get("body")).encode()
            return
        if self._link is None or self._owner is None:
            raise OSError("Missing model WebSocket stream.")
        while True:
            try:
                frame = _frame(self._link, self._deadline)
            except VoiceClientError as exc:
                raise OSError("Model WebSocket reply interrupted.") from exc
            if frame.get("type") == "done":
                self._owner.finish(self._link)
                yield b"data: [DONE]\n\n"
                return
            if frame.get("type") != "delta" or not isinstance(frame.get("event"), dict):
                raise OSError("Model WebSocket reply interrupted.")
            yield b"data: " + json.dumps(frame["event"]).encode() + b"\n\n"
