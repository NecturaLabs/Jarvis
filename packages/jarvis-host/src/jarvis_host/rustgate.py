"""The gate in Rust when it decides (`[tools] gate = "rust"`, ADR 0086).

`jarvis-tools` is asked about one call at a time, in a program of its own, by the thread that is to
make the call. Whatever goes wrong refuses that call and ends the program: no answer in time, an
answer that is none, a program that is gone. The next call starts another. A program that ended
while nothing was asked is replaced before the next question.
"""

from __future__ import annotations

import functools
import json
import logging
import select
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final

from jarvis import gatewire, logfiles
from jarvis.audit import AuditLog
from jarvis.callgate import CallGate
from jarvis.logline import event
from jarvis.operations import Operation, OperationStoppedError, Request, Result
from jarvis.ratelimit import ActionRate
from jarvis_host import hostprogram, toolprogram
from jarvis_host.hostprogram import hang_up

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config_tools import ToolsConfig

LOG = logging.getLogger(__name__)
NAME: Final = "gate"  # the call that `host-rs/tools` answers with `jarvis-gate`
WITHIN_S: Final = 5.0  # for an answer, the start of the program included
LOOK_S: Final = 0.05  # how often a call looks whether its request was stopped
# As in host-rs/tools/src/lib.rs, which reads no longer line: a million characters that a request
# keeps of what it read, each twice and with six bytes in JSON, and what is asked about them.
LONGEST_LINE: Final = 16 * 1024 * 1024
LONGEST_ANSWER: Final = 64 * 1024
_ENDED: Final = select.POLLIN | select.POLLHUP | select.POLLERR | select.POLLNVAL


class NoAnswerError(Exception):
    """The program said something that is no answer to what it was asked."""


class _Wait:
    """How long a call waits still, and whether anybody wants its answer."""

    def __init__(self, stopped: Callable[[], bool], within: float) -> None:
        super().__init__()
        now = time.monotonic()
        self._stopped = stopped
        self._until, self._look_at = now + within, now + LOOK_S

    def next(self) -> float:
        """Return how long to wait before this is asked again.

        Raises:
            OperationStoppedError: the request was stopped.
            TimeoutError: the time is over.
        """
        now = time.monotonic()
        if now >= self._look_at:
            if self._stopped():
                raise OperationStoppedError
            looked = time.monotonic()
            self._until += looked - now  # it may have waited for what the user is saying
            self._look_at = (now := looked) + LOOK_S
        if now >= self._until:
            raise TimeoutError
        return min(self._until, self._look_at) - now


@dataclass(frozen=True, slots=True)
class _Running:
    """The program as it was started once."""

    process: hostprogram.Process
    link: socket.socket
    _asked: list[int] = field(default_factory=lambda: [0])

    def has_ended(self) -> bool:
        """Whether it is gone or speaks unasked, while nothing is asked."""
        return bool(_poll(self.link, _ENDED).poll(0))

    def ask(self, asked: bytes, wait: _Wait) -> object:
        """Return what the program says of a call (`_told`); after any failure it is of no use.

        Raises:
            ConnectionResetError: it is gone.
            NoAnswerError: what it said is no answer.
        """
        self._asked[0] += 1
        ident = str(self._asked[0])
        rest, said = memoryview(b'{"id": "%s", %b}\n' % (ident.encode(), asked)), bytearray()
        both = _poll(self.link, select.POLLIN | select.POLLOUT)
        answers = _poll(self.link, select.POLLIN)
        while not said.endswith(b"\n"):
            found = (both if rest else answers).poll(max(1.0, wait.next() * 1000))
            if not found:
                continue
            if found[0][1] == select.POLLOUT:
                rest = rest[self.link.send(rest) :]
                continue
            more = self.link.recv(LONGEST_ANSWER)
            if not more:
                raise ConnectionResetError
            said += more
            if rest or len(said) > LONGEST_ANSWER:
                raise NoAnswerError
        return _answer(bytes(said), ident)

    def drop(self) -> None:
        """End the program, whatever it does: it has nothing to save."""
        hang_up(self.link)
        self.process.kill()
        threading.Thread(target=self.process.wait, name=NAME, daemon=True).start()


def _poll(link: socket.socket, events: int) -> select.poll:
    poll = select.poll()
    poll.register(link, events)
    return poll


def _told(asked: dict[str, Any]) -> bytes:
    """Return the question as the fields of a line, but for its number.

    Raises:
        UnsendableError: it is longer than any line that the program reads, or JSON has no such
            number or character.
    """
    said = {
        "type": "tool_call",
        "request": logfiles.current().get("request", ""),
        "name": NAME,
        "args": asked,
        "session": NAME,
    }
    try:
        told = json.dumps(said, ensure_ascii=False, allow_nan=False).encode()[1:-1]
    except ValueError as exc:
        why = "character" if isinstance(exc, UnicodeEncodeError) else "number"
        raise toolprogram.UnsendableError(why, "It cannot be written as JSON.") from exc
    if len(told) > LONGEST_LINE - 100:  # what `ask` puts around it
        why = "length"
        raise toolprogram.UnsendableError(why, "It is too long.")
    return told


