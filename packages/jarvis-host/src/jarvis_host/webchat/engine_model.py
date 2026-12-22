"""The model calls the Rust engine asks for, one at a time, each inside the model's turn.

The engine's sandbox names what to send, never where: the server, its key, the sampling and the
reasoning effort's name are this server's own (`StrataModel`). Of the body only the messages, the
tools and the limits are read.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis.jsonutil import obj, objs
from jarvis.model import (
    ModelCancelledError,
    ModelContextError,
    ModelError,
    ModelMemoryError,
    ModelMissingError,
    Thinking,
)
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from jarvis.model import Delta, StrataModel
    from jarvis_host.webchat.turns import TurnRelay

log = logging.getLogger(__name__)

MAX_TOKENS: Final = 65_536 + 32_768  # the engine's own limits for a reply and for thinking
CHARS_PER_TOKEN: Final = 4
MOST_WAITING: Final = 8  # calls in line of one request; each may be megabytes long
WAIT_S: Final = 0.1
END_S: Final = 5.0  # a stopped call returns at once; the rest is for a slow socket


@dataclass(slots=True)
class Call:
    """One `model_call`, and what came of it."""

    id: str
    body: dict[str, Any]
    seconds: float
    stopped: threading.Event = field(default_factory=threading.Event)
    answer: dict[str, Any] | None = None
    began: float = 0.0
    took: float = 0.0
    given: threading.Event | None = None  # of this server's own question, which only takes the turn

    @property
    def of_the_request(self) -> bool:
        """Whether the user's own request is answered, not a summary or a check beside it."""
        return self.body.get("stream") is True


@dataclass(frozen=True, slots=True)
class Written:
    """How the answer being written is going (`steps.progress`)."""

    doing: str
    tokens: int
    rate: float
    seconds: float


@dataclass(slots=True)
class ModelCalls:
    """Runs the calls. `done` holds those that are over, for the reader's own thread to take."""

    model: StrataModel
    relay: Callable[[], TurnRelay]
    write: Callable[[Mapping[str, object]], None]
    clock: Callable[[], float] = time.monotonic
    done: queue.SimpleQueue[Call] = field(default_factory=queue.SimpleQueue)
    written: Written | None = None
    own: queue.SimpleQueue[Call] = field(default_factory=queue.SimpleQueue)  # from other threads
    wake: Callable[[], None] = lambda: None  # has the reader's thread look at the queues
    closed: bool = False
    _waiting: deque[Call] = field(default_factory=deque[Call])
    _running: tuple[Call, threading.Thread | None] | None = None
    _characters: int = 0

    def ask(self, call: Call) -> None:
        """Put a call in line: it starts when the model's turn is given to this request.

        Raises:
            WorkspaceError: more calls wait than the engine ever makes at once.
        """
        if len(self._waiting) >= MOST_WAITING:
            raise WorkspaceError
        self._waiting.append(call)
        self._next()

    def tick(self) -> None:
        """Put this server's own questions in line. Runs on the reader's thread, as `ask` does."""
        while not self.own.empty():
            self._waiting.append(self.own.get())
            self._next()

    def _next(self) -> None:
        if self._running is None:
            self.relay().want()

    def cancel(self, key: object) -> None:
        """Stop a call the engine no longer needs."""
        running = [self._running[0]] if self._running else []
        for call in (*running, *self._waiting):
            if call.id == key:
                call.stopped.set()

    def begin(self) -> None:
        """The turn is given: start the first call in line."""
        call = self._waiting.popleft()
        call.began = self.clock()
        self._characters, self.written = 0, None
        if call.given is not None:
            self._running = (call, None)
            if call.stopped.is_set():  # nobody waits for it any more
                self.done.put(call)
            call.given.set()
            return
        thread = threading.Thread(
            target=self._run, args=(call,), name="jarvis-model-call", daemon=True
        )
        self._running = (call, thread)
        thread.start()

    def over(self) -> None:
        """A call taken from `done` is handled: give the turn back and ask for the next."""
        self._running, self.written = None, None
        self.relay().done()
        if self._waiting:
            self.relay().want()

    def close(self) -> None:
        """Stop what runs and wait for it, so nothing is asked of the model after the request."""
        self.closed = True
        for call in self._waiting:
            call.stopped.set()
        if self._running is not None:
            call, thread = self._running
            call.stopped.set()
            if thread is not None:
                thread.join(END_S)

    def _run(self, call: Call) -> None:
        reply: dict[str, object]
        try:
            call.answer = self._answer(call)
            reply = {"type": "model_result", "response": completion(call.answer)}
        except ModelError as exc:
            reply = {"type": "model_error", **failure(exc)}
        except Exception:
            log.exception("A model call for the web chat failed.")
            reply = {"type": "model_error", "text": "The model did not answer.", "code": "model"}
        call.took = self.clock() - call.began
        self.done.put(call)  # known here before the engine acts on it
        self.wake()
        self.write({**reply, "id": call.id})

    def _answer(self, call: Call) -> dict[str, Any]:
        if call.stopped.is_set():
            raise ModelCancelledError
        body = call.body
        thinking = _thinking(body)
        most = _count(body.get("max_tokens"), MAX_TOKENS) or MAX_TOKENS
        model = self.model
        if body.get("temperature") == 0:  # a question with a fixed choice of answers
            model = model.with_mode_settings(model.config.model_copy(update={"temperature": 0.0}))
        return model.chat(
            messages(body.get("messages")),
            objs(body.get("tools")),
            require_tool=_required(body.get("tool_choice")),
            timeout_s=call.seconds,
            on_delta=self._piece if call.of_the_request else None,
            # `chat` adds the thinking to the answer's own room; the engine has it included.
            max_tokens=max(1, most - (thinking.tokens if thinking else 0)),
            thinking=thinking,
            cancelled=call.stopped.is_set,
        )

    def _piece(self, delta: Delta) -> None:
        running = self._running
        if running is None:
            return
        self._characters += delta.thought + len(delta.text) + len(delta.name) + len(delta.arguments)
        before = self.written
        doing = "thinking" if delta.thinking else before.doing if before else "reply"
        if delta.name:
            doing = delta.name
        elif delta.text:
            doing = "reply"
        seconds = self.clock() - running[0].began
        tokens = self._characters // CHARS_PER_TOKEN
        self.written = Written(doing, tokens, tokens / seconds if seconds > 1 else 0.0, seconds)


