"""The words between the speech process and those who use it: JSON lines, each with raw sound.

A message is one line of JSON, at most `MAX_LINE` bytes. When it has `"bytes": N`, N raw bytes
follow it: 16-bit mono samples, or 32-bit floats where the message says so. A connection opens with
one `hello` each way, which carries the version. Then it does one request at a time, each with an
`id` that every message about it repeats. ADR 0069 lists the messages.

The socket never blocks: every wait is a `poll` with its own limit, so one thread can read while
another writes, and an idle connection uses no processor time.
"""

import contextlib
import json
import math
import select
import socket
import threading
import time
from typing import TYPE_CHECKING, Final, cast

from jarvis import contract
from jarvis.paths import runtime_dir

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

NAME: Final = "jarvis-speech"
VERSION: Final = 1
MAX_LINE: Final = 128 * 1024  # bytes of one message's line
MAX_BYTES: Final = 1024 * 1024  # raw bytes after one line; longer sound comes in several
MAX_SOUND: Final = 10 * 1024 * 1024  # raw bytes of one request, over the longest recording
MAX_REPLY: Final = 256 * 1024 * 1024  # raw bytes one request may answer with
MAX_TEXT: Final = 20_000  # characters one request may have spoken
MAX_WRITTEN: Final = 1024 * 1024  # bytes of a text to read aloud, far past what is spoken of it
MAX_NAMES: Final[int] = contract.LIMITS["names_heard"]["names"]  # whose sounds one request asks
NAME_CHARS: Final[int] = contract.LIMITS["names_heard"]["characters"]  # of each of them
SOUND_CHARS: Final[int] = contract.LIMITS["names_heard"]["sounds"]  # told of each: no name has more
HELLO_S: Final = 2.0  # how long a new connection has to say hello
WRITE_S: Final = 10.0  # how long the other side may leave a message unread
BEAT_S: Final = 5.0  # while it works on a request, the speech process says so this often
SILENT_S: Final = 20.0  # who owes the next message of a request and is silent this long is stuck
SECOND: Final[int] = contract.LIMITS["audio"]["rate_hz"] * 2  # bytes of a second heard
_READ = 256 * 1024

type Message = dict[str, object]


class WireError(OSError):
    """The other side cannot be talked with any more."""


class ClosedError(WireError):
    """The other side is gone."""


class GarbledError(WireError):
    """What arrived is not a message, or is over a limit."""


def socket_path() -> Path:
    """Return the speech process's socket."""
    return runtime_dir() / "speech.sock"


def text_of(message: Mapping[str, object], key: str, default: str = "") -> str:
    """Return a text field of a message; anything else there is garbled.

    Raises:
        GarbledError: the field holds something else.
    """
    value = message.get(key, default)
    if not isinstance(value, str):
        raise GarbledError(key)
    return value


def number_of(
    message: Mapping[str, object],
    key: str,
    default: float = 0.0,
    *,
    least: float = -math.inf,
    most: float = math.inf,
) -> float:
    """Return a number field of a message; anything else, or out of its range, is garbled.

    Raises:
        GarbledError: the field holds something else.
    """
    value = message.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise GarbledError(key)
    try:
        number = float(value)
    except OverflowError as exc:
        raise GarbledError(key) from exc
    if not (math.isfinite(number) and least <= number <= most):  # nor is NaN a number
        raise GarbledError(key)
    return number


