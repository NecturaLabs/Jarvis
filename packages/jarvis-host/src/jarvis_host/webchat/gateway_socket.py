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
import zlib
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from jarvis import contract
from jarvis_host.webchat import gateway, listen

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from email.message import Message

    from jarvis_host.webchat.device_api import Standing

ROUTE = "/gateway/v1/chat/ws"
_LIMITS = contract.LIMITS["chat_socket"]
_CAPABILITIES = frozenset(_LIMITS["capabilities"])
_MAX_CAPS_HEADER = _LIMITS["capabilities_characters"]
_IDLE_S = _LIMITS["idle_s"]
_LIFETIME_S = _LIMITS["life_s"]
_MAX_FRAME = gateway.MAX_CALL_BODY + _LIMITS["around_a_call"]
MAX_SOCKETS = _LIMITS["in_all"]
_SLOTS = threading.BoundedSemaphore(MAX_SOCKETS)
_MAX_PER_PROFILE = _LIMITS["an_account"]
_OPEN: dict[str, int] = {}
_OPEN_LOCK = threading.Lock()


def _negotiated_caps(headers: Message) -> tuple[str, ...]:
    raw = headers.get("X-Jarvis-Capabilities", "")
    if not raw or len(raw) > _MAX_CAPS_HEADER:
        return ()
    wanted = {part.strip().lower() for part in raw.split(",") if part.strip()}
    return tuple(sorted(wanted & _CAPABILITIES))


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


@dataclass(frozen=True, slots=True)
class _Session:
    link: listen.Link
    sock: socket.socket
    model: gateway.Gateway
    access: str
    standing: Callable[[str], Standing]
    caps: tuple[str, ...] = ()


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
            gateway.error(gateway.TEXTS["no_socket"], "busy"),
            (),
        )
    caps = _negotiated_caps(headers)
    allow_zlib = "zlib" in caps
    try:
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with contextlib.suppress(listen.GoneError, OSError):
            link = listen.Link(
                sock,
                token,
                max_text=_MAX_FRAME,
                binary=allow_zlib,
                max_binary=_MAX_FRAME if allow_zlib else 0,
            )
            _loop(_Session(link, sock, model, access, standing, caps))
    finally:
        _release(admitted.profile)
    return None


def _is_late_cancel(frame: dict[str, Any], previous: int, *, allow_cancel: bool) -> bool:
    cid = frame.get("id")
    return (
        allow_cancel and frame.get("type") == "cancel" and type(cid) is int and 0 < cid <= previous
    )


def _valid_generate(frame: dict[str, Any], previous: int) -> tuple[int, dict[str, Any]] | None:
    key, body = frame.get("id"), frame.get("body")
    if (
        frame.get("type") != "generate"
        or type(key) is not int
        or not previous < key <= contract.LIMITS["model_call"]["last_id"]
        or not isinstance(body, dict)
    ):
        return None
    return key, body


def _send_ready(session: _Session) -> None:
    if session.caps:
        session.link.send("ready", version=1, capabilities=list(session.caps))
    else:
        session.link.send("ready", version=1)


def _loop(session: _Session) -> None:
    _send_ready(session)
    link = session.link
    allow_cancel, allow_zlib = "cancel" in session.caps, "zlib" in session.caps
    born = last = time.monotonic()
    previous = 0
    while time.monotonic() < min(last + _IDLE_S, born + _LIFETIME_S):
        for raw in link.receive():
            if time.monotonic() >= min(last + _IDLE_S, born + _LIFETIME_S):
                link.close("expired")
                return
            frame = _request(raw, allow_zlib=allow_zlib)
            if frame.get("type") == "ping" and len(frame) == 1:
                if isinstance(session.model.authorize(session.access, session.standing), tuple):
                    link.close("sign-in changed")
                    return
                link.send("pong")
                continue
            if _is_late_cancel(frame, previous, allow_cancel=allow_cancel):
                continue
            parsed = _valid_generate(frame, previous)
            if parsed is None:
                link.close("invalid request")
                return
            previous, body = parsed
            turn = SocketTurn(link, session.sock, previous, body, allow_cancel=allow_cancel)
            session.model.complete_socket(turn, session.access, session.standing)
            if turn.disconnected:
                return
            if not turn.finished:
                turn.incomplete()
            last = time.monotonic()
    link.close("idle")