@dataclass(slots=True)
class OwnCalls:
    """This server's own short questions about a request, in its turn and at its cost."""

    calls: ModelCalls
    spent: queue.SimpleQueue[dict[str, Any]] = field(default_factory=queue.SimpleQueue)
    model: StrataModel = field(init=False)

    def __post_init__(self) -> None:
        """Count what each answer took, as the worker does."""
        self.model = replace(self.calls.model, on_answer=self.spent.put)

    @contextlib.contextmanager
    def turn(self) -> Generator[None]:
        """Hold the model's turn for one question.

        Raises:
            ModelCancelledError: the request ended first.
        """
        given = threading.Event()
        call = Call("", {}, 0.0, given=given)
        self.calls.own.put(call)
        self.calls.wake()
        while not given.wait(WAIT_S):
            if self.calls.closed:
                call.stopped.set()
                raise ModelCancelledError
        try:
            if call.stopped.is_set():
                raise ModelCancelledError
            yield
        finally:
            self.calls.done.put(call)
            self.calls.wake()


def messages(raw: object) -> list[dict[str, Any]]:
    """Return the messages of a call. Of a picture only its own bytes pass, never an address."""
    asked = objs(raw)
    for message in asked:
        if not isinstance(parts := message.get("content"), str | None):
            message["content"] = [part for part in objs(parts) if _shown(part)]
    return asked


def _shown(part: Mapping[str, object]) -> bool:
    if part.get("type") == "image_url":
        return str(obj(part.get("image_url")).get("url")).startswith("data:image/")
    return part.get("type") == "text" and isinstance(part.get("text"), str)


def _count(raw: object, most: int) -> int:
    return min(raw, most) if type(raw) is int and raw > 0 else 0


def _thinking(body: Mapping[str, object]) -> Thinking | None:
    effort, tokens = (
        body.get("reasoning_effort"),
        _count(body.get("reasoning_budget_tokens"), 32768),
    )
    if effort in {"low", "medium", "high"} and tokens:
        return Thinking(cast("Any", effort), tokens)
    return None


def _required(choice: object) -> bool | str:
    if choice == "required":
        return True
    name = obj(obj(choice).get("function")).get("name")
    return name if isinstance(name, str) else False


def completion(answer: Mapping[str, Any]) -> dict[str, object]:
    """Return an answer of `StrataModel.chat` in the shape the server sent it in."""
    beside = {"finish_reason", "usage", "timings"}
    message = {key: value for key, value in answer.items() if key not in beside}
    finish = answer.get("finish_reason") or ("tool_calls" if answer.get("tool_calls") else "stop")
    return {
        "choices": [{"message": message, "finish_reason": finish}],
        "usage": answer.get("usage") or {},
    }


def failure(exc: ModelError) -> dict[str, object]:
    """Return why there is no answer. What the model server said stays in this server's log."""
    if isinstance(exc, ModelCancelledError):
        return {"text": "Stopped.", "code": "stopped"}
    log.warning("The model did not answer a web request: %s", exc)
    if isinstance(exc, ModelContextError):
        text = "This request is too long for the model."
        return {"text": text, "code": "context"}
    lasting = isinstance(exc, ModelMemoryError | ModelMissingError)
    return {"text": "The model did not answer.", "code": "model", "passing": not lasting}
