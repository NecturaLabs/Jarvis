"""A pytest plugin that has the Rust engine work out the requests of every `Agent` a test makes.

The tests of the Python agent say what Jarvis does with a request, whichever program works it out.
`tools/engine_tests.py` runs them with this plugin; `on_engine_differs.json` names the ones where
the engine is meant to do something else. Those have to fail here, so the list cannot get old.

A test's model writes its pieces at once and may move a clock with each. So it waits after every
piece until the engine, and Python's side of it, have done all they do with that piece.
"""

from __future__ import annotations

import contextlib
import fcntl
import itertools
import json
import os
import queue
import re
import struct
import sys
import termios
import threading
import time
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from webchat_engine import PROGRAM

import jarvis.agent
import jarvis_host.engineprogram
from jarvis.agent.steps import AgentSteps
from jarvis.model import ModelCancelledError
from jarvis_host.engineagent import EngineAgent
from jarvis_host.engineprogram import NAME, Line

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterator
    from types import FrameType

    from jarvis.agent import Hooks, TurnState
    from jarvis.model import Delta
    from jarvis_host import hostprogram

DIFFERS = Path(__file__).with_name("on_engine_differs.json")
GIVE_UP_S = 5.0  # the engine works on something of its own: go on, and let the test judge
LOOKS = 2  # that find nothing under way
OF_A_THREAD = re.compile(r"^(?:State|(?:non)?voluntary_ctxt_switches):\s+(\w+)", re.MULTILINE)
NOTICED_S = 0.5  # Jarvis looks every 0.02 s for a stop and for words said over an answer
READS = frozenset(
    {"0", "45", "47"}
)  # the system calls that wait for input: read, recvfrom, recvmsg
GAVE_UP: list[str] = []  # each costs `GIVE_UP_S`, so the end of a run names them
# The engine puts messages of the user that follow each other into one; the tests look at each.
APART = re.compile(r"\n+(?=\((?:The owner adds|Jarvis's note)|System check:)")


def _pending(line: Line, which: int) -> int:
    """Return how many bytes wait on the line: `TIOCOUTQ` those sent, `FIONREAD` those said."""
    size = bytearray(4)
    fcntl.ioctl(line.link.fileno(), which, size)
    return int(struct.unpack("i", size)[0])


class Said:
    """A line's `said`, which knows when all that came was dealt with and more is waited for."""

    def __init__(self) -> None:
        """Begin with nothing said."""
        self._queue: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self._put = itertools.count(1)
        self.came = self.taken = 0
        self.waits = False

    def put(self, message: object) -> None:
        """Count it before anybody can take it."""
        self.came = next(self._put)
        self._queue.put(message)

    def get(self, timeout: float | None = None) -> object:
        """Take the next message. It is dealt with once more is asked for."""
        self.waits = True
        try:
            message = self._queue.get(timeout=timeout)
        finally:
            self.waits = False
        self.taken += 1  # after `waits`, or it would seem dealt with already
        return message


def _line(process: hostprogram.Process, link: socket.socket) -> Line:
    return Line(process, link, said=cast("queue.SimpleQueue[Any]", Said()))


jarvis_host.engineprogram.Line = _line  # type: ignore[assignment,misc]  # ty: ignore[invalid-assignment] - `EngineProgram` makes its lines by this name


def _threads(line: Line) -> list[tuple[str, ...]]:
    """Return what `/proc` says of each thread of the engine: its state, and how often it ran."""
    said = [
        Path(task, "status").read_text(encoding="utf-8", errors="replace")
        for task in Path(f"/proc/{line.process.pid}/task").iterdir()
    ]
    return [tuple(OF_A_THREAD.findall(status)) for status in said]


def _listens(line: Line) -> bool:
    """Whether the thread that hears this engine waits for its next line."""
    frames = sys._current_frames()  # ruff: ignore[private-member-access] - what each thread does now
    for thread in threading.enumerate():
        frame: FrameType | None = frames.get(thread.ident or 0)
        while thread.name == NAME and frame is not None:
            if frame.f_code.co_name == "_listen" and frame.f_locals.get("line") is line:
                call = Path(f"/proc/self/task/{thread.native_id}/syscall")
                return call.read_text(encoding="utf-8").split()[0] in READS
            frame = frame.f_back
    return False


def _under_way(line: Line, before: list[tuple[str, ...]]) -> Iterator[str]:
    """Yield what is not done yet between the request and the engine, in the order it travels.

    `before` is what `_threads` returned at the look before: a thread that was asleep each time
    it was looked at may have run in between.
    """
    if _pending(line, termios.TIOCOUTQ):
        yield "the engine has words to read"
    now = _threads(line)
    if now != before or any(thread[0] != "S" for thread in now):
        yield "the engine works"
    if _pending(line, termios.FIONREAD) or not _listens(line):
        yield "Python has words to read"
    said = cast("Said", line.said)
    if not said.waits or said.came != said.taken:
        yield "the request works"