def _request(raw: object, *, allow_zlib: bool = False) -> dict[str, Any]:
    if isinstance(raw, bytes):
        if not allow_zlib:
            raise listen.GoneError
        decomp = zlib.decompressobj()
        try:
            decoded = decomp.decompress(raw, _MAX_FRAME + 1)
            decoded += decomp.flush()
        except zlib.error as exc:
            raise listen.GoneError from exc
        if not decomp.eof or decomp.unconsumed_tail or len(decoded) > _MAX_FRAME:
            raise listen.GoneError
        try:
            raw = decoded.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise listen.GoneError from exc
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
    allow_cancel: bool = False
    finished: bool = False
    saw_end: bool = False
    cancelled: bool = False
    disconnected: bool = False
    _watching: bool = False
    status: int = HTTPStatus.OK
    extra: tuple[tuple[str, str], ...] = ()

    @contextlib.contextmanager
    def watch_cancel(self, on_cancel: Callable[[], None]) -> Generator[None]:
        """Watch the client socket during an upstream stream and abort Strata on in-band cancel."""
        if not self.allow_cancel:
            yield
            return
        try:
            wake_r, wake_w = socket.socketpair()
        except OSError:
            yield
            return
        stop = threading.Event()
        self._watching = True

        def _watch() -> None:
            while not stop.is_set():
                try:
                    ready, _, _ = select.select([self.sock, wake_r], [], [])
                except OSError, ValueError:
                    return
                if wake_r in ready or stop.is_set():
                    return
                if self.sock in ready and self._poll_cancel():
                    on_cancel()
                    return

        thread = threading.Thread(target=_watch, daemon=True, name="jarvis-ws-cancel")
        thread.start()
        try:
            yield
        finally:
            stop.set()
            with contextlib.suppress(OSError):
                wake_w.send(b"x")
            thread.join(timeout=1.0)
            self._watching = False
            with contextlib.suppress(OSError):
                wake_r.close()
            with contextlib.suppress(OSError):
                wake_w.close()

    def _poll_cancel(self) -> bool:
        try:
            pieces = self.link.receive_nowait()
        except listen.GoneError:
            self.disconnected = True
            return True
        for piece in pieces:
            try:
                frame = _request(piece, allow_zlib=False)
            except listen.GoneError:
                self.disconnected = True
                return True
            if frame.get("type") == "cancel" and frame.get("id") == self.key:
                self.cancelled = True
                return True
        return False

    def gone(self) -> bool:
        """Allow the model queue or stream to stop on disconnect or in-band cancel."""
        if self.cancelled or self.disconnected:
            return True
        if self._watching or self.finished:  # what comes after the last word is the next call
            return False
        try:
            ready, _, _ = select.select([self.sock], [], [], 0)
        except OSError, ValueError:
            self.disconnected = True
            return True
        if not ready:
            return False
        if self.allow_cancel:
            return self._poll_cancel()
        try:
            closed = not self.sock.recv(1, socket.MSG_PEEK)
        except OSError, ValueError:
            closed = True
        self.disconnected = closed
        return closed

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

    def send_delta_raw(self, raw_json: str) -> None:
        """Send an already-validated JSON event object without re-parsing or re-encoding.

        Raises:
            OSError: the client cancelled or closed the chat socket.
        """
        if self.allow_cancel and self.gone():
            raise OSError("Chat request cancelled.")
        if self.saw_end:
            return
        try:
            self.link.send_raw_text(f'{{"type":"delta","id":{self.key},"event":{raw_json}}}')
        except listen.GoneError as exc:
            raise OSError("Chat socket closed.") from exc

    def mark_done(self) -> None:
        """Record the upstream `[DONE]` marker."""
        self.saw_end = True

    def chunk(self, data: bytes) -> None:
        """Send each model event as JSON and remember the upstream final marker.

        Raises:
            OSError: the remote model produced a malformed event or the client cancelled.
        """
        if self.allow_cancel and self.gone():
            raise OSError("Chat request cancelled.")
        if self.saw_end or not data.startswith(b"data:"):
            return
        raw = data.removeprefix(b"data:").strip()
        if raw == b"[DONE]":
            self.saw_end = True
            return
        try:
            text = raw.decode("utf-8")
            event = json.loads(text)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise OSError("Invalid model event.") from exc
        if not isinstance(event, dict):
            raise OSError("Invalid model event.")
        self.send_delta_raw(text)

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
