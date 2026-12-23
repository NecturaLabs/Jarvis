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
from typing import TYPE_CHECKING, Any, Final, cast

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
SILENT_S: Final = 30.0  # without a word from the engine, which says every ten seconds that it lives
# What each message holds that is read here, and as what: one that does not is no engine's.
_HOLDS: Final[Mapping[str, Mapping[str, type | tuple[type, ...]]]] = {
    "model_call": {"id": str, "body": dict, "timeout_ms": (int, float)},
    "tool_call": {"id": str, "name": str, "args": dict, "following": int},
    "cancel": {"id": str},
    "cut_call": {"id": str, "name": str, "arguments": str},
    "heard_out": {"id": str},
    "steered": {"ids": list},
    "event": {"event": dict},
    "audit": {"event": dict},
    "approve": {"id": str, "hash": str},
    "finish": {"outcome": str},
}
_EVENT_HOLDS: Final[Mapping[str, Mapping[str, type | tuple[type, ...]]]] = {
    "say": {"text": str},
    "thinking": {"text": str},
    "working": {"name": str, "line": str},
    "call": {"id": str, "name": str, "args": object},
    "result": {"id": str, "name": str, "ok": bool, "text": str},
    "context": {"used": int},
    "compacted": {"before": int, "after": int},
    "plan": {"entries": list},
}


@dataclass(slots=True)
class ToolCall:
    """A tool the engine wants run, and its outcome once it is known."""

    id: str
    call: str  # the call's name in the conversation
    name: str
    args: dict[str, Any]
    outcome: Any = None
    seconds: float | None = None
    read: str = ""  # its result as the model reads it


def _no_words(_steer: Steer) -> dict[str, object]:
    return {}


def _nothing(*_said: object) -> None:
    """Stand for what a request that only has the model read ahead never asks."""


@dataclass(frozen=True, slots=True)
class Side:
    """What the engine asks the program around it for. All but `ask` run on the request's thread.

    `ask` returns the model's answer to a body, or raises why there is none: it gets how many
    seconds the call may take, whether it was called off, and what hears the pieces. `admit` decides
    a tool call and returns what runs it on a thread of its own, or None when it may not run. It
    may never be run, when the request ends first.
    `ran` returns the result of a decided call for the engine, or None when the request is to stop.
    `cut_args` reads the arguments of the whole part of a call that was cut. `event` shows or says
    what the engine tells, and `audit` keeps a decision of its own. `steered` notes words that join
    the request and returns them as the engine takes them, or {} when they may not, and `noticed`
    says whether a note of Jarvis's own joins it. `heard_out` is told how long the answer was
    waited for, and whether the request goes on for words said over it. `overdue` says that the
    request's time is over for good, which the engine should have seen by itself.
    """

    ask: Callable[
        [Mapping[str, Any], float, Callable[[], bool], Callable[[Delta], None]], dict[str, Any]
    ]
    admit: Callable[[ToolCall], Callable[[], None] | None] = _nothing
    ran: Callable[[ToolCall], dict[str, object] | None] = _nothing
    cut_args: Callable[[str, str], dict[str, Any] | None] = _nothing
    event: Callable[[Mapping[str, Any]], None] = _nothing
    audit: Callable[[Mapping[str, Any]], None] = _nothing
    steered: Callable[[Steer], dict[str, object]] = _no_words
    noticed: Callable[[Notice], bool] = lambda _notice: False
    heard_out: Callable[..., None] = _nothing
    overdue: Callable[[], bool] = lambda: False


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


