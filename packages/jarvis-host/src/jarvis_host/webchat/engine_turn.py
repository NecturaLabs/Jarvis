"""One request's line to the Rust engine (`contracts/engine.json`), seen from this server.

Whatever the sandbox writes is data. A model call or tool of its choosing is carried out here only
after this server's own checks, and what the page and the chat get goes through `WorkerEvents`, the
same checks as a line of the Python worker. What this server knows itself it does not ask for: the
arguments of a call, the thinking and the token counts come from the model's own answers, which
pass through here.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Protocol

from jarvis.agent.constants import MAINTENANCE
from jarvis.agent.hooks import CallShown, Progress
from jarvis.jsonutil import obj, objs
from jarvis.model import ModelCancelledError, ModelError
from jarvis.policy import Origin
from jarvis_host.activity import progress_parts
from jarvis_host.webchat.engine_chat import kept_summary, kept_turn
from jarvis_host.webchat.engine_model import Call, ModelCalls
from jarvis_host.webchat.proof import INTERRUPTED
from jarvis_host.webchat.steps import CATEGORIES, COMPACTING, OperationSteps
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.wire import ENGINE_CHECKPOINT
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.audit import AuditLog
    from jarvis.operations import Request
    from jarvis.transcript import Transcript
    from jarvis_host.webchat.sandbox import WorkerEvents
    from jarvis_host.webchat.steering import Steering
    from jarvis_host.webchat.turns import TurnRelay
    from jarvis_host.webchat.videos import TurnVideos

log = logging.getLogger(__name__)

LONGEST_LINE: Final = 34 * 1024 * 1024  # a checkpoint may be 32 MiB
PROGRESS_S: Final = 0.2
LONGEST_KEY: Final = 64
# The engine's name of a tool, where the page and the chat's steps know it by another.
STEP_NAMES: Final = {"list_files": "list_dir", "read_guide": "read_skill"}
# How the model reads a result; the page shows what is inside.
_WRAPPED: Final = re.compile(r'\A<data origin="[a-z_]+">(?:\[S\d+\] )?(.*)</data>\Z', re.DOTALL)
_LAST_WORDS: Final = frozenset({"event", "audit", "steered", "alive"})
OWN_TOOLS: Final = frozenset({"no_action", "todo_write", "use_tools"})
_ENDED: Final = {
    "ok": "tool_result",
    "failed": "tool_result",
    "blocked": "tool_blocked",
    "cancelled": "tool_stopped",
    "uncertain": "tool_uncertain",
}
_REASONS: Final = {
    "duplicate": "repeat",
    "invalid_arguments": "invalid",
    "edit_scope": "scope",
    "scope_check_incomplete": "incomplete",
    "refused": "denied",
    "too_large": "invalid",
}


class ToolRunner(Protocol):
    """Runs the tools the engine leaves to this server."""

    results: queue.SimpleQueue[tuple[str, str, dict[str, object]]]  # question, call and result

    def start(self, question: str, call: Mapping[str, object]) -> None:
        """Run a `tool_call`; its result comes in `results`."""
        ...

    def cancel(self, question: str) -> None:
        """Stop it."""
        ...

    def close(self) -> None:
        """End every tool still running."""
        ...


@dataclass(slots=True)
class Kept:
    """Where a request is recorded, as the Python agent records it in the profile."""

    transcript: Transcript
    audit: AuditLog
    session: str


@dataclass(slots=True)
class EngineLines:
    """Answers the engine's lines until the request's reply; `sandbox.read_reply` reads them."""

    id: str
    events: WorkerEvents
    model: ModelCalls
    request: Request
    kept: Kept
    write: Callable[[Mapping[str, object]], None]
    cancelled: Callable[[], bool]
    window: int
    tools: ToolRunner | None = None
    steering: Steering | None = None
    steers: list[str] = field(default_factory=list[str])  # those the engine has taken, in order
    clock: Callable[[], float] = time.monotonic
    outcome: str = ""  # of a finished request
    stopping: bool = False  # only the engine's last words are still taken
    steps: OperationSteps = field(default_factory=OperationSteps)
    _sent: list[str] = field(default_factory=list[str])  # steers sent, by their place
    _calls: dict[str, tuple[str, dict[str, Any]]] = field(
        default_factory=dict[str, tuple[str, dict[str, Any]]]
    )
    _unstarted: list[str] = field(default_factory=list[str])
    _answers: int = 0
    _checkpoint: dict[str, object] | None = None
    _origins: set[str] = field(default_factory=set[str])
    _private: bool = False
    _written: list[float] = field(default_factory=lambda: [0.0, 0.0])
    _outcomes: dict[str, int] = field(default_factory=dict[str, int])
    _told_at: float = 0.0
    _handlers: dict[str, Callable[[dict[str, Any]], None]] = field(init=False)

    def __post_init__(self) -> None:
        """Name what answers each kind of line. Any other line ends the request."""
        self._handlers = {
            "model_call": self._model_call,
            "tool_call": self._tool_call,
            "read_results": self._read_results,
            "approve": self._approve,
            "cancel": self._cancel,
            "steered": self._steered,
            "event": self._event,
            "audit": self._audit,
            "checkpoint": self._checkpointed,
            "alive": lambda _message: None,
        }

    @property
    def videos(self) -> TurnVideos | None:
        """The videos this request watches: their time is not the request's."""
        return self.events.videos

    @property
    def relay(self) -> TurnRelay | None:
        """The model's turn: waiting for it is not the request's time either."""
        return self.events.relay

    def accept(self, line: bytes) -> str | None:
        """Answer one line; return the reply when it ends the request.

        Raises:
            WorkspaceError: the sandbox wrote something that is not the engine's.
        """
        self.tick()
        try:
            message = json.loads(line)
        except ValueError as exc:
            raise WorkspaceError from exc
        if not isinstance(message, dict):
            raise WorkspaceError
        kind = message.get("type")
        if kind == "hello":
            return None
        if kind == "error" or message.get("request") != self.id:
            log.error("The engine of a web request gave up: %.200s", message.get("text"))
            raise WorkspaceError
        if kind == "finish":
            return self._finish(message)
        handler = self._handlers.get(kind) if isinstance(kind, str) else None
        if handler is None:
            raise WorkspaceError
        if not self.stopping or kind in _LAST_WORDS:
            handler(message)
        return None

    # What the reader's thread does between lines

    def tick(self) -> None:
        """Pass on what ended or went on elsewhere: model calls, tools and the user's words."""
        while True:
            try:
                self._answered(self.model.done.get_nowait())
            except queue.Empty:
                break
        while self.tools is not None:
            try:
                self._tool_ended(*self.tools.results.get_nowait())
            except queue.Empty:
                break
        for words in self.steering.pending() if self.steering is not None else ():
            self._sent.append(words)
            self._say("steer", id=str(len(self._sent)), text=words)
        self._progress()

    def _say(self, kind: str, **fields: object) -> None:
        self.write({"type": kind, "request": self.id, **fields})

    def _show(self, step: dict[str, object] | None) -> None:
        if step is not None:
            self._tell({"step": step})

    def _tell(self, event: dict[str, object]) -> None:
        self.events.accept(json.dumps(event).encode())

    def _stop_check(self) -> None:
        """Nothing new begins for a request that was stopped or whose sign-in ended.

        Raises:
            ModelCancelledError: it was.
        """
        if self.cancelled():
            raise ModelCancelledError

    # The model

    def _model_call(self, message: dict[str, Any]) -> None:
        self._stop_check()
        limit = message.get("timeout_ms")
        seconds = limit / 1000 if type(limit) is int and limit > 0 else 0.0
        self.model.ask(Call(_key(message), obj(message.get("body")), seconds))

    def _cancel(self, message: dict[str, Any]) -> None:
        self.model.cancel(message.get("id"))
        if self.tools is not None:
            self.tools.cancel(_key(message))

    def _answered(self, call: Call) -> None:
        self.model.over()
        answer = call.answer
        if answer is None:
            return
        spent = Spent.from_usage(answer.get("usage"))
        self._tell({"spent": spent.entry()})
        if not call.of_the_request:
            return
        self._answers += 1
        self.kept.transcript.assistant(
            self.kept.session, answer, step=self._answers, seconds=call.took, mode="normal"
        )
        timings = obj(answer.get("timings"))
        made, ms = timings.get("predicted_n"), timings.get("predicted_ms")
        if type(made) is int and isinstance(ms, int | float) and ms > 0:
            self._written[0] += made
            self._written[1] += ms
        if spent.prompt:
            used = min(spent.prompt + spent.completion, self.window)
            meter = {"used": used, "window": self.window, "estimated": False}
            self._tell({"context": {**meter, "prompt_tokens": min(spent.prompt, used)}})
        thought = answer.get("reasoning_content")
        if isinstance(thought, str):
            self.steps.progress(Progress("thinking", 0, call.took))
            self._show(self.steps.thought(thought))
        self._unstarted.clear()
        for asked in objs(answer.get("tool_calls")):
            key, function = str(asked.get("id", "")), obj(asked.get("function"))
            self._calls[key] = (str(function.get("name", "")), _arguments(function))
            self._unstarted.append(key)

    def _progress(self) -> None:
        written, now = self.model.written, self.clock()
        if written is None or written.doing == "reply" or now - self._told_at < PROGRESS_S:
            return
        self._told_at = now
        parts = progress_parts(written.doing, written.tokens, written.rate)
        beside = {"tokens": parts.tokens, "rate": parts.rate, "step": self._answers + 1}
        self._show(
            {"kind": "progress", "label": parts.verb, **{k: v for k, v in beside.items() if v}}
        )

    # Tools

    def _tool_call(self, message: dict[str, Any]) -> None:
        """Start a tool of this server for a call the model made, never for one it did not.

        Raises:
            WorkspaceError: this request was given no such tool.
        """
        self._stop_check()
        if self.tools is None:
            raise WorkspaceError
        self.tools.start(_key(message), message)

    def _tool_ended(self, question: str, call: str, result: dict[str, object]) -> None:
        origin = str(result.get("origin", "outside"))
        if origin != Origin.TOOL_STATUS.value:
            self._origins.add(origin)
        if call and self._checkpoint is not None:  # a restart from now on finds it
            obj(self._checkpoint["finished"])[call] = result
            self._save()
        self._say("tool_result", id=question, result=result)

    def _approve(self, message: dict[str, Any]) -> None:
        # Nobody is asked in Jarvis Web: what may run was decided before the request began.
        self._say("approval", id=_key(message), hash=message.get("hash"), answer="deny")

    def _read_results(self, message: dict[str, Any]) -> None:
        self._say("pages", id=_key(message), pages=[])

    # What the page is shown

    def _event(self, message: dict[str, Any]) -> None:
        event = obj(message.get("event"))
        kind = event.get("type")
        if kind == "tool_start":
            name = event.get("name")
            key = next((k for k in self._unstarted if self._calls[k][0] == name), "")
            if key:
                self._started(key)
        elif kind == "tool":
            self._ended(event)
        elif kind == "plan":
            rows = [
                {"content": row.get("content"), "status": row.get("status")}
                for row in objs(event.get("entries"))
            ]
            self._tell({"todos": rows})
        elif kind == "progress" and event.get("phase") == "compacting":
            self._show({"kind": "status", "label": COMPACTING["memory_summarizing"]})
        elif kind == "compacted":
            self._tell({"compacted": {k: v for k, v in event.items() if k != "type"}})

    def _started(self, key: str) -> None:
        self._unstarted.remove(key)
        name, args = self._calls[key]
        if name in OWN_TOOLS:
            return
        op = STEP_NAMES.get(name, name)
        self.steps.call(CallShown(op, args, key))
        self._show(self.steps.event({"event": "tool_call", "op": op, "action": key, "args": args}))

    def _ended(self, event: dict[str, Any]) -> None:
        key, outcome = str(event.get("id", "")), _outcome(event)
        if key not in self._calls:
            return
        name, args = self._calls[key]
        if name in OWN_TOOLS:
            return
        if key in self._unstarted:
            self._started(key)
        op, ok = STEP_NAMES.get(name, name), outcome == "ok"
        text = _WRAPPED.sub(r"\1", str(event.get("detail", "")))
        self._private = True
        code = _category(event, outcome)
        self._outcomes[code] = self._outcomes.get(code, 0) + 1
        told = self.steps.call(CallShown(op, args, key, text=text, ok=ok))
        about: dict[str, object] = {"op": op, "action": key}
        ended = {"event": _ENDED.get(outcome, "tool_result"), "ok": ok}
        self._show(self.steps.event({**about, **ended}))
        self._show(told)
        self._show(self.steps.event({**about, "event": "tool_outcome", "outcome": code}))
        self.kept.transcript.tool_result(
            self.kept.session, key, name, text, ok=ok, origin=Origin.FILE.value
        )

    def _steered(self, message: dict[str, Any]) -> None:
        ids = message.get("ids")
        taken = len(self.steers) + (len(ids) if isinstance(ids, list) else 0)
        for words in self._sent[len(self.steers) : taken]:
            self.steers.append(words)
            self.request.added(words)
            self.kept.transcript.user(
                self.kept.session, words, origin=Origin.OWNER_SPEECH.value, steering=True
            )
        self._tell({"steered": len(self.steers)})

    # What is kept

    def _audit(self, message: dict[str, Any]) -> None:
        event = obj(message.get("event"))
        name = str(event.pop("event", ""))[:40] or "engine"
        plain = {k: v for k, v in event.items() if isinstance(v, str | int | float | bool)}
        self.kept.audit.record(name, **{k: v for k, v in plain.items() if k not in {"ts", "event"}})

    def begin(self, resume: Mapping[str, object] | None) -> None:
        """Note, before the engine starts, that it is the one that answers this request."""
        self._checkpoint = dict(resume) if resume else self._fresh(None)
        self._save()

    def _fresh(self, state: object) -> dict[str, object]:
        return {"version": ENGINE_CHECKPOINT, "run": self.id, "state": state, "finished": {}}

    def _checkpointed(self, message: dict[str, Any]) -> None:
        self._stop_check()
        self._checkpoint = self._fresh(message.get("state"))
        self._save()
        if (question := message.get("id")) is not None:  # an action waits for this
            self._say("saved", id=question)

    def _save(self) -> None:
        if self._checkpoint is not None:
            origins = sorted(self._origins)
            self._checkpoint["steers"] = list(self.steers)
            self._checkpoint["provenance"] = {"outside": origins, "private": self._private}
            if self.events.checkpoint is not None:
                self.events.checkpoint(dict(self._checkpoint))

    def _finish(self, message: dict[str, Any]) -> str:
        """Return the reply, with what the chat keeps of the request.

        Raises:
            ModelCancelledError: the request was stopped, or its access ended.
        """
        self.tick()
        self.outcome, code = str(message.get("outcome", "")), str(message.get("code", ""))
        memory = kept_turn(message.get("turn"))
        if self.outcome == "stopped" or code == "revoked":
            if self.events.web_turn is not None and memory is not None:
                self.events.web_turn.memory = _stopped(memory, objs(message.get("receipts")))
            raise ModelCancelledError
        if self.outcome == "completed":
            reply = str(message.get("reply", ""))
        else:
            reply = _failed(code, str(message.get("error", "")))
        made, ms = self._written
        stats = {
            "outcomes": self._outcomes,
            **({"tps": made / (ms / 1000)} if made and ms else {}),
        }
        done: dict[str, object] = {"done": reply, "stats": stats}
        if memory is not None:
            done["memory"] = memory
        if (summary := kept_summary(message.get("chat"))) is not None:
            done["summary"] = summary
        return self.events.accept(json.dumps(done).encode()) or reply


