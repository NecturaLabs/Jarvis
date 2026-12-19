"""Bound gateway reads and let dispatched sign-in updates finish after a prompt stops."""

from __future__ import annotations

import atexit
import contextvars
import queue
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from jarvis.model import Delta

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from contextlib import AbstractContextManager

_READERS = threading.BoundedSemaphore(32)
_TOOL_READERS = threading.BoundedSemaphore(32)
CLI_ROTATIONS: set[threading.Thread] = set()


@atexit.register
def _finish_rotations() -> None:
    # A cancelled prompt can exit while its replacement sign-in is still being saved.
    deadline = time.monotonic() + 16
    for worker in CLI_ROTATIONS.copy():
        if worker.ident is not None:
            worker.join(max(0, deadline - time.monotonic()))


def wait_for_io[T](
    operation: Callable[[], T],
    cancelled: Callable[[], bool],
    rotations: set[threading.Thread] | None,
    interrupt: Callable[[], None],
) -> T:
    """Release a cancelled caller while allowing dispatched rotations to finish.

    Raises:
        InterruptedError: the call was stopped or all readers are occupied.
    """
    if cancelled() or not _TOOL_READERS.acquire(blocking=False):
        raise InterruptedError
    future: Future[T] = Future()
    done = threading.Event()

    def release() -> None:
        if rotations is not None:
            rotations.discard(worker)
        _TOOL_READERS.release()
        done.set()

    def read() -> None:
        try:
            future.set_result(operation())
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - pass reader errors to the caller
            future.set_exception(exc)
        finally:
            release()

    worker = threading.Thread(
        target=read, daemon=True, name="jarvis-tool-http", context=contextvars.Context()
    )
    if rotations is not None:
        rotations.add(worker)
    try:
        worker.start()
    except RuntimeError as exc:
        release()
        raise InterruptedError from exc
    while not done.wait(0.01):
        if cancelled():
            interrupt()
            raise InterruptedError
    return future.result()


@contextmanager
def reading_response(connect_errors: tuple[type[Exception], ...]) -> Generator[None]:
    """Classify errors after headers as response failures, even for buffering transports.

    Raises:
        OSError: the response was interrupted.
    """
    try:
        yield
    except connect_errors:
        raise OSError("Response interrupted.") from None


class Reconnect:
    """Budget two short connection retries within the original generation deadline."""

    def __init__(self, deadline: float, phase: Callable[[str], None]) -> None:
        """Share a deadline across connection attempts."""
        self.deadline = deadline
        self.phase = phase
        self.attempt = 0

    def wait(self, delay: int | None, cancel: Callable[[], None]) -> bool:
        """Wait only when the failed attempt is known not to have started."""
        pauses = (0.35, 1.0)
        max_delay = 10
        if delay is None or self.attempt >= len(pauses) or delay > max_delay:
            return False
        resume = time.monotonic() + max(delay, pauses[self.attempt])
        if resume >= self.deadline:
            return False
        self.attempt += 1
        self.phase(f"Retrying Jarvis request ({self.attempt}/{len(pauses)})")
        while (left := resume - time.monotonic()) > 0:
            cancel()
            time.sleep(min(left, 0.1))
        return True


@dataclass(slots=True)
class StreamState:
    """Assemble streaming deltas, keeping callbacks on the caller thread."""

    deadline: float
    on_delta: Callable[[Delta], None]
    check: Callable[[], None]
    content: str = ""
    thinking: str = ""
    calls: dict[int, dict[str, Any]] = field(default_factory=dict)
    finish_reason: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, Any] = field(default_factory=dict)

    def deliver(self, delta: Delta) -> None:
        """Check the deadline before publishing a delta."""
        self.check()
        self.on_delta(delta)

    def _feed_tool_calls(self, tcalls: list[object]) -> None:
        for piece in tcalls:
            if not isinstance(piece, dict):
                continue
            idx = int(piece.get("index", 0))
            slot = self.calls.setdefault(
                idx,
                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
            )
            if isinstance(piece.get("id"), str) and piece["id"]:
                slot["id"] = piece["id"]
            fn = piece.get("function")
            if not isinstance(fn, dict):
                continue
            name = fn.get("name") if isinstance(fn.get("name"), str) else ""
            args = fn.get("arguments") if isinstance(fn.get("arguments"), str) else ""
            if name:
                slot["function"]["name"] += name
            if args:
                slot["function"]["arguments"] += args
            self.deliver(Delta(call=idx, name=name, arguments=args))

    def feed(self, event: dict[str, Any]) -> None:
        """Add one upstream model event."""
        if isinstance(event.get("usage"), dict):
            self.usage = event["usage"]
        if isinstance(event.get("timings"), dict):
            self.timings = event["timings"]
        choices = event.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return
        choice = choices[0]
        if isinstance(choice.get("finish_reason"), str):
            self.finish_reason = choice["finish_reason"]
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return
        thought = delta.get("reasoning_content")
        if isinstance(thought, str) and thought:
            self.thinking += thought
            self.deliver(Delta(thinking=True, thought=len(thought)))
        text = delta.get("content")
        if isinstance(text, str) and text:
            self.content += text
            self.deliver(Delta(text=text))
        tcalls = delta.get("tool_calls")
        if isinstance(tcalls, list):
            self._feed_tool_calls(tcalls)

    def message(self) -> dict[str, Any]:
        """Return the message whose deltas have arrived."""
        out: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.thinking:
            out["reasoning_content"] = self.thinking
        if self.calls:
            out["tool_calls"] = [self.calls[i] for i in sorted(self.calls)]
        if self.finish_reason:
            out["finish_reason"] = self.finish_reason
        if self.usage:
            out["usage"] = self.usage
        if self.timings:
            out["timings"] = self.timings
        return out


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
        cancel_open: Callable[[], None] | None = None,
    ) -> None:
        """Only the reader can outlive the deadline. Keep its queue bounded."""
        self.open_response = open_response
        self.remaining = remaining
        self.interrupt = interrupt
        self._cancel_open = cancel_open
        self._done = threading.Event()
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
            self._done.set()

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

    def finish(self) -> None:
        """Let a finished socket response release its lease before the next model step."""
        self._done.wait(min(self.remaining(), 0.05))

    def close(self) -> None:
        """Tell the producer to stop and interrupt pending reads."""
        self.stopped.set()
        if self.active is not None:
            self.interrupt(self.active)
        elif self._cancel_open is not None:
            self._cancel_open()
