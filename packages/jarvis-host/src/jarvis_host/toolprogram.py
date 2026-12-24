"""The Rust program `jarvis-tools`, which runs tools for this process (ADR 0072).

It is started on the first call and shared by the whole process. The two talk over a private pair of
sockets, one JSON object to a line, and the program ends when this end closes. Every call may come
back without an answer: the program is missing, was built from another version, crashed or could not
read the call. The caller then says that it failed: nothing else does the work.
"""

from __future__ import annotations

import contextlib
import functools
import itertools
import json
import logging
import os
import queue
import re
import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Final

import certifi

from jarvis import contract, logfiles
from jarvis.logline import event
from jarvis.operations import OperationStoppedError
from jarvis_host import hostprogram
from jarvis_host.hostprogram import LAST_S, START_S, end, hang_up, log_level

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.config import ToolsConfig

LOG = logging.getLogger(__name__)
# Both ends must speak the same one: raise it in contracts/doctor.json with `PROTOCOL` in
# host-rs/tools/src/lib.rs.
NAME: Final = "jarvis-tools"
PROTOCOL: Final[int] = contract.doctor()["programs"][NAME]
BUILT = hostprogram.BUILT / NAME
SEND_S = 5.0  # for the program to take a line
_STOPPED: Final[str] = contract.MEDIA["said"]["watch"]["stopped"]
CHECK_S = 0.25  # how often a call that can be stopped looks whether it was
CRASHES = 5  # within `CRASH_WINDOW_S`, and it is not started for `AGAIN_S`
CRASH_WINDOW_S = 60.0
AGAIN_S = 60.0  # how long one that does not start, or crashed too often, is left alone
# Of a tool's call. The program reads longer lines, for the gate (`rustgate.LONGEST_LINE`).
# A page of 256 KiB, of which each byte may be six in JSON, with the largest change fits.
LONGEST_LINE = 1792 * 1024
# How many lists and objects of a line may lie in each other, the line itself among them. The
# program reads no more, and its tests hold it to this number.
DEEPEST: Final = 127
# The strings of a line, a last one without its end too, and what holds them apart.
_PIECES: Final = re.compile(rb'"(?:[^"\\]|\\.?)*+(?:"|\Z)|[{}\[\]:,]', re.DOTALL)


class UnsendableError(ValueError):
    """The program could not read this, so it is not sent.

    The message is Jarvis's own and repeats none of it. `why` is a code for the logs.
    """

    def __init__(self, why: str, message: str) -> None:
        """Say `message`, and `why` in the logs."""
        super().__init__(message)
        self.why = why


def check(args: dict[str, Any]) -> None:
    """Refuse arguments that `ToolProgram.call` would not send, with an `UnsendableError`.

    `call` returns None for these, as it does without a program. This is for a caller that has
    something else to say of them.
    """
    _line(args=args)


def problem(path: Path) -> str:
    """Return why the program at `path` cannot be used, or "" when it can."""
    return hostprogram.problem(path, NAME, PROTOCOL)


def chosen(settings: ToolsConfig) -> Path:
    """Return the program to start: the one named in the settings, or the checkout's own build."""
    return Path(settings.program).expanduser() if settings.program else BUILT


def begin(
    path: Path, *, agent: Mapping[str, object] | None = None
) -> tuple[hostprogram.Process, socket.socket, BinaryIO]:
    """Start the program at `path` and wait until it is ready; return what reads its lines, too.

    With `agent` it works out the requests of the voice service, which it is told that of
    (`voiceagent`). Its tools then find in the environment what this process has there.

    Raises:
        OSError: it cannot be used, and why.
    """
    if why := problem(path):
        raise OSError(why)
    link, theirs = socket.socketpair()
    with theirs:
        try:
            process = hostprogram.start(
                path, theirs, session=True, also=os.environ if agent is not None else {}
            )
        except OSError as exc:
            link.close()
            msg = f"{path}: {exc.strerror}"
            raise OSError(msg) from exc
    link.settimeout(START_S)
    reader = link.makefile("rb")
    hello: dict[str, Any] = {"versions": [PROTOCOL], "certificates": certifi.where()}
    if agent is not None:
        hello["agent"] = agent
    try:
        link.sendall(_line(type="hello", **hello, log_level=log_level()))
        hello = json.loads(reader.readline())
        ready = hello["type"] == "hello" and hello["version"] == PROTOCOL
    except OSError, ValueError, LookupError, TypeError:
        ready = False
    if not ready:
        hang_up(link)
        reader.close()
        end(process)
        msg = f"{path} did not get ready"
        raise OSError(msg)
    return process, link, reader


