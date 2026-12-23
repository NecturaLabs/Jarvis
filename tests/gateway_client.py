"""A signed-in computer, for tests of the server's gateway: plain HTTP calls and one WebSocket.

It holds nothing of the real client: no retry, no fallback, no refresh. What the server answers is
what a test sees.
"""

import contextlib
import json
import socket
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit

import httpx
import pytest
from wsproto import ConnectionType, WSConnection
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Event,
    Ping,
    RejectConnection,
    Request,
    TextMessage,
)
from wsproto.frame_protocol import CloseReason

if TYPE_CHECKING:
    from collections.abc import Mapping

# The wire contract, written out: a route or header renamed on the server alone fails here.
CHAT = "/gateway/v1/chat/ws"
CAPABILITIES = "X-Jarvis-Capabilities"
WAIT_S = 5.0
ACCEPTED = 101
# What a close without a close frame is called: the connection itself ended.
DROPPED = CloseReason.ABNORMAL_CLOSURE
_LAST_FRAMES = frozenset({"result", "done", "interrupted"})


class WebSocket:
    """The client's end of one WebSocket; `status` says whether the server took the upgrade."""

    def __init__(
        self, origin: str, path: str, headers: Mapping[str, str], *, timeout_s: float = WAIT_S
    ) -> None:
        """Ask `origin` to upgrade `path`, and wait at most `timeout_s` for its answer."""
        address = urlsplit(origin)
        self._events: deque[Event] = deque()
        self._text = ""
        self._ws = WSConnection(ConnectionType.CLIENT)
        self._sock = socket.create_connection(
            (address.hostname or "", address.port or 80), timeout=WAIT_S
        )
        asked = [(name.encode(), value.encode()) for name, value in headers.items()]
        try:
            self.send(Request(host=address.netloc, target=path, extra_headers=asked))
            answer = self.next(timeout_s=timeout_s)
            if not isinstance(answer, AcceptConnection | RejectConnection):
                pytest.fail(f"The upgrade was answered with {answer}.")
        except BaseException:
            self._sock.close()
            raise
        self.status = answer.status_code if isinstance(answer, RejectConnection) else ACCEPTED

    def send(self, event: Event) -> None:
        """Send one WebSocket event as it is."""
        self._sock.sendall(self._ws.send(event))

    def raw(self, data: bytes) -> None:
        """Send bytes as they are, which need not be a frame."""
        self._sock.sendall(data)

    def send_text(self, text: str) -> None:
        """Send a text message, which need not be JSON."""
        self.send(TextMessage(data=text))

    def send_json(self, message: object) -> None:
        """Send one JSON text message."""
        self.send_text(json.dumps(message))

    def send_bytes(self, data: bytes, *, last: bool = True) -> None:
        """Send a binary message, or with `last` off a part of one."""
        self.send(BytesMessage(data=data, message_finished=last))

    def next(self, *, timeout_s: float = WAIT_S) -> Event:
        """Return the next event.

        Raises:
            TimeoutError: none came within `timeout_s`.
        """
        end = time.monotonic() + timeout_s
        while not self._events:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError("The server sent nothing.")
            self._sock.settimeout(left)
            try:
                data = self._sock.recv(65_536)
            finally:
                self._sock.settimeout(WAIT_S)
            self._ws.receive_data(data or None)
            self._events.extend(self._ws.events())
        return self._events.popleft()

    def receive(self, *, timeout_s: float = WAIT_S) -> dict[str, Any]:
        """Return the next message, which must be a JSON object."""
        while True:
            event = self.next(timeout_s=timeout_s)
            if isinstance(event, Ping):
                self.send(event.response())
                continue
            if not isinstance(event, TextMessage):
                pytest.fail(f"Expected a message, not {event}.")
            self._text += event.data
            if event.message_finished:
                message, self._text = json.loads(self._text), ""
                if not isinstance(message, dict):
                    pytest.fail(f"Expected a JSON object, not {message!r}.")
                return message

    def closed(self) -> CloseConnection:
        """Return how the server ended the connection, which must be the next thing it did."""
        event = self.next()
        if not isinstance(event, CloseConnection):
            pytest.fail(f"Expected the connection to end, not {event}.")
        return event

    def abort(self) -> None:
        """Drop the connection without a word, as a computer that lost its network does."""
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()

    def close(self) -> None:
        """Say goodbye when the connection is still open, and release the socket."""
        with contextlib.suppress(OSError):
            if self.status == ACCEPTED and self._ws.state.name == "OPEN":
                self.send(CloseConnection(CloseReason.NORMAL_CLOSURE))
        self._sock.close()

    def __enter__(self) -> Self:
        """Use the connection for a block."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Release the connection."""
        self.close()


@dataclass(frozen=True)
class Computer:
    """A computer and its access token ("" for one that is not signed in)."""

    origin: str
    access: str

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.access}"} if self.access else {}

    def http(self) -> httpx.Client:
        """Return a client whose every call carries the access token."""
        return httpx.Client(base_url=self.origin, trust_env=False, headers=self._headers())

    def socket(self, path: str, *, timeout_s: float = WAIT_S) -> WebSocket:
        """Open the WebSocket at `path`."""
        return WebSocket(self.origin, path, self._headers(), timeout_s=timeout_s)

    def chat(self, caps: str = "", *, timeout_s: float = WAIT_S) -> WebSocket:
        """Open the chat socket, asking for the capabilities `caps`."""
        headers = self._headers() | ({CAPABILITIES: caps} if caps else {})
        return WebSocket(self.origin, CHAT, headers, timeout_s=timeout_s)


def generate(key: int, content: str = "Hello", *, stream: bool = False) -> dict[str, Any]:
    """Return the frame that asks for model turn `key`."""
    body = {"messages": [{"role": "user", "content": content}], "stream": stream}
    return {"type": "generate", "id": key, "body": body}


def finish_turn(ws: WebSocket, key: int) -> list[dict[str, Any]]:
    """Return the frames left of turn `key`, its last one included."""
    frames: list[dict[str, Any]] = []
    while not frames or frames[-1]["type"] not in _LAST_FRAMES:
        frame = ws.receive()
        if frame.get("id") != key:
            pytest.fail(f"Expected a frame of turn {key}, not {frame}.")
        frames.append(frame)
    return frames


def run_turn(
    ws: WebSocket, key: int, content: str = "Hello", *, stream: bool = False
) -> list[dict[str, Any]]:
    """Ask for model turn `key` and return every frame of its answer."""
    ws.send_json(generate(key, content, stream=stream))
    return finish_turn(ws, key)


def said(frames: list[dict[str, Any]]) -> str:
    """Return the words of a turn that ended well, whole or streamed."""
    kinds = [frame["type"] for frame in frames]
    if kinds == ["result"] and frames[0]["status"] == httpx.codes.OK:
        return frames[0]["body"]["choices"][0]["message"]["content"]
    deltas = frames[1:-1]
    if (
        kinds != ["start", *["delta"] * len(deltas), "done"]
        or frames[0]["status"] != httpx.codes.OK
    ):
        pytest.fail(f"Expected a finished turn, not {frames}.")
    choices = [choice for frame in deltas for choice in frame["event"]["choices"]]
    return "".join(choice["delta"]["content"] for choice in choices)