def _busy(line: Line, before: list[tuple[str, ...]]) -> str:
    """Return the first thing under way, or nothing."""
    try:
        return next(_under_way(line, before), "")
    except FileNotFoundError, ProcessLookupError:
        return "a thread ended just now"
    except OSError, ValueError:
        return ""  # hung up


def _settle(line: Line) -> None:
    """Wait until two looks in a row find nothing under way, and nothing ran between them."""
    until, calm = time.monotonic() + GIVE_UP_S, 0
    before: list[tuple[str, ...]] = []
    while calm < LOOKS:
        if line.ended or line.cut_off:
            return
        busy = _busy(line, before)
        calm = 0 if busy else calm + 1
        if time.monotonic() > until:
            test = os.environ.get("PYTEST_CURRENT_TEST", "").partition(" ")[0]
            GAVE_UP.append(f"on_engine: did not wait longer: {busy}: {test}")
            return
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            if busy:
                before = _threads(line)
        time.sleep(0.00005)


class _Paced:
    """A test's model, whose `chat` may not know `cancelled`."""

    def __init__(self, model: Any, agent: OnEngine) -> None:  # ruff: ignore[any-type] - whatever a test made
        self.__dict__.update(_model=model, _agent=agent)

    def __getattr__(self, name: str) -> Any:  # ruff: ignore[any-type] - the model's own
        return getattr(self.__dict__["_model"], name)

    @override
    def __setattr__(self, name: str, value: object) -> None:
        setattr(self.__dict__["_model"], name, value)

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        cancelled: Callable[[], bool] = lambda: False,
        on_delta: Callable[[Delta], None] | None = None,
        **more: Any,  # ruff: ignore[any-type] - all that `StrataModel.chat` takes
    ) -> dict[str, Any]:
        model, agent = self.__dict__["_model"], self.__dict__["_agent"]
        line = agent.engine.line()
        _settle(line)

        def tell(piece: Delta, on_delta: Callable[[Delta], None]) -> None:
            if cancelled():
                raise ModelCancelledError
            on_delta(piece)
            _settle(line)
            hooks, until = agent.now, time.monotonic() + NOTICED_S
            while (
                hooks is not None
                and (hooks.cancelled() or hooks.steering())
                and not cancelled()
                and time.monotonic() < until
            ):
                time.sleep(0.001)

        chat = getattr(model.chat, "__func__", model.chat)
        if "cancelled" in getattr(getattr(chat, "__code__", None), "co_varnames", ()):
            more["cancelled"] = cancelled
        return model.chat(
            [part for message in messages for part in _apart(message)],
            tools,
            on_delta=None if on_delta is None else partial(tell, on_delta=on_delta),
            **more,
        )


def _apart(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message["content"] if message["role"] == "user" else None
    if not isinstance(content, str):
        return [message]
    return [{**message, "content": part} for part in APART.split(content)]


class OnEngine(EngineAgent):
    """What a test gets where it asks for an `Agent`."""

    now: Hooks | None = None  # those of the request being worked out
    _webs = False  # a request of Jarvis Web, which never gets to this engine

    @override
    def handle(self, text: str, hooks: Hooks, *made_of: Any, **more: Any) -> str:
        carries_on = hooks.checkpoint is not None or more.get("resume") is not None
        self._webs = bool(self._registry.web_root) or carries_on
        return super().handle(text, hooks, *made_of, **more)

    def __init__(self, *made_of: Any, **more: Any) -> None:  # ruff: ignore[any-type] - what `Agent` takes
        """Make the agent, and have the engine under test work out its requests."""
        super().__init__(*made_of, **more)
        self.use_engine(PROGRAM)

    @override
    def _converse(self, hooks: Hooks, turn: TurnState) -> str:
        self.now = hooks
        if self._webs:
            return AgentSteps._converse(self, hooks, turn)  # ruff: ignore[private-member-access] - what the worker of Jarvis Web runs
        return super()._converse(hooks, turn)

    @override
    def _chat_model(self) -> Any:
        return _Paced(self._model, self)


jarvis.agent.Agent = OnEngine  # type: ignore[misc]  # ty: ignore[invalid-assignment] - before any test imports it


def differences() -> dict[str, str]:
    """Return the tests where the engine differs, each with why."""
    groups = json.loads(DIFFERS.read_text(encoding="utf-8"))
    return {test: group["why"] for group in groups for test in group["tests"]}


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Name the tests that waited for an engine that never came to rest."""
    for line in GAVE_UP:
        terminalreporter.write_line(line)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Keep this part's tests (`JARVIS_ENGINE_PART`, "1/4"), and expect the known differences."""
    part, _, parts = os.environ.get("JARVIS_ENGINE_PART", "0/1").partition("/")
    items[:] = items[int(part) :: int(parts)]
    known = differences()
    for item in items:
        if why := known.get(item.nodeid.removeprefix("tests/")):
            item.add_marker(pytest.mark.xfail(reason=why, strict=True))