type _Decided = tuple[ToolCall, Callable[[], None] | None]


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
    # Calls decided here, with what runs them, until all that begin with them are decided too.
    _decided: list[_Decided] = field(default_factory=list[_Decided])
    _running: int = 0  # tools at work here
    _heard: bool = False  # the answer was heard: what is said now is another request
    _stopping: float | None = None  # when it was told to stop
    _told: float = 0.0  # when the engine last heard that the model loads
    _last: float = 0.0  # when the engine last said something
    _over: bool = False  # the engine works on it no more
    late: bool = False  # the engine let the request's time pass
    ended_after: list[ToolCall] = field(default_factory=list[ToolCall])  # tools the engine missed

    def run(self, start: Mapping[str, object]) -> dict[str, Any]:
        """Send `start` and answer what the engine asks until it ends the request.

        A tool that still runs then is waited for, and what it did is kept (`Side.ran`). When the
        engine ended, hangs, does not stop or makes no sense, that is an `EngineLostError`.
        """
        self.line = self.engine()
        self._last = time.monotonic()
        waits = True
        try:
            self._send("start", **start)
            return self._until_finished()
        except BaseException as exc:
            self.line.cut()  # whatever it still does of this request reaches no other
            waits = isinstance(exc, Exception)  # who pressed Ctrl+C waits for no tool
            raise
        finally:
            self._over = True
            if self._model is not None:
                self._model.stopped.set()
            if waits:
                self._settle()

    def _until_finished(self) -> dict[str, Any]:
        while True:
            said = self._next()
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

    def _next(self) -> Any:  # ruff: ignore[any-type] - a message, or what a thread left
        """Return what comes next, or {} when it is time to look at what the owner did.

        Raises:
            EngineLostError: the engine ended, hangs, or said something that makes no sense.
        """
        try:
            said = self.line.said.get(timeout=LOOK_S)
        except queue.Empty:
            if time.monotonic() - self._last > SILENT_S:
                log.error("the engine says nothing any more")  # ruff: ignore[logging-error-instead-of-exception] - nothing was sent
                raise EngineLostError from None
            return {}
        if said is None:
            self.line.said.put(None)  # for whoever asks next
            raise EngineLostError
        if isinstance(said, _Done):
            return said
        self._last = time.monotonic()
        if not _sound(said):
            log.error("the engine said something that makes no sense")
            raise EngineLostError
        return said

    def _settle(self) -> None:
        """Wait for the tools that still run, as an action has no second answer to who asked."""
        self._give_up()
        ended = False
        while self._running:
            said = self.line.said.get()
            ended = ended or said is None
            if isinstance(said, _Done) and said.request == self.id:
                said.tell()
        if ended:
            self.line.said.put(None)  # for whoever asks next

    def _send(self, kind: str, **fields: object) -> None:
        if self._over:
            return
        self.line.send({"type": kind, "request": self.id, **fields})

    def stop(self) -> None:
        """Tell the engine to stop. Its `finish` still comes, with what the request did."""
        if self._stopping is None:
            self._stopping = time.monotonic()
            self._send("stop")
            self._give_up()

    def _look(self) -> None:
        """Pass on what the owner did since: a stop, or words said over the request.

        Raises:
            EngineLostError: the engine did not stop when it was told to.
        """
        if self._stopping is not None:
            if time.monotonic() - self._stopping > STOPPING_S:
                raise EngineLostError
            return
        if self.hooks.cancelled():  # waits while words said over the answer are heard out
            self.stop()
            return
        if not self._running and self.side.overdue():
            log.error("the engine let the time of a request pass")
            self.late = True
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
            self._send("steer", id=key, **words, **heard)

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
            "audit": self._audited,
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
        self._decide(ToolCall(str(said["id"]), shown, said["name"], said["args"]))
        if said["following"] <= 0:
            self._begin()

    def _cancel(self, said: dict[str, Any]) -> None:
        # A tool stops with the request (`Request.cancelled`) and still says how it ended.
        if self._model is not None and self._model.id == said["id"]:
            self._model.stopped.set()
        if any(call.id == said["id"] for call, _ in self._decided):
            self._give_up()  # those that were to follow never come

    def _cut_call(self, said: dict[str, Any]) -> None:
        args = self.side.cut_args(said["name"], said["arguments"])
        self._send("cut_args", id=said["id"], **({"args": args} if args is not None else {}))

    def _audited(self, said: dict[str, Any]) -> None:
        event = obj(said["event"])
        if event.get("event") == "steer_refused":  # nobody will read those words
            self._unread.discard(str(event.get("id")))
        self.side.audit(event)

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

    def _decide(self, call: ToolCall) -> None:
        # The model reads the owner's newest words before it does anything more.
        if self._unread or self.hooks.steering():
            self._send("tool_result", id=call.id, result=STEERED)
            return
        if self._stopping is not None:
            return
        self._decided.append((call, self.side.admit(call)))

    def _begin(self) -> None:
        """Run the calls that begin together. What one of them reads counts against no other."""
        decided, self._decided = self._decided, []
        for call, run in decided:
            if run is not None:
                self._run(call, run)
        for call, run in decided:
            if run is None:
                self._ran(call)

    def _give_up(self) -> None:
        """End the calls that wait for others, none of which will run any more."""
        decided, self._decided = self._decided, []
        for call, _ in decided:
            self._ran(call)

    def _run(self, call: ToolCall, run: Callable[[], None]) -> None:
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
        if self._over:
            self.ended_after.append(call)
            return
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
            kind, said = "model_error", {"text": enginelink.TEXTS["no_answer"], "code": "model"}
        else:
            kind, said = "model_result", {"response": enginelink.completion(answer)}
        self._later(lambda: self._send(kind, id=call.id, **said))


def _sound(said: object) -> bool:
    """Whether a message of the engine holds what is read of it. One of a new kind may come."""
    if not isinstance(said, dict):
        return False
    message = cast("dict[str, object]", said)
    if not isinstance(message.get("type"), str) or not _holds(message, _HOLDS):
        return False
    kind, inner = message["type"], obj(message.get("event"))
    if kind == "event":
        return isinstance(inner.get("type"), str) and _holds(inner, _EVENT_HOLDS)
    if kind == "audit":
        return isinstance(inner.get("event"), str)
    return kind != "finish" or isinstance(message.get("reply", ""), str)


def _holds(
    said: Mapping[str, object], kinds: Mapping[str, Mapping[str, type | tuple[type, ...]]]
) -> bool:
    wants = kinds.get(str(said["type"]), {})
    return all(key in said and isinstance(said[key], kind) for key, kind in wants.items())