@functools.cache
def shared(path: Path, use: str = "") -> ToolProgram:
    """Return this process's one program at `path` for this `use`. It starts with its first call."""
    del use  # only what keeps two of them apart
    return ToolProgram(path)


@dataclass(eq=False, slots=True)
class _Running:
    """The program as it was started once, and the calls it still has to answer."""

    process: hostprogram.Process
    link: socket.socket
    waiting: dict[str, queue.SimpleQueue[dict[str, Any] | None]] = field(default_factory=dict)
    ended: bool = False

    def hand_over(self, said: dict[str, Any]) -> None:
        """Give a line to the call it belongs to, unless that call has been given up.

        Raises:
            LookupError: it lacks what every line has.
        """
        ended = said["type"] == "tool_result"
        if ended and "result" not in said:
            msg = "an answer without its result"
            raise LookupError(msg)
        answers = self.waiting.pop(said["id"], None) if ended else self.waiting.get(said["id"])
        if answers is not None:
            answers.put(said)

    def give_up(self, ident: str) -> None:
        """End one call, if it still waits, as after a crash. It then tells the program so."""
        if (answers := self.waiting.get(ident)) is not None:
            answers.put(None)


@dataclass(slots=True)
class Waiting:
    """What a call waits for: its lines, until when, and what says that nobody wants it any more."""

    answers: queue.SimpleQueue[dict[str, Any] | None]
    until: float
    stopped: Callable[[], bool] | None
    only_reads: bool = False
    within: float = 0.0
    asked: int = 0  # questions of the program that are being answered beside the call
    lock: threading.Lock = field(default_factory=threading.Lock)  # over `asked`

    def begins(self) -> None:
        """Have the program's time stand still while it waits for an answer."""
        with self.lock:
            self.asked += 1

    def ends(self) -> None:
        """Give the program all of its time again."""
        with self.lock:
            self.until = max(self.until, time.monotonic() + self.within)
            self.asked -= 1

    def _left(self) -> float:
        """Return how long the program still has. While a question is open that is never nothing."""
        with self.lock:
            left = self.until - time.monotonic()
            return max(left, CHECK_S) if self.asked else left

    def next(self, stop: Callable[[], None]) -> dict[str, Any] | None:
        """Return the next line, or None when the program has ended.

        `stop` tells the program, once, that the call is not wanted; it then has `LAST_S`. What
        only reads is not waited for then.

        Raises:
            OperationStoppedError: the call only reads, and is not wanted any more.
            TimeoutError: none came in time.
        """
        while (left := self._left()) > 0:
            if self.stopped is not None and self.stopped():
                if self.only_reads:
                    raise OperationStoppedError(_STOPPED)
                stop()
                self.until, self.stopped = min(self.until, time.monotonic() + LAST_S), None
                continue
            with contextlib.suppress(queue.Empty):
                return self.answers.get(timeout=min(left, CHECK_S) if self.stopped else left)
        with contextlib.suppress(queue.Empty):
            return self.answers.get_nowait()
        LOG.warning("The tool program did not answer in time.")
        raise TimeoutError


