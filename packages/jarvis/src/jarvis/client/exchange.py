"""Wait for headers and body chunks under one deadline. Never dispatch tools or invoke callbacks."""

from __future__ import annotations

import contextvars
import queue
import threading
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager

_READERS = threading.BoundedSemaphore(32)


class Body(Protocol):
    """A response whose bytes can be consumed in order."""

    def iter_bytes(self) -> Iterator[bytes]:
        """Yield decoded response data."""
        ...


class Exchange[T: Body]:
    """Bound the wait for one response, including an unfinished line or stalled headers."""

    def __init__(
        self,
        open_response: Callable[[], AbstractContextManager[T]],
        remaining: Callable[[], float],
        interrupt: Callable[[T], None],
    ) -> None:
        """Only the reader can outlive the deadline. Keep its queue bounded."""
        self.open_response = open_response
        self.remaining = remaining
        self.interrupt = interrupt
        self.stopped = threading.Event()
        self.items = queue.Queue[T | bytes | Exception | None](maxsize=8)
        self.active: T | None = None

    def _send(self, item: T | bytes | Exception | None) -> None:
        while not self.stopped.is_set():
            try:
                self.items.put(item, timeout=0.05)
            except queue.Full:
                continue
            return

    def _read(self) -> None:
        try:
            if not self.stopped.is_set():
                with self.open_response() as response:
                    self._forward(response)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - propagate reader errors to the caller
            self._send(exc)
        finally:
            _READERS.release()

    def _forward(self, response: T) -> None:
        self.active = response
        self._send(response)
        for chunk in response.iter_bytes():
            if self.stopped.is_set():
                return
            self._send(chunk)
        self._send(None)

    def _next(self) -> T | bytes | None:
        while True:
            try:
                item = self.items.get(timeout=min(0.05, self.remaining()))
            except queue.Empty:
                continue
            self.remaining()
            if isinstance(item, Exception):
                raise item
            return item

    def body(self) -> Iterator[bytes]:
        """Yield bytes on the caller thread, checking the deadline even while idle."""
        while isinstance(chunk := self._next(), bytes):
            yield chunk

    def __enter__(self) -> T:
        """Start the reader and return the response headers.

        Raises:
            RuntimeError: the operating system could not start the reader.
            OSError: no available reader or missing response headers.
        """
        self.remaining()
        if not _READERS.acquire(blocking=False):
            raise OSError("No available gateway reader.")
        try:
            threading.Thread(
                target=self._read,
                daemon=True,
                name="jarvis-generation",
                context=contextvars.Context(),
            ).start()
        except RuntimeError:
            _READERS.release()
            raise
        try:
            response = self._next()
        except BaseException:
            self.close()
            raise
        if response is None or isinstance(response, bytes):
            self.close()
            raise OSError("Missing gateway response.")
        return response

    def __exit__(self, *_exc: object) -> None:
        """Stop consuming any remaining data."""
        self.close()

    def close(self) -> None:
        """Tell the producer to stop and interrupt pending reads."""
        self.stopped.set()
        if self.active is not None:
            self.interrupt(self.active)
