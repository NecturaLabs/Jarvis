"""Follows the announcements of a running service, as the Omarchy panel does, for the tests."""

import contextlib
import json
import socket
from typing import TYPE_CHECKING, Any

from jarvis import paths
from jarvis.jsonutil import obj
from jarvis_host.announce import Announcement
from jarvis_host.control import SUBSCRIBE, socket_path

if TYPE_CHECKING:
    from pathlib import Path

MAX_STREAM_LINE = 64 * 1024  # bytes of one line, as the panel reads it


def _item(value: object) -> Announcement | None:
    found = obj(value)
    if set(found) != {"id", "at", "kind", "text"}:
        return None
    return Announcement(found["id"], found["at"], found["kind"], found["text"])


class Feed:
    """A subscription to the running Jarvis's announcements: iterate it, and `close` it."""

    def __init__(self, conn: socket.socket, pending: bytes) -> None:
        """Read announcements from `conn`, which already read `pending` past its first line."""
        super().__init__()
        self._conn = conn
        self._buffer = pending
        self.dropped = 0  # announcements the service dropped for being read too slowly

    def __iter__(self) -> Feed:
        """Iterate over the announcements as they come."""
        return self

    def __next__(self) -> Announcement:
        """Return the next announcement, waiting for it.

        Raises:
            StopIteration: the service ended the stream, or this was closed.
        """
        while True:
            line = self._line()
            if line is None:
                raise StopIteration
            found = _json_object(line)
            if isinstance(found.get("dropped"), int):
                self.dropped += found["dropped"]
                continue
            item = _item(found.get("announcement"))
            if item is not None:
                return item

    def _line(self) -> bytes | None:
        while b"\n" not in self._buffer:
            if len(self._buffer) > MAX_STREAM_LINE:
                return None  # not what the service writes
            try:
                chunk = self._conn.recv(4096)
            except OSError:
                return None
            if not chunk:
                return None
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line

    def close(self) -> None:
        """Close the connection; a read waiting on it ends."""
        with contextlib.suppress(OSError):
            self._conn.shutdown(socket.SHUT_RDWR)
        self._conn.close()


def _json_object(line: bytes) -> dict[str, Any]:
    try:
        return obj(json.loads(line))
    except ValueError:
        return {}


def _subscribed(conn: socket.socket, request: dict[str, object]) -> bytes | None:
    """Ask for the stream; return what followed the answer's line, or None if it was refused."""
    conn.sendall(json.dumps(request).encode() + b"\n")
    data = b""
    while b"\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    first, _, rest = data.partition(b"\n")
    return rest if _json_object(first).get("subscribed") is True else None


def subscribe(
    path: Path | None = None, *, after: int | None = None, timeout: float = 10.0
) -> Feed | None:
    """Follow the running Jarvis's announcements; None when none runs or it refuses.

    With `after`, the announcements it remembers above that number come first.
    """
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(timeout)
    request: dict[str, object] = {"command": SUBSCRIBE, "profile": paths.profile()}
    if after is not None:
        request["after"] = after
    try:
        conn.connect(str(path or socket_path()))
        rest = _subscribed(conn, request)
    except OSError:
        rest = None
    if rest is None:
        conn.close()
        return None
    conn.settimeout(None)  # waits for the next announcement for as long as it takes
    return Feed(conn, rest)