class ToolProgram:
    """The program, started when it is needed and again after a crash."""

    def __init__(self, path: Path) -> None:
        """Use the program at `path`, not started yet."""
        super().__init__()
        self._path = path
        # Over all below, and what is written to the socket. Re-entrant: `forget` runs when a
        # conversation is collected, which can be in the thread that holds this already.
        self._lock = threading.RLock()
        self._running: _Running | None = None
        self._alive: set[_Running] = set()  # started and not seen to end, those given up too
        self._crashes: list[float] = []
        self._given_up: tuple[int, ...] | None = None  # the file that is not used, as it was
        self._again = 0.0  # when that one is tried again
        self._why = ""  # as it was last said
        self._ids = itertools.count(1)

    @property
    def pid(self) -> int:
        """The program's process ID, or 0 while it does not run."""
        running = self._running
        return running.process.pid if running is not None and not running.ended else 0

    def call(  # ruff: ignore[too-many-parameters] - one message's fields
        self,
        name: str,
        args: dict[str, Any],
        *,
        session: str,
        within: float,
        setting: dict[str, Any] | None = None,
        redirect: Callable[[str], bool] | None = None,
        back: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        beside: Callable[[Callable[[], None]], object] | None = None,
        stopped: Callable[[], bool] | None = None,
        only_reads: bool = False,
    ) -> dict[str, Any] | None:
        """Return the result of one call, None when the program does not take it, or an empty one.

        None also says that the program could not read the call, which `check` tells beforehand. An
        empty one says that the program had the call and ended, or was not told what it asked back:
        it may have asked the network.
        `redirect` is asked before the program follows a redirect to an address; without it none is
        followed. `back` is given what else the program says while the call runs, and returns the
        fields to answer with, or None for something that needs no answer. With `beside`, which does
        work on another thread, the questions that have a number (`ask`) are answered many at once,
        and their time is not the program's. Once `stopped` turns true the program is asked to end
        what the call started, and to answer then. One that is true from the start is said with the
        call, so that nothing begins. A call that `only_reads` is left at once instead, by an
        `OperationStoppedError`. The program is not taken to hang then: another call may have
        something running in it.

        Raises:
            TimeoutError: the program said nothing `within` that many seconds. It hangs, so it is
                ended, and the next call starts another.
        """
        ident = str(next(self._ids))
        answers: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()
        until = time.monotonic() + within
        try:
            line = _line(
                type="tool_call",
                request=logfiles.current().get("request", ""),
                id=ident,
                name=name,
                args=args,
                session=session,
                setting=setting or {},
                stopped=stopped is not None and stopped(),
            )
        except UnsendableError as exc:
            _not_sent(name, exc)
            return None
        running = self._send(line, ident, answers)
        if running is None:
            return None
        hung = False
        waiting = Waiting(answers, until, stopped, only_reads, within)
        stop = functools.partial(self._tell, running, type="stop", id=ident)
        try:
            while (said := waiting.next(stop)) is not None and said["type"] != "tool_result":
                if beside is not None and "ask" in said:
                    beside(self._question(running, waiting, name, said, back))
                elif not self._replied(running, name, said, redirect, back):
                    return {}  # and the call is cancelled below
            return _result(name, said)
        except TimeoutError:
            hung = True
            raise
        finally:
            if running.waiting.pop(ident, None) is not None:
                self._tell(running, type="cancel", id=ident)
            if hung:
                self._replace(running)

    def _question(
        self,
        running: _Running,
        waiting: Waiting,
        name: str,
        said: dict[str, Any],
        back: Callable[[dict[str, Any]], dict[str, Any] | None] | None,
    ) -> Callable[[], None]:
        """Return the work of answering one question, in which the program's time stands still.

        A call whose question cannot be answered is given up.
        """

        def work() -> None:
            answered = False
            try:
                answered = self._replied(running, name, said, None, back)
            except Exception:
                LOG.exception("A question of the tool program could not be answered.")
            finally:
                waiting.ends()
                if not answered:
                    running.give_up(said["id"])

        waiting.begins()
        return work

    @staticmethod
    def can_read(**said: object) -> bool:
        """Whether the program could read these fields, as `check` tells for a whole call."""
        try:
            check(said)
        except UnsendableError:
            return False
        return True

    def _replied(
        self,
        running: _Running,
        name: str,
        asked: dict[str, Any],
        redirect: Callable[[str], bool] | None,
        back: Callable[[dict[str, Any]], dict[str, Any] | None] | None,
    ) -> bool:
        """Tell the program what it asked back, if anything, unless it could not read that."""
        if (answer := _reply(asked, redirect, back)) is None:
            return True
        try:
            self._tell(running, type=asked["type"], id=asked["id"], **answer)
        except UnsendableError as exc:
            _not_sent(name, exc)
            return False
        return True

    def _replace(self, running: _Running) -> None:
        """Hang up on a program that hangs. `_listen` does the rest, as after a crash."""
        with self._lock:
            if self._running is running:
                self._running = None
            with contextlib.suppress(OSError):
                running.link.shutdown(socket.SHUT_RDWR)

    def forget(self, session: str) -> None:
        """Drop what the program keeps for `session`, if it runs."""
        running = self._running
        if running is not None:
            self._tell(running, type="forget", session=session)

    def close(self) -> None:
        """End the program, and any that was given up and has not ended. A later call starts it."""
        with self._lock:
            running, self._running = self._running, None
            alive = list(self._alive)
        if running is not None:
            running.ended = True
            hang_up(running.link)
        until = time.monotonic() + LAST_S
        for one in alive:
            end(one.process, max(until - time.monotonic(), 0.0))
        with self._lock:
            self._alive.difference_update(alive)

    def _send(
        self, line: bytes, ident: str, answers: queue.SimpleQueue[dict[str, Any] | None]
    ) -> _Running | None:
        """Send a call to the running program, started if need be; None when there is none."""
        with self._lock:
            running = self._running
            if running is None or running.ended:
                running = self._running = self._start()
            if running is None:
                return None
            running.waiting[ident] = answers
            try:
                running.link.sendall(line)
            except OSError:  # it ended, or stopped reading for `SEND_S`
                running.waiting.pop(ident, None)
                self._replace(running)
                return None
            return running

    def _tell(self, running: _Running, **said: object) -> None:
        with self._lock:
            if running.ended:
                return
            try:
                running.link.sendall(_line(**said))
            except OSError:
                self._replace(running)

    def _start(self) -> _Running | None:
        """Start the program; None when it cannot run, or crashed too often (the lock is held)."""
        now = time.monotonic()
        if now < self._again and self._given_up == hostprogram.as_it_is(self._path):
            return None
        self._crashes = [at for at in self._crashes if now - at < CRASH_WINDOW_S]
        if len(self._crashes) >= CRASHES:
            return self._give_up("it crashed too often")
        try:
            process, link, reader = begin(self._path)
        except OSError as exc:
            return self._give_up(str(exc))
        # The reader waits for as long as it takes, and only what is sent has a limit.
        link.settimeout(None)
        whole, part = divmod(SEND_S, 1)
        limit = struct.pack("ll", int(whole), int(part * 1_000_000))
        link.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, limit)
        running = _Running(process, link)
        self._why = ""
        self._alive.add(running)
        threading.Thread(
            target=self._listen, args=(running, reader), name=NAME, daemon=True
        ).start()
        return running

    def _give_up(self, why: str) -> None:
        """Leave the file alone for a while, or until it is another one. No tool works meanwhile."""
        self._given_up = hostprogram.as_it_is(self._path)
        self._again = time.monotonic() + AGAIN_S
        self._crashes.clear()
        if why != self._why:  # not each minute
            # A command that only lists the tools works without a build, and the doctor tells of
            # one that is missing: only one that is there, or that the settings name, has failed.
            failed = self._path != BUILT or self._path.exists()
            text = "The tool program is not used for now, so no tool works that needs it: %s."
            level = logging.ERROR if failed else logging.INFO
            LOG.log(level, text, hostprogram.nameless(why, self._path))
        self._why = why

    def _listen(self, running: _Running, reader: BinaryIO) -> None:
        """Hand each line to the call it answers until the program ends, then tell every call."""
        try:
            with reader:
                for line in reader:
                    _heard(running, line)
        except ConnectionError:
            pass  # it was killed with a line unread: below says that it ended
        except OSError, ValueError:
            LOG.exception("The tool program said something that cannot be read.")
        with self._lock:
            crashed = not running.ended
            running.ended = True
            if crashed:
                hang_up(running.link)
                self._crashes.append(time.monotonic())
        for ident in list(running.waiting):
            if (answers := running.waiting.pop(ident, None)) is not None:
                answers.put(None)
        if crashed:
            event(
                LOG,
                "program.ended",
                "The tool program ended by itself",
                level=logging.ERROR,
                program=NAME,
                exit=end(running.process, LAST_S),
            )
            with self._lock:
                self._alive.discard(running)