def _stopped(turn: dict[str, Any], receipts: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the turn of a stopped request, with the calls that may have done something."""
    open_ended = [f"{r.get('op')} (unconfirmed)" for r in receipts if r.get("certain") is False]
    done = [part for part in (str(turn.get("actions") or ""),) if part]
    named = [*done, *(one for one in open_ended if one not in ", ".join(done))]
    return {**turn, "actions": ", ".join(named), "unfinished": "stopped"}


def _failed(code: str, error: str) -> str:
    """Return what the user reads of a request that failed, as the Python worker words it.

    Raises:
        WorkspaceError: this server started the engine wrongly.
        ModelError: the engine ended early.
    """
    if code == "invalid_start":
        log.error("The engine refused a web request: %.300s", error)
        raise WorkspaceError
    if code == "ended":
        raise ModelError(error)
    if code == "invalid_checkpoint":
        return INTERRUPTED
    if code in {"model", "no_answer", "invalid_response"} or not error:
        return MAINTENANCE
    return error


def _key(message: Mapping[str, object]) -> str:
    key = message.get("id")
    if not isinstance(key, str) or not 0 < len(key) <= LONGEST_KEY:
        raise WorkspaceError
    return key


def _arguments(function: Mapping[str, object]) -> dict[str, Any]:
    try:
        return obj(json.loads(str(function.get("arguments") or "{}")))
    except ValueError, RecursionError:
        return {}


def _outcome(event: Mapping[str, object]) -> str:
    """Return how a call ended, by the keys of `_ENDED`."""
    if event.get("ok") is True:
        return "ok"
    reason = str(event.get("reason") or "")
    if reason in {"cancelled", "uncertain"}:
        return reason
    refused = {"denied", "blocked", "duplicate", "invalid_arguments", "edit_scope", "refused"}
    return "blocked" if reason in refused else "failed"


def _category(event: Mapping[str, object], outcome: str) -> str:
    """Return how a call ended in the chat's own words (`steps.CATEGORIES`)."""
    reason = str(event.get("reason") or "")
    reason = _REASONS.get(reason, reason)
    if outcome == "ok":
        return "ok"
    if reason in CATEGORIES and reason != "ok":
        return reason
    if type(event.get("exit_code")) is int:
        return "exit"
    return outcome if outcome in CATEGORIES else "failed"
