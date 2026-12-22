"""One request answered by the kept engine: what it asks for, and what the owner does meanwhile.

The engine decides which step comes next (ADR 0071). Here its questions reach the model and the
tools, its words reach the front end, and a stop or words said over it reach the engine.
"""

from __future__ import annotations

import contextvars
import logging
import queue
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from jarvis.agent.constants import NOT_RUN_STEERED
from jarvis.agent.hooks import Steer
from jarvis.jsonutil import obj
from jarvis.model import ModelError
from jarvis_host import enginelink
from jarvis_host.engineprogram import EngineLostError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.agent.hooks import Hooks
    from jarvis.model import Delta
    from jarvis.operations import Notice
    from jarvis_host.engineprogram import Line

log = logging.getLogger(__name__)

LOOK_S: Final = 0.02  # how often a stop or words said over the request are looked for
WAITS_S: Final = 2.0  # how often the engine is told that the model still loads
# What becomes of a call when words were said before it began (`steered_first` in the engine).
STEERED: Final = {
    "ok": False,
    "reason": "steered",
    "text": NOT_RUN_STEERED,
    "started": False,
}
STOPPING_S: Final = 5.0  # for the engine to end a stopped request: it gives a tool two seconds


@dataclass(slots=True)
class ToolCall:
    """A tool the engine wants run, and its outcome once it is known."""

    id: str
    call: str  # the call's name in the conversation
    name: str
    args: dict[str, Any]
    outcome: Any = None
    seconds: float | None = None


def _nothing(*_said: object) -> None:
    """Stand for what a request that only has the model read ahead never asks."""


@dataclass(frozen=True, slots=True)
class Side:
    """What the engine asks the program around it for. All but `ask` run on the request's thread.

    `ask` returns the model's answer to a body, or raises why there is none: it gets how many
    seconds the call may take, whether it was called off, and what hears the pieces. `admit` decides
    a tool call and returns what runs it on a thread of its own, or None when it may not run.
    `ran` returns the result of a decided call for the engine, or None when the request is to stop.
    `cut_args` reads the arguments of the whole part of a call that was cut. `event` shows or says
    what the engine tells, and `audit` keeps a decision of its own. `steered` notes words that join
    the request and returns them, or "" when they may not, and `noticed` says whether a note of
    Jarvis's own joins it. `heard_out` is told how long the answer
    was waited for, and whether the request goes on for words said over it.
    """

    ask: Callable[
        [Mapping[str, Any], float, Callable[[], bool], Callable[[Delta], None]], dict[str, Any]
    ]
    admit: Callable[[ToolCall], Callable[[], None] | None] = _nothing
    ran: Callable[[ToolCall], dict[str, object] | None] = _nothing
    cut_args: Callable[[str, str], dict[str, Any] | None] = _nothing
    event: Callable[[Mapping[str, Any]], None] = _nothing
    audit: Callable[[Mapping[str, Any]], None] = _nothing
    steered: Callable[[Steer], str] = lambda _steer: ""
    noticed: Callable[[Notice], bool] = lambda _notice: False
    heard_out: Callable[..., None] = _nothing


@dataclass(frozen=True, slots=True)
class _Done:
    """What a thread of `request` leaves for the request's own thread once it is through."""

    request: str
    tell: Callable[[], None]


@dataclass(slots=True)
class _ModelCall:
    id: str
    body: dict[str, Any]
    seconds: float
    stopped: threading.Event = field(default_factory=threading.Event)
    began: bool = False  # the model wrote something: it is loaded and reads no more