def _reply(
    said: dict[str, Any],
    redirect: Callable[[str], bool] | None,
    back: Callable[[dict[str, Any]], dict[str, Any] | None] | None,
) -> dict[str, Any] | None:
    """Return what to answer the program that asked something back, None for nothing."""
    if said["type"] == "redirect":
        return {"go": redirect is not None and redirect(said["url"])}
    return back(said) if back is not None else None


def _not_sent(tool: str, exc: UnsendableError) -> None:
    text = "A line to the tool program was not sent"
    event(LOG, "tools.line.unread", text, level=logging.WARNING, tool=tool, error=exc.why)


def _heard(running: _Running, line: bytes) -> None:
    """Hand a line to the call it answers. One that cannot be read ends only that call.

    Raises:
        ValueError: it cannot be read, and does not say which call it is for.
    """
    try:
        running.hand_over(json.loads(line))
    except (ValueError, LookupError, TypeError, RecursionError) as exc:
        if not (ident := _id_of(line)):
            msg = "a line for no call"
            raise ValueError(msg) from exc
        text = "A line of the tool program could not be read"
        event(LOG, "tools.line.unread", text, level=logging.WARNING, error=type(exc).__name__)
        running.give_up(ident)


def _id_of(line: bytes) -> str:
    """Return the `id` of a line that cannot be read, "" without one.

    As `id_of` in host-rs/tools/src/lib.rs: the line's own first one, never one inside its values,
    which hold what others wrote.
    """
    depth, key, is_value = 0, b"", False
    for piece in _PIECES.finditer(line):
        text = piece[0]
        if text in {b"{", b"["}:
            depth += 1
        elif text in {b"}", b"]"}:
            depth -= 1
            if depth < 0:
                break
        elif depth != 1:
            continue
        elif text in {b":", b","}:
            is_value = text == b":"
        elif not is_value:
            key = text
        elif key == b'"id"':
            with contextlib.suppress(ValueError):
                return str(json.loads(text))
            return ""
    return ""


