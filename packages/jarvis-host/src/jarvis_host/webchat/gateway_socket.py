# SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Persistent native-CLI model requests. Auth, quota and scheduling stay in Gateway."""

from __future__ import annotations

import contextlib
import json
import select
import socket
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from jarvis_host.webchat import gateway, listen

if TYPE_CHECKING:
    from collections.abc import Callable
    from email.message import Message

    from jarvis_host.webchat.device_api import Standing

ROUTE = "/gateway/v1/chat/ws"
_IDLE_S = 90
_LIFETIME_S = 30 * 60
_SLOTS = threading.BoundedSemaphore(32)
_MAX_PER_PROFILE = 8
_OPEN: dict[str, int] = {}
_OPEN_LOCK = threading.Lock()


def _admit(profile: str) -> bool:
    with _OPEN_LOCK:
        count = _OPEN.get(profile, 0)
        if count >= _MAX_PER_PROFILE or not _SLOTS.acquire(blocking=False):
            return False
        _OPEN[profile] = count + 1
        return True


def _release(profile: str) -> None:
    with _OPEN_LOCK:
        remaining = _OPEN[profile] - 1
        if remaining:
            _OPEN[profile] = remaining
        else:
            del _OPEN[profile]
        _SLOTS.release()


def serve(
    sock: socket.socket,
    headers: Message,
    query: str,
    model: gateway.Gateway,
    standing: Callable[[str], Standing],
) -> gateway.Refusal | None:
    """Upgrade an authenticated desktop client; return HTTP refusals before upgrading."""
    if (
        query
        or headers.get_all("Origin")
        or headers.get_all("Transfer-Encoding")
        or headers.get_all("Content-Length", ["0"]) != ["0"]
        or not (token := listen.accept_token(headers))
    ):
        return (
            HTTPStatus.BAD_REQUEST,
            gateway.error("Use the native chat WebSocket.", "invalid_request"),
            (),
        )
    access = gateway.bearer(headers)
    if isinstance(admitted := model.authorize(access, standing), tuple):
        return admitted
    if not _admit(admitted.profile):
        return (
            HTTPStatus.SERVICE_UNAVAILABLE,
            gateway.error("No chat socket is available.", "busy"),
            (),
        )
    try:
        with contextlib.suppress(listen.GoneError, OSError):
            link = listen.Link(sock, token, max_text=gateway.MAX_CALL_BODY + 128, binary=False)
            _loop(link, sock, model, access, standing)
    finally:
        _release(admitted.profile)
    return None


def _loop(
    link: listen.Link,
    sock: socket.socket,
    model: gateway.Gateway,
    access: str,
    standing: Callable[[str], Standing],
) -> None:
    link.send("ready", version=1)
    born = last = time.monotonic()
    previous = 0
    while time.monotonic() < min(last + _IDLE_S, born + _LIFETIME_S):
        for raw in link.receive():
            if time.monotonic() >= min(last + _IDLE_S, born + _LIFETIME_S):
                link.close("expired")
                return
            frame = _request(raw)
            if frame.get("type") == "ping" and len(frame) == 1:
                if isinstance(model.authorize(access, standing), tuple):
                    link.close("sign-in changed")
                    return
                link.send("pong")
                continue
            key, body = frame.get("id"), frame.get("body")
            if (
                frame.get("type") != "generate"
                or type(key) is not int
                or not previous < key <= 2**31 - 1
                or not isinstance(body, dict)
            ):
                link.close("invalid request")
                return
            previous = key
            turn = SocketTurn(link, sock, key, body)
            model.complete_socket(turn, access, standing)
            if not turn.finished:
                turn.incomplete()
            last = time.monotonic()
    link.close("idle")


def _request(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str):
        raise listen.GoneError
    try:
        frame = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise listen.GoneError from exc
    if not isinstance(frame, dict):
        raise listen.GoneError
    return frame


@dataclass(slots=True)
class SocketTurn:
    """Convert one existing gateway completion into correlated JSON frames, not SSE."""

    link: listen.Link
    sock: socket.socket
    key: int
    body: dict[str, Any]
    finished: bool = False
    saw_end: bool = False
    status: int = HTTPStatus.OK
    extra: tuple[tuple[str, str], ...] = ()

    def gone(self) -> bool:
        """Allow the model queue to drop a departed computer before dispatch."""
        try:
            ready, _, _ = select.select([self.sock], [], [], 0)
            return bool(ready) and not self.sock.recv(1, socket.MSG_PEEK)
        except OSError, ValueError:
            return True

    def read_json(self) -> dict[str, Any]:
        """This request's already bounded JSON object."""
        return self.body

    def _send(self, kind: str, **data: object) -> None:
        try:
            self.link.send(kind, id=self.key, **data)
        except listen.GoneError as exc:
            # The existing relay charges an interrupted stream and releases its model turn.
            raise OSError("Chat socket closed.") from exc

    def answer(self, status: int, data: object, extra: tuple[tuple[str, str], ...] = ()) -> None:
        """Send a whole result or an ordinary gateway refusal."""
        self._send("result", status=status, body=data, headers=dict(extra))
        self.finished = True

    def head(
        self,
        status: int,
        extra: tuple[tuple[str, str], ...] = (),
        *,
        length: int | None = None,
        kind: str = "application/json",
    ) -> None:
        """Remember response metadata, or announce that deltas will follow."""
        del length
        self.status, self.extra = status, extra
        if kind == "text/event-stream":
            self._send("start", status=status, headers=dict(extra))

    def write(self, data: bytes) -> None:
        """Send a whole JSON reply without exposing upstream framing."""
        try:
            body = json.loads(data)
        except ValueError, RecursionError:
            self.incomplete()
            return
        self.answer(self.status, body, self.extra)

    def chunk(self, data: bytes) -> None:
        """Send each model event as JSON and remember the upstream final marker.

        Raises:
            OSError: the remote model produced a malformed event.
        """
        if self.saw_end or not data.startswith(b"data:"):
            return
        raw = data.removeprefix(b"data:").strip()
        if raw == b"[DONE]":
            self.saw_end = True
            return
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise OSError("Invalid model event.") from exc
        if not isinstance(event, dict):
            raise OSError("Invalid model event.")
        self._send("delta", event=event)

    def end(self) -> None:
        """Only announce completion after accounting and the upstream final marker."""
        if self.saw_end:
            self._send("done")
            self.finished = True
        else:
            self.incomplete()

    def incomplete(self) -> None:
        """A generation may have started; never advertise it as safe to replay."""
        self._send("interrupted")
        self.finished = True