class Wire:
    """One end of a connection: whole messages out and in.

    One thread may receive while others send. A receive that runs out of time keeps what came of
    a message, and the next one goes on from there.
    """

    def __init__(self, sock: socket.socket, patience_s: float = WRITE_S) -> None:
        """Talk over `sock`, which this closes. A message may stay unread for `patience_s`."""
        super().__init__()
        sock.settimeout(0)
        self._sock = sock
        self._patience_s = patience_s
        self._sending = threading.Lock()
        self._came = bytearray()
        self._head: Message | None = None  # a message whose sound has not all come
        self._sound = bytearray()
        self._filled = 0

    def send(self, message: Mapping[str, object], sound: bytes | memoryview = b"") -> None:
        """Send one message, with its raw sound.

        The other side gone, or leaving it unread too long, is a `ClosedError`.

        Raises:
            ValueError: the message or its sound is over a limit.
        """
        if sound:
            message = {**message, "bytes": len(sound)}
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        if len(line) > MAX_LINE or len(sound) > MAX_BYTES:
            msg = "a message to or from the speech process is too long"
            raise ValueError(msg)
        with self._sending:
            for part in (line, sound) if sound else (line,):
                self._write(memoryview(part))

    def _write(self, left: memoryview) -> None:
        while left:
            try:
                left = left[self._sock.send(left) :]
            except BlockingIOError:
                if not self._ready(select.POLLOUT, self._patience_s):
                    raise ClosedError from None
            except OSError as exc:
                raise ClosedError from exc

    def receive(self, timeout: float | None = None) -> tuple[Message, bytes]:
        """Return the next message and its sound; `timeout` None waits for as long as it takes.

        Raises:
            TimeoutError: no whole message came in time.
        """
        ends = None if timeout is None else time.monotonic() + timeout
        while (message := self._next()) is None:
            left = None if ends is None else max(0.0, ends - time.monotonic())
            if not self._read() and not self._ready(select.POLLIN, left):
                raise TimeoutError
        return message

    def _next(self) -> tuple[Message, bytes] | None:
        """Return a message that has come whole.

        Raises:
            GarbledError: what came is not one.
        """
        if self._head is None:
            end = self._came.find(b"\n")
            if end < 0:
                if len(self._came) >= MAX_LINE:
                    raise GarbledError
                return None
            if end >= MAX_LINE:
                raise GarbledError
            self._head = _parsed(bytes(self._came[:end]))
            del self._came[: end + 1]
            self._sound = bytearray(_size(self._head))
            self._filled = min(len(self._sound), len(self._came))
            self._sound[: self._filled] = self._came[: self._filled]
            del self._came[: self._filled]
        if self._filled < len(self._sound):
            return None
        head, sound = self._head, bytes(self._sound)
        self._head, self._sound, self._filled = None, bytearray(), 0
        return head, sound

    def _read(self) -> bool:
        """Take what has arrived; False when nothing has.

        Raises:
            ClosedError: the other side is gone.
        """
        filling = self._head is not None
        came = bytearray(0 if filling else _READ)
        room = memoryview(self._sound)[self._filled :] if filling else memoryview(came)
        try:
            count = self._sock.recv_into(room)
        except BlockingIOError:
            return False
        except OSError as exc:
            raise ClosedError from exc
        if filling:
            self._filled += count
        else:
            self._came += room[:count]
        if not count:
            raise ClosedError
        return True

    def _ready(self, event: int, timeout: float | None) -> bool:
        waiting = select.poll()
        try:
            waiting.register(self._sock, event)
            return bool(waiting.poll(None if timeout is None else timeout * 1000))
        except (OSError, ValueError) as exc:  # ValueError: closed meanwhile
            raise ClosedError from exc

    def quiet(self) -> bool:
        """Whether the other side is still there and has said nothing: a kept connection's state."""
        try:
            return not self._came and self._head is None and not self._ready(select.POLLIN, 0)
        except ClosedError:
            return False

    def close(self) -> None:
        """End the connection; whoever waits on it gets `ClosedError`."""
        with contextlib.suppress(OSError):  # the other side closed it first
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()


def _parsed(line: bytes) -> Message:
    try:
        message: object = json.loads(line)
    except (ValueError, RecursionError) as exc:
        raise GarbledError from exc
    if not isinstance(message, dict):
        raise GarbledError
    return cast("Message", message)


def _size(message: Message) -> int:
    size = message.get("bytes", 0)
    if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= MAX_BYTES:
        raise GarbledError
    return size