def _result(tool: str, said: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return what the program said of a call, an empty one when it ended without a word."""
    if said is None:
        return {}
    if (error := said.get("error")) is not None:
        text = "The tool program could not read a call"
        event(LOG, "tools.line.unread", text, level=logging.WARNING, tool=tool, error=error)
    result: dict[str, Any] | None = said["result"]
    return result


def _line(**said: object) -> bytes:
    """Return a line with these fields.

    Raises:
        UnsendableError: JSON has no such number or character, or the program reads no line that
            nests as deep or is as long.
    """
    values: list[Any] = [said]
    for _ in range(DEEPEST):
        within = (one.values() if isinstance(one, dict) else one for one in values)
        values = [value for some in within for value in some]
        # Not a number is not within any limit either.
        if any(isinstance(n, int | float) and not abs(n) <= sys.float_info.max for n in values):
            why = "number"
            raise UnsendableError(why, "It holds a number that is none, or is too large.")
        values = [value for value in values if isinstance(value, dict | list | tuple)]
        if not values:
            break
    else:
        why = "nesting"
        raise UnsendableError(why, "Its lists and objects are nested too deep.")
    try:
        line = json.dumps(said, ensure_ascii=False, allow_nan=False).encode() + b"\n"
    except UnicodeEncodeError as exc:
        why = "character"
        raise UnsendableError(why, "It holds half a character.") from exc
    except ValueError as exc:  # it names a field
        why = "number"
        raise UnsendableError(why, "It holds a number that is none.") from exc
    if len(line) > LONGEST_LINE:
        why = "length"
        raise UnsendableError(why, "It is too long.")
    return line