def _answer(line: bytes, ident: str) -> object:
    try:
        said = json.loads(line)
    except (ValueError, RecursionError) as exc:
        raise NoAnswerError from exc
    match said:
        case {"type": "tool_result", "id": str(found), "result": result} if found == ident:
            return result
        case _:
            raise NoAnswerError


def _known() -> dict[str, Any]:
    """Return a call that may be made, with a text in it for each way to read one."""
    request = Request(foreign=False, typed="Write notes.txt")
    request.saw("web", "\u05d3\u05dc\u05ea \u00c9 http://localhost/a 12")
    op = Operation(
        "write_file",
        "Write a file.",
        {"type": "object", "properties": {"path": {"type": "string"}}},
        lambda _args: Result("Done."),
        side_effect=True,
        targets=("path",),
    )
    gate = CallGate(AuditLog(None), {}, ActionRate(None))
    who = SimpleNamespace(foreign=False, private=False, request=request)
    return gatewire.asked(gate, op, {"path": "notes.txt"}, who, serious="")


class RustGate:
    """Asks the program about each call, and starts it when it is needed."""

    def __init__(self, path: Path, within: float = WITHIN_S) -> None:
        """Use the program at `path`, not started yet; each answer has `within` seconds."""
        super().__init__()
        self._path, self._within = path, within
        self._turn = threading.Lock()  # held by whoever asks or looks after the program
        self._start: Future[_Running] | None = None

    def __call__(self, asked: dict[str, Any], stopped: Callable[[], bool]) -> object:
        """Return what the gate says of a call (`gatewire.ruled` reads it).

        Whatever it raises means that nothing was decided: `OperationStoppedError` that `stopped`
        turned true before there was an answer.
        """
        told, wait = _told(asked), _Wait(stopped, self._within)
        while not self._turn.acquire(timeout=wait.next()):
            pass
        try:
            running = self._ready(wait)
            try:
                return running.ask(told, wait)
            except BaseException:
                self._start = None
                running.drop()
                raise
        finally:
            self._turn.release()

    def ready(self) -> None:
        """Have the program started, so that the next call need not wait for that."""
        if self._turn.acquire(blocking=False):  # else it is in use
            try:
                self._begun()
            finally:
                self._turn.release()

    def close(self) -> None:
        """End the program. A later call starts it."""
        with self._turn:
            start, self._start = self._start, None
        if start is not None:  # it may still be starting
            start.add_done_callback(_dropped)

    def _ready(self, wait: _Wait) -> _Running:
        start = self._begun()
        while not start.done():
            _settled(start, wait.next())
        if start.exception() is not None:
            self._start = None  # the next call tries again
        return start.result()

    def _begun(self) -> Future[_Running]:
        """Return the program or its start, a new one when it ended or never started."""
        start = self._start
        if start is not None and start.done():
            running = None if start.exception() is not None else start.result()
            if running is not None and not running.has_ended():
                return start
            if running is not None:
                running.drop()
            start = None
        if start is None:
            start = Future[_Running]()
            threading.Thread(target=self._begin, args=(start,), name=NAME, daemon=True).start()
            self._start = start
        return start

    def _begin(self, start: Future[_Running]) -> None:
        try:
            running = _begin(self._path)
        except BaseException as exc:  # ruff: ignore[catch-exception-or-base-exception] - told to whoever waits
            text = "The gate in Rust cannot be used, so no tool call is made"
            event(LOG, "gate.start.failed", text, level=logging.ERROR, error=exc)
            start.set_exception(exc)
        else:
            start.set_result(running)


def _begin(path: Path) -> _Running:
    """Start the program and ask it something, so that all it needs is read.

    Raises:
        NoAnswerError: it does not let through what it has to.
    """
    process, link, reader = toolprogram.begin(path)
    reader.close()
    link.setblocking(False)  # ruff: ignore[boolean-positional-value-in-call] - it takes no name
    running = _Running(process, link)
    try:
        said = running.ask(_told(_known()), _Wait(lambda: False, hostprogram.START_S))
    except BaseException:
        running.drop()
        raise
    ruling = gatewire.ruled(said)
    if ruling is None or ruling.refused is not None:
        running.drop()
        raise NoAnswerError
    return running


def _dropped(start: Future[_Running]) -> None:
    if start.exception() is None:
        start.result().drop()


def _settled(start: Future[_Running], within: float) -> None:
    """Wait for a start to succeed or fail, for so long at most."""
    try:
        start.exception(within)
    except TimeoutError:
        return


def decides(tools: ToolsConfig) -> RustGate | None:
    """Return what decides, when `[tools] gate` says that Rust does."""
    return _at(toolprogram.chosen(tools)) if tools.gate == "rust" else None


@functools.cache
def _at(path: Path) -> RustGate:
    """Return this process's one for the program at `path`."""
    return RustGate(path)