@dataclass(slots=True)
class EngineRequest:
    """Runs one request on the running engine, which must be free, and returns its `finish`.

    With `cold` the model has to load first: the engine is told so, or it would give the call up.
    """

    engine: Callable[[], Line]
    side: Side
    hooks: Hooks
    cold: bool = False
    id: str = field(default_factory=lambda: secrets.token_hex(8))
    line: Line = field(init=False)
    _model: _ModelCall | None = None
    _unread: set[str] = field(default_factory=set[str])  # words sent and not yet taken in
    _running: int = 0  # tools at work here
    _heard: bool = False  # the answer was heard: what is said now is another request
    _stopping: float | None = None  # when it was told to stop
    _told: float = 0.0  # when the engine last heard that the model loads

    def run(self, start: Mapping[str, object]) -> dict[str, Any]:
        """Send `start` and answer what the engine asks until it ends the request.

        Raises:
            EngineLostError: the engine ended, or did not stop when it was told to.
        """
        self.line = self.engine()
        self._send("start", **start)
        try:
            while True:
                try:
                    said = self.line.said.get(timeout=LOOK_S)
                except queue.Empty:
                    said = {}
                if said is None:
                    self.line.said.put(None)  # for whoever asks next
                    raise EngineLostError
                self._look()
                if isinstance(said, _Done):
                    if said.request == self.id:
                        said.tell()
                elif said.get("request") == self.id:
                    if said["type"] == "finish":
                        if self._unread and self._stopping is None:
                            log.warning("words said over a request came as it failed")
                        return said
                    self._answer(said)
        finally:
            if self._model is not None:
                self._model.stopped.set()

    def _send(self, kind: str, **fields: object) -> None:
        self.line.send({"type": kind, "request": self.id, **fields})

    def stop(self) -> None:
        """Tell the engine to stop. Its `finish` still comes, with what the request did."""
        if self._stopping is None:
            self._stopping = time.monotonic()
            self._send("stop")

    def _look(self) -> None:
        """Pass on what the owner did since: a stop, or words said over the request.

        Raises:
            EngineLostError: the engine did not stop when it was told to.
        """
        if self._stopping is not None:
            if time.monotonic() - self._stopping > STOPPING_S:
                self.line.cut()
                raise EngineLostError
            return
        if self.hooks.cancelled():  # waits while words said over the answer are heard out
            self.stop()
            return
        # A tool at work looks for words that wait, such as a song being made, which then stops.
        if not (self._heard or self._running):
            self._steer()
        if self.cold and (call := self._model) is not None and not call.began:
            now = time.monotonic()
            if now - self._told > WAITS_S:
                self._told = now
                self._send("model_waits", id=call.id)

    def _steer(self) -> None:
        for item in self.hooks.steer():
            steer = item if isinstance(item, Steer) else Steer(item)
            words = self.side.steered(steer)
            if not words:
                continue
            key = secrets.token_hex(4)
            self._unread.add(key)
            heard = {"heard": steer.heard.strip()} if steer.heard.strip() else {}
            self._send("steer", id=key, text=words, **heard)

    def _notices(self) -> None:
        """Pass on Jarvis's own notes, before the model is asked again. They cut nothing."""
        for notice in self.hooks.notices():
            if self.side.noticed(notice):
                typed = {"typed": notice.words} if notice.words else {}
                key, outside = secrets.token_hex(4), bool(notice.outside)
                note = {"text": notice.text, "outside": outside, **typed}
                self._send("steer", id=key, origin="own", **note)

    def _answer(self, said: dict[str, Any]) -> None:
        answers: dict[object, Callable[[dict[str, Any]], None]] = {
            "model_call": self._model_call,
            "tool_call": self._tool_call,
            "cancel": self._cancel,
            "cut_call": self._cut_call,
            "heard_out": self._heard_out,
            "steered": lambda said: self._unread.difference_update(said["ids"]),
            "event": self._event,
            "audit": lambda said: self.side.audit(obj(said["event"])),
            "approve": self._approve,
        }
        if (answer := answers.get(said["type"])) is not None:
            answer(said)

    def _model_call(self, said: dict[str, Any]) -> None:
        seconds = max(1, int(said["timeout_ms"])) / 1000
        call = _ModelCall(str(said["id"]), obj(said["body"]), seconds)
        self._model, self._told = call, 0.0
        self._thread(lambda: self._ask(call), "jarvis-model-call")

    def _tool_call(self, said: dict[str, Any]) -> None:
        shown = str(said.get("call") or "")
        self._tool(ToolCall(str(said["id"]), shown, said["name"], said["args"]))

    def _cancel(self, said: dict[str, Any]) -> None:
        # A tool stops with the request (`Request.cancelled`) and still says how it ended.
        if self._model is not None and self._model.id == said["id"]:
            self._model.stopped.set()

    def _cut_call(self, said: dict[str, Any]) -> None:
        args = self.side.cut_args(said["name"], said["arguments"])
        self._send("cut_args", id=said["id"], **({"args": args} if args is not None else {}))

    def _event(self, said: dict[str, Any]) -> None:
        event = obj(said["event"])
        # Nothing written before a stop or before the owner's newest words is said after them.
        if not (event.get("type") == "say" and (self._stopping is not None or self._unread)):
            self.side.event(event)

    def _approve(self, said: dict[str, Any]) -> None:
        # Nothing asks the owner (ADR 0041): a yes here only has the call come to `admit`, where
        # `CallGate` decides it by what the request read, as it does every call.
        self._send("approval", id=said["id"], hash=said["hash"], answer="once")

    def _heard_out(self, said: dict[str, Any]) -> None:
        began = time.monotonic()
        waits = self.hooks.steering() or self.hooks.until_heard()
        more = waits and not self.hooks.cancelled()
        self.side.heard_out(time.monotonic() - began, more=more)
        if more:
            self._steer()
        if not self._unread:
            self._heard = True
            self._send("heard", id=said["id"])

    @staticmethod
    def _thread(run: Callable[[], None], name: str) -> None:
        """Run it beside this request, with the request's own context."""
        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(run,), name=name, daemon=True).start()

    def _later(self, tell: Callable[[], None]) -> None:
        self.line.said.put(_Done(self.id, tell))

    def _tool(self, call: ToolCall) -> None:
        # The model reads the owner's newest words before it does anything more.
        if self._unread or self.hooks.steering():
            self._send("tool_result", id=call.id, result=STEERED)
            return
        if self._stopping is not None:
            return
        run = self.side.admit(call)
        if run is None:
            self._ran(call)
            return

        def runs() -> None:
            began = time.monotonic()
            try:
                run()
            finally:
                call.seconds = time.monotonic() - began
                self._later(ended)

        def ended() -> None:
            self._running -= 1
            self._ran(call)

        self._running += 1
        self._thread(runs, "jarvis-tool")

    def _ran(self, call: ToolCall) -> None:
        result = self.side.ran(call)
        if result is None:
            self.stop()
        else:
            if not self._running:
                self._steer()  # before the engine goes on, which it then does with these words
            self._notices()
            self._send("tool_result", id=call.id, result=result)

    def _ask(self, call: _ModelCall) -> None:
        def on_delta(piece: Delta) -> None:
            call.began = True
            if not call.stopped.is_set():
                self._send("model_delta", id=call.id, delta=enginelink.delta(piece))

        try:
            answer = self.side.ask(call.body, call.seconds, call.stopped.is_set, on_delta)
        except EngineLostError:
            return  # the request's own thread reads that the line ended
        except ModelError as exc:
            # `StrataModel` already asked again where that helps.
            kind, said = "model_error", {**enginelink.failure(exc), "passing": False}
        except Exception:
            log.exception("the model could not be asked")
            kind, said = "model_error", {"text": "The model did not answer.", "code": "model"}
        else:
            kind, said = "model_result", {"response": enginelink.completion(answer)}
        self._later(lambda: self._send(kind, id=call.id, **said))
