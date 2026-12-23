"""One request's line to the Rust engine (`contracts/engine.json`), seen from this server.

Whatever the sandbox writes is data. A model call or tool of its choosing is carried out here only
after this server's own checks, and what the page and the chat get goes through the checks of
`WorkerEvents`. What this server knows itself it does not ask for: the
arguments of a call, the thinking and the token counts come from the model's own answers, which
pass through here.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.agent.constants import LOOKED_ENOUGH, MAINTENANCE
from jarvis.agent.content import ON_THE_PC_VALUES
from jarvis.agent.hooks import CallShown, Progress
from jarvis.agent.longrun import heard_again, heard_row, take_in
from jarvis.failures import with_digests
from jarvis.jsonutil import obj, objs, read_json, strings
from jarvis.logfiles import carrying
from jarvis.memory import PRIVATE_ORIGINS, origin_name
from jarvis.model import ModelCancelledError, ModelError
from jarvis.operations import (
    REMEMBERED,
    REMEMBERED_LISTING,
    REMEMBERED_ORIGINS,
    REMEMBERED_PRIVATE,
    FileReference,
    Heard,
)
from jarvis.policy import GIVES_ADDRESSES, Origin
from jarvis.redact import named_plainly, typed_there, untyped
from jarvis.steplog import ENGINE
from jarvis_host.activity import progress_parts
from jarvis_host.enginelink import decision
from jarvis_host.webchat.engine_chat import kept_summary, kept_turn
from jarvis_host.webchat.engine_model import Call, ModelCalls, OwnCalls
from jarvis_host.webchat.engine_receipts import Receipts
from jarvis_host.webchat.engine_scope import ACTION_LIMIT, STOPPED, WORKSPACE, Lookups
from jarvis_host.webchat.engine_shut import UNMASKED
from jarvis_host.webchat.engine_tools import MOST_WAITING, failed
from jarvis_host.webchat.proof import INTERRUPTED
from jarvis_host.webchat.steps import CATEGORIES, COMPACTING, OperationSteps
from jarvis_host.webchat.turn_memory import clean_turn_memory
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.webfilter import STOPPED as WITHDRAWN
from jarvis_host.webchat.webfilter import Leaving, Refusal, known, leaving
from jarvis_host.webchat.wire import ENGINE_CHECKPOINT
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from jarvis.audit import AuditLog
    from jarvis.operations import Request
    from jarvis.ratelimit import ActionRate
    from jarvis.transcript import Transcript
    from jarvis_host.webchat.engine_scope import RequestLimits
    from jarvis_host.webchat.engine_tools import HostTools
    from jarvis_host.webchat.sandbox import WorkerEvents
    from jarvis_host.webchat.steering import Steering
    from jarvis_host.webchat.turns import TurnRelay
    from jarvis_host.webchat.videos import TurnVideos
    from jarvis_host.webchat.webfilter import Checks

log = logging.getLogger(__name__)

PROGRESS_S: Final = 0.2
LONGEST_KEY: Final = 64
# The engine's name of a tool, where the page and the chat's steps know it by another.
STEP_NAMES: Final = {"list_files": "list_dir", "keep_instruction": "remember"}
# The engine's own tools whose results are the text of files and programs.
READS: Final = {
    "list_files": Origin.FILE,
    "read_file": Origin.FILE,
    "search_files": Origin.FILE,
    "run_command": Origin.SHELL,
}
# The lines of the tools' sandbox that the page or this server acts on. It may write no others.
RELAYED: Final = frozenset({"shown_image", "caption", "watch"})
CHECKS_AT_ONCE: Final = 4  # the engine asks one at a time
ORIGINS: Final = frozenset(origin.value for origin in Origin)
_PRIVATE: Final = frozenset(origin.value for origin in PRIVATE_ORIGINS)
UNCHECKED: Final = contract.TEXTS["request"]["unchecked"]
_LAST_WORDS: Final = frozenset({"event", "audit", "steered", "alive", "cancel"})
_BROKE: Final = frozenset({"invalid_start", "ended"})  # no reply: `without_reply` raises for these
# What the audit log keeps of an argument only as a digest.
HASHED: Final = frozenset({"command", "content", "find"})
LONGEST_ARGUMENT: Final = 1000
# The rows of its listings: what they name, and in a search the words found there.
_LISTED: Final = {
    "list_files": re.compile(
        r"dir  (?P<dir>.+)|link (?P<link>.+)"
        r"|file (?P<file>.+) \([\d.]+ (?:bytes|KB|MB)(?:, [\d-]{10} [\d:]{5})?\)"
    ),
    "search_files": re.compile(r"(?P<path>.+?)(?P<mark>[:-])\d+(?P=mark) (?P<text>.*)", re.DOTALL),
    # Of a search that asks for the files alone, or for the lines of each.
    "files": re.compile(r"(?P<path>.+)", re.DOTALL),
    "count": re.compile(r"(?P<path>.+): \d+", re.DOTALL),
}
_CHECKED: Final = frozenset({"run_command", "write_file"})  # what the engine asks about
# Where the name in a row of a search may end. With two of them nobody can tell which one it is.
_NAME_ENDS: Final = re.compile(r"([:-])\d+\1 ")
_AS_READ: Final = frozenset({"artifact_update", "artifact_delete"})  # only a file read whole
_SILENT: Final = "exit 0"  # all that is told of a command that worked and printed nothing
# What runs beside the workspace. Everything else the engine has is left out.
HERE: Final = (
    "calculate",
    "list_files",
    "read_file",
    "run_command",
    "search_files",
    "write_file",
    "no_action",
    "todo_write",
)
OWN_TOOLS: Final = frozenset({"no_action", "todo_write", "use_tools"})
SITES: Final = "site_manage"
SITE_LOOKS: Final = frozenset({"list", "inspect"})  # what it does that changes nothing
_ENDED: Final = {
    "ok": "tool_result",
    "failed": "tool_result",
    "blocked": "tool_blocked",
    "cancelled": "tool_stopped",
    "uncertain": "tool_uncertain",
}
_REASONS: Final = {
    ACTION_LIMIT: "blocked",
    "duplicate": "repeat",
    "invalid_arguments": "invalid",
    "edit_scope": "scope",
    "scope_check_incomplete": "incomplete",
    "refused": "denied",
    "too_large": "invalid",
}


@dataclass(slots=True)
class Kept:
    """Where a request is recorded, as the Python agent records it in the profile."""

    transcript: Transcript
    audit: AuditLog
    session: str
    actions: ActionRate
    checks: Path
    ended: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def refused(self, op: str) -> str:
        """Take an action's place in the window, or say why there is none (`max_actions`)."""
        with self._lock:  # the profile's folders stay open until this is through
            if self.ended:
                return UNCHECKED
            if self.actions.take():
                return ""
            limit, window_s = self.actions.limit, self.actions.window_s
            self.audit.record("action_limit", op=op, limit=limit, window_s=window_s)
            return self.actions.refusal()

    def capped(self, op: str, lookups: int) -> None:
        """Note that a tool was refused as the request has looked enough up (`max_lookups`)."""
        with self._lock:
            if not self.ended:
                self.audit.record("lookups_capped", op=op[:80], lookups=lookups)

    def deepened(self, lookups: Lookups) -> None:
        """Note that the request gets what a thorough look needs, as the Python agent does."""
        with self._lock:
            if not self.ended:
                self.audit.record(
                    "research_deepened",
                    lookups=lookups.deep,
                    more_seconds=lookups.more.get("seconds", 0),
                )

    def end(self) -> None:
        """Let no check that is still under way write here: the folders are about to be closed."""
        with self._lock:
            self.ended = True


@dataclass(slots=True)
class Together:
    """Calls that begin together, by question, once all of them are decided."""

    calls: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    refused: dict[str, Refusal] = field(default_factory=dict[str, Refusal])


@dataclass(slots=True)
class EngineLines:
    """Answers the engine's lines until the request's reply; `sandbox.read_reply` reads them."""

    id: str
    events: WorkerEvents
    model: ModelCalls
    own: OwnCalls
    limits: RequestLimits
    tools: HostTools
    request: Request
    kept: Kept
    write: Callable[[Mapping[str, object]], None]
    cancelled: Callable[[], bool]
    window: int
    steering: Steering | None = None
    steers: list[str] = field(default_factory=list[str])  # those the engine has taken, in order
    # What this server put beside the user's words. The engine is given it again after a restart.
    beside: list[str] = field(default_factory=list[str])
    chat: Mapping[str, object] = field(default_factory=dict[str, object])  # `start.chat.data`
    clock: Callable[[], float] = time.monotonic
    outcome: str = ""  # of a finished request
    stopping: bool = False  # only the engine's last words are still taken
    seen: dict[str, Any] = field(default_factory=dict[str, Any])  # `finish.proof`
    began: int = field(default_factory=lambda: int(time.time()))  # also before a restart
    done: dict[str, object] = field(default_factory=dict[str, object])  # for the chat
    asked: set[str] = field(default_factory=set[str])  # the names of the tools that ran there
    staged: bool = False  # the change of a site was made ready
    lost_change: bool = False  # it was before a restart, so the tools of now know nothing of it
    lookups: Lookups = field(default_factory=Lookups)
    commands: bool = True  # whether one can be kept from what the user shut
    runs: Callable[[str], None] = lambda _command: None  # hears each command that may run
    reworded: Callable[[], None] = lambda: None  # hears that the user said more
    checks: Checks | None = None  # judge what goes to the web; none for the owner's own requests
    steps: OperationSteps = field(default_factory=OperationSteps)
    receipts: Receipts = field(default_factory=Receipts)
    _sent: list[str] = field(default_factory=list[str])  # steers sent, by their place
    _taken: int = 0  # of those; what was taken before a restart is in `steers` only
    _from: dict[str, str] = field(default_factory=dict[str, str])  # where a call's result is from
    _context: dict[str, object] = field(default_factory=dict[str, object])
    _checks: threading.Semaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(CHECKS_AT_ONCE)
    )
    _open: dict[str, str] = field(default_factory=dict[str, str])  # tools under way, by question
    # By a number of this server's own: the engine could give two calls one name.
    _judged: dict[str, tuple[Together, str]] = field(
        default_factory=dict[str, tuple[Together, str]]
    )
    _questions: int = 0
    _held: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])  # not begun yet
    # Not begun either, as more calls are to begin with them.
    _coming: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    _calls: dict[str, tuple[str, dict[str, Any]]] = field(
        default_factory=dict[str, tuple[str, dict[str, Any]]]
    )
    _unstarted: list[str] = field(default_factory=list[str])
    _running: dict[str, str] = field(default_factory=dict[str, str])  # begun, no end told yet
    _whole: dict[str, str] = field(default_factory=dict[str, str])  # files read whole, as they were
    _answers: int = 0
    _checkpoint: dict[str, object] | None = None
    _origins: set[str] = field(default_factory=set[str])
    _private: bool = False
    _strict: dict[str, bool] = field(default_factory=dict[str, bool])  # known before a restart
    _written: list[float] = field(default_factory=lambda: [0.0, 0.0])
    _outcomes: dict[str, int] = field(default_factory=dict[str, int])
    _told_at: float = 0.0
    _heard: list[Heard] = field(default_factory=list[Heard])  # not told to the tools there yet
    _handlers: dict[str, Callable[[dict[str, Any]], None]] = field(init=False)

    def __post_init__(self) -> None:
        """Name what answers each kind of line. Any other line ends the request."""
        self._handlers = {
            "model_call": self._model_call,
            "tool_call": self._tool_call,
            "check": self._check,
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
            message = read_json(line)
        except ValueError as exc:
            raise WorkspaceError from exc
        if not isinstance(message, dict):
            raise WorkspaceError
        kind = message.get("type")
        if kind == "hello":
            return None
        if kind == "error" or message.get("request") != self.id:
            log.error("The engine of a web request gave up.")  # why is in a line of its own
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
        self.model.tick()
        for call in _taken(self.model.done):
            self._answered(call)
        for answer in _taken(self.own.spent):
            self._tell({"spent": Spent.from_usage(answer.get("usage")).entry()})
        for ended in _taken(self.tools.results):
            self._tool_ended(*ended)
        for answer in _taken(self.checks.done) if self.checks is not None else ():
            self._may_leave(*answer)
        for line in _taken(self.tools.relayed):
            said = {k: v for k, v in obj(json.loads(line)).items() if k in RELAYED}
            if said:
                self._tell(said)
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
        key = _key(message)
        self.model.cancel(key)
        self.tools.cancel(key)
        waiting = [held for held in (*self._coming, *self._held) if held["id"] == key]
        for held in (self._coming, self._held):
            held[:] = [message for message in held if message["id"] != key]
        judged = [together for together, _ in self._judged.values() if key in together.calls]
        for number in [n for n, (_, held) in self._judged.items() if held == key]:
            del self._judged[number]
        for together in judged[:1]:
            waiting.append(together.calls.pop(key))
            together.refused.pop(key, None)
        for asked in waiting:
            withdrawn = failed(STOPPED, started=False, reason="cancelled")
            self._tool_ended(key, str(asked.get("call") or ""), withdrawn)
        for together in judged[:1]:
            self._begin(together)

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
        usage = obj(answer.get("usage"))
        counts = {k: usage[k] for k in ("prompt_tokens", "completion_tokens") if k in usage}
        self.kept.audit.record(
            "model_call", step=self._answers - 1, seconds=round(call.took, 2), **counts
        )
        self.kept.transcript.assistant(
            self.kept.session, answer, step=self._answers, seconds=call.took, mode="normal"
        )
        timings = obj(answer.get("timings"))
        made, ms = timings.get("predicted_n"), timings.get("predicted_ms")
        if type(made) is int and isinstance(ms, int | float) and ms > 0:
            self._written[0] += made
            self._written[1] += ms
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
        """Start a tool of this server with those that begin together with it, once all are here.

        `HostTools` refuses one this request does not have.

        Raises:
            WorkspaceError: the question is open already, more wait than an engine ever asks, or it
                does not say how many follow.
        """
        self._stop_check()
        key, following = _key(message), message.get("following")
        waiting = [*self._coming, *self._held]
        if key in self._open or any(held["id"] == key for held in waiting):
            raise WorkspaceError
        if len(self._open) + len(waiting) >= MOST_WAITING:
            raise WorkspaceError
        if type(following) is not int or following < 0:
            raise WorkspaceError
        self._coming.append(message)
        if following == 0:
            self._held += self._coming
            self._coming.clear()
            self._start_held()

    def _start_held(self) -> None:
        """Start what waits, but nothing beyond the last look-ups until their results are here."""
        if self.stopping or self.cancelled():
            return
        together, asks = Together(), list[tuple[str, Leaving]]()
        while self._held and not self.lookups.last(len(self._open)):
            message = self._held.pop(0)
            key, name = _key(message), str(message.get("name", ""))
            self._open[key] = name
            self.asked.add(name)
            together.calls[key] = message
            if (sends := self._leaves(name, obj(message.get("args")))) is not None:
                self._questions += 1
                asks.append((str(self._questions), sends))
                self._judged[str(self._questions)] = together, key
        if self.checks is not None and asks:
            self.tools.warm()  # what sends nothing need not wait for the answer
            for number, sends in asks:
                self.checks.ask(number, sends)
        elif together.calls:
            self._begin(together)

    def _leaves(self, name: str, args: dict[str, Any]) -> Leaving | None:
        """Return what a tool is about to send to the web and somebody must judge first."""
        if self.checks is None or name not in self.tools.names or self.lookups.spent():
            return None  # `HostTools.start` refuses the last two
        return leaving(name, args, known(self.events.web_state))

    def _may_leave(self, number: str, refused: Refusal | None) -> None:
        """Note what was said of a tool, and start it once all it begins with were judged."""
        if (judged := self._judged.pop(number, None)) is None or self.stopping:
            return
        together, key = judged
        if refused is not None:
            together.refused[key] = refused
        self._begin(together)

    def _begin(self, together: Together) -> None:
        """Start calls together, but for those refused or withdrawn, once nobody judges any."""
        if any(waiting is together for waiting, _ in self._judged.values()):
            return
        stopped = self.cancelled()
        refused = dict.fromkeys(together.calls, WITHDRAWN) if stopped else {}
        refused.update(together.refused)
        for key, message in together.calls.items():
            if key not in refused:
                self._run(key, message)
        self.tools.begin()
        for key, told in refused.items():
            over = failed(told.text, started=False, reason=told.reason)
            self._tool_ended(key, str(together.calls[key].get("call") or ""), over)

    def _run(self, key: str, message: dict[str, Any]) -> None:
        """Start a tool. An artifact changes only as the engine read it, which it is told here."""
        name, path = str(message.get("name", "")), obj(message.get("args")).get("path")
        read = self._whole.get(str(path)) if name in _AS_READ else None
        call = {**message, "read": read}
        self.tools.start(key, call, self._heard, self.request, self._barred)

    def _barred(self, name: str, acting: bool) -> tuple[str, str]:  # ruff: ignore[boolean-annotated-positional-parameter] - `HostTools.start` calls it
        """Return why a tool may not run now, and the reason in one word; "" when it may."""
        if self.lookups.spent():
            self.kept.capped(name, self.lookups.done)
            return LOOKED_ENOUGH, "blocked"
        return (self.kept.refused(name) if acting else ""), ACTION_LIMIT

    def _check(self, message: dict[str, Any]) -> None:
        """Say whether an edit or command of the engine may begin. The model may be asked.

        Raises:
            WorkspaceError: more questions wait than the engine ever asks at once.
        """
        self._stop_check()
        key, name, args = _key(message), str(message.get("name", "")), obj(message.get("args"))
        if not self._checks.acquire(blocking=False):
            raise WorkspaceError

        def decide() -> None:
            answer: dict[str, object] = {"ok": False, "text": UNCHECKED, "reason": "incomplete"}
            try:
                answer = self._allowed(name, args)
            except Exception:  # the engine waits for a word
                log.exception("What a web request may change could not be checked.")
            finally:
                self._checks.release()
            self._say("checked", id=key, **answer)

        threading.Thread(target=carrying(decide), name="jarvis-web-check", daemon=True).start()

    def _allowed(self, name: str, args: dict[str, Any]) -> dict[str, object]:
        """Return the answer to a check: a yes only once the action has its place."""
        if name not in _CHECKED:  # a name of the sandbox's choosing reaches no log
            return {"ok": False, "text": UNCHECKED, "reason": "incomplete"}
        if name == "run_command" and not self.commands:
            return {"ok": False, "text": UNMASKED, "reason": "blocked"}
        if self.lookups.spent():  # the model need not read the user's words for this
            text, reason = self._barred(name, acting=False)
            return {"ok": False, "text": text, "reason": reason}
        allowed = self.limits.allows(name, args)
        if allowed.get("ok") is not True:
            return allowed
        text, reason = self._barred(name, acting=True)
        if text:
            return {"ok": False, "text": text, "reason": reason}
        if name == "run_command":
            self.runs(str(args.get("command", "")))
        return allowed

    def _tool_ended(self, question: str, call: str, result: dict[str, object]) -> None:
        if (state := result.pop("web_state", None)) is not None:  # a call refused here has none
            self._tell({"web_state": state})
        result.pop("more", None)  # only this server grants it
        typed_there(*self._calls.get(call, ("", {})), result.pop("typed", None))
        began, granted = self._open.pop(question, ""), dict[str, object]()
        origin = self._from[call] = str(result.get("origin", ""))
        if origin != "own":
            origin = self._from[call] = origin if origin in ORIGINS else Origin.WEB.value
            self._origins.add(origin)
            self._private |= origin in _PRIVATE
            # What only this text names is no wish of the user's, for a command's hosts either.
            self._saw(Heard(origin, str(result.get("text", ""))))
        if origin == Origin.WEB and result.get("ok") is True and began not in self.tools.acting:
            name, args = self._calls.get(call, ("", {}))
            if self.lookups.ended(args if name == began else {}):
                self.kept.deepened(self.lookups)
                granted = {"more": dict(self.lookups.more)}
        result |= granted
        if self._checkpoint is not None:  # a restart from now on finds it
            if call:
                obj(self._checkpoint["finished"])[call] = result
            self._save()
        self._say("tool_result", id=question, result=result)
        self._start_held()

    def _saw(self, heard: Heard) -> None:
        """Keep what the request read from outside, for the checks here and those of the tools."""
        take_in(self.request, heard)
        if heard.origin in GIVES_ADDRESSES:
            self._gave(heard.text)
        if heard.text and self.request.heard_text:
            self._heard.append(self.request.heard_text[-1])

    def _gave(self, text: str) -> None:
        """Keep with the chat that the addresses in `text` are given, also where no tool follows."""
        if self.events.web_turn is not None:
            self.events.web_turn.gave(text)

    def _approve(self, message: dict[str, Any]) -> None:
        """Answer for the user, whom nobody asks in Jarvis Web.

        What may run was decided with the offer: a yes goes only to an action of a tool this request
        has. The tool's own checks still come after it, and the engine's edits and commands have
        theirs in `_check`.
        """
        self._stop_check()
        action = obj(message.get("action"))
        ours = action.get("kind") == "remote" and action.get("op") in self.tools.names
        answer = "once" if ours else "deny"
        self._say("approval", id=_key(message), hash=message.get("hash"), answer=answer)

    def _read_results(self, message: dict[str, Any]) -> None:
        self._say("pages", id=_key(message), pages=[])

    # What the page is shown

    def _event(self, message: dict[str, Any]) -> None:
        event = obj(message.get("event"))
        kind = event.get("type")
        if kind == "call":
            self._started(str(event.get("id", "")))
        elif kind == "result":
            self._ended(event)
        elif kind == "context":
            self._meter(event)
        elif kind == "plan":
            rows = [
                {"content": row.get("content"), "status": row.get("status")}
                for row in objs(event.get("entries"))
            ]
            self._tell({"todos": rows})
        elif kind == "progress" and event.get("phase") == "compacting":
            self._show({"kind": "status", "label": COMPACTING["memory_summarizing"]})
        elif kind == "compacted":
            after = {key: event.get(key) for key in ("before", "after", "failed", "trimmed")}
            self._tell({"compacted": {**after, "conversation": event.get("of") == "chat"}})

    def _meter(self, event: dict[str, Any]) -> None:
        used, window = event.get("used"), event.get("window")
        self._context = {"used": used, "window": window, "estimated": self._answers == 0}
        self._tell({"context": self._context})

    def _started(self, key: str) -> None:
        if key not in self._unstarted:  # no call of the model's last answer
            return
        self._unstarted.remove(key)
        name, args = self._calls[key]
        if name in OWN_TOOLS:
            return
        op, args = STEP_NAMES.get(name, name), untyped(name, args)
        if name not in self.tools.names:  # those record their own calls, once checked
            short = {k: v[:LONGEST_ARGUMENT] for k, v in args.items() if isinstance(v, str)}
            told = with_digests(args, HASHED)
            told.update({k: v for k, v in short.items() if k not in HASHED})
            made_up = {} if name in HERE else {"by": ENGINE}  # a tool nobody has: not for the log
            if made_up:  # nor is what the model hid in its arguments
                told = with_digests({k: v for k, v in args.items() if named_plainly(k)}, args)
            self.kept.audit.record("tool_call", op=op, args=told, **made_up)
        self._running[key] = op
        self.steps.call(CallShown(op, args, key))
        self._show(self.steps.event({"event": "tool_call", "op": op, "action": key, "args": args}))

    def _ended(self, event: dict[str, Any]) -> None:
        key, outcome = str(event.get("id", "")), str(event.get("outcome", ""))
        if key not in self._calls:
            return
        name, args = self._calls[key]
        if name in OWN_TOOLS:
            return
        if key in self._unstarted:
            self._started(key)
        self._running.pop(key, None)
        op, ok = STEP_NAMES.get(name, name), outcome == "ok"
        text = str(event.get("text", ""))
        # The text may be cut, so nothing longer than this is known to hold no outside text.
        silent = name == "run_command" and ok and text == _SILENT
        if (origin := READS.get(name)) is not None and not silent:
            self._private = True
            self._origins.add(origin.value)
            heard = Heard(origin.value, text)
            self._saw(read_by_engine(name, heard, args) if ok else heard)
        if name == "read_file" and ok and (whole := obj(event.get("read"))):
            self._whole[str(whole.get("path"))] = str(whole.get("revision"))
        code = how_it_ended(event, outcome)
        self._outcomes[code] = self._outcomes.get(code, 0) + 1
        self.receipts.ended(name, args, code, event.get("exit_code"))
        if name == SITES and ok and args.get("action") not in SITE_LOOKS:
            self.staged, self.lost_change = True, False
        told = self.steps.call(CallShown(op, untyped(name, args), key, text=text, ok=ok))
        about: dict[str, object] = {"op": op, "action": key}
        ended = {"event": _ENDED.get(outcome, "tool_result"), "ok": ok}
        self._show(self.steps.event({**about, **ended}))
        self._show(told)
        self._show(self.steps.event({**about, "event": "tool_outcome", "outcome": code}))
        came = READS[name].value if name in READS else self._from.pop(key, "own")
        shown = Origin.TOOL_STATUS.value if came == "own" else came
        self.kept.transcript.tool_result(self.kept.session, key, name, text, ok=ok, origin=shown)

    def lost(self) -> None:
        """Record of each call that began and never told its end that nobody knows what it did."""
        for key, op in self._running.items():
            self.kept.audit.record("tool_outcome", op=op, action=key[:80], outcome="uncertain")
        self._running.clear()

    def _steered(self, message: dict[str, Any]) -> None:
        ids = message.get("ids")
        fresh = self._sent[self._taken :][: len(ids) if isinstance(ids, list) else 0]
        self._taken += len(fresh)
        if fresh:  # new words may be looked up anew, as the Python agent has it
            self.lookups.done = 0
            self.reworded()
        for words in fresh:
            self.steers.append(words)
            self.request.added(words)
            self.limits.steered()
            self.tools.added(words)
            self._gave(words)
            self.kept.transcript.user(
                self.kept.session, words, origin=Origin.OWNER_SPEECH.value, steering=True
            )
        self._tell({"steered": self._taken})
        self._save()  # the engine's own checkpoint holds them already

    # What is kept

    def _audit(self, message: dict[str, Any]) -> None:
        """Keep a decision of the engine's own, marked as its word; no other event is one."""
        if (made := decision(obj(message.get("event")))) is not None:
            self.kept.audit.record(made[0], by=ENGINE, **made[1])

    def begin(self, resume: Mapping[str, object] | None) -> None:
        """Note, before the engine starts, that it is the one that answers this request."""
        self._checkpoint = dict(resume) if resume else self._fresh(None)
        self.beside = strings(self._checkpoint.get("beside"))
        work = obj(self._checkpoint.get("work"))
        self.receipts.restore(obj(work.get("receipts")))
        self.asked.update(obj(work.get("asked")))
        self.staged = self.lost_change = work.get("staged") is True
        match work.get("lookups"):
            case [int(done), bool(thorough)]:
                self.lookups.done, self.lookups.thorough = done, thorough
        for key, row in obj(work.get("open")).items():
            match row:
                case [str(name), str(raw)]:
                    self._calls[key] = name, _arguments({"arguments": raw})
                    self._unstarted.append(key)
        self._whole.update({path: str(seen) for path, seen in obj(work.get("read")).items()})
        if type(began := work.get("began")) is int:
            self.began = self.tools.setup["began"] = began
        known = obj(self._checkpoint.get("provenance"))
        self.request.lost_sources.update(o for o in known.get("lost", []) if isinstance(o, str))
        self._origins.update(o for o in known.get("outside", []) if isinstance(o, str))
        for heard in objs(self._checkpoint.get("heard")):
            self._saw(heard_again(heard))
        self._strict = {key: True for key in ("private", "pictures") if known.get(key) is True}
        self._save()

    def _fresh(self, state: object) -> dict[str, object]:
        return {"version": ENGINE_CHECKPOINT, "run": self.id, "state": state, "finished": {}}

    def _work(self) -> dict[str, object]:
        """Return what was done so far, for the notes and the steps after a restart."""
        waiting = {key: self._calls[key] for key in self._unstarted}
        return {
            "began": self.began,
            "lookups": [self.lookups.done, self.lookups.thorough],
            "asked": dict.fromkeys(self.asked, True),
            **({"staged": True} if self.staged else {}),
            "receipts": self.receipts.kept(),
            "read": dict(self._whole),
            "open": {key: [name, json.dumps(args)] for key, (name, args) in waiting.items()},
        }

    def _checkpointed(self, message: dict[str, Any]) -> None:
        self._stop_check()
        self._checkpoint = self._fresh(message.get("state"))
        self._save()
        if (question := message.get("id")) is not None:  # an action waits for this
            self._say("saved", id=question)

    def _save(self) -> None:
        if self._checkpoint is not None:
            origins = sorted(self._origins | self.request.outside)
            self._checkpoint["steers"] = list(self.steers)
            self._checkpoint["beside"] = list(self.beside)
            private = self._private or "private" in self._strict
            lost = sorted(self.request.lost_sources)
            self._checkpoint["provenance"] = {
                "outside": origins,
                "private": private,
                **({"lost": lost} if lost else {}),
            }
            self._checkpoint["work"] = self._work()
            # What only outside text names stays so after a restart (`Request.saw` bounds it).
            texts = self.request.heard_text
            self._checkpoint["heard"] = [heard_row(heard) for heard in texts]
            if self.events.checkpoint is not None:
                self.events.checkpoint(dict(self._checkpoint))

    def _finish(self, message: dict[str, Any]) -> str:
        """Return the reply, with what the chat keeps of the request.

        Raises:
            ModelCancelledError: the request was stopped, or its access ended.
        """
        self.tick()
        self.outcome, code = str(message.get("outcome", "")), str(message.get("code", ""))
        self.seen = obj(message.get("proof"))
        self.receipts.wrote |= bool(self.seen.get("changed"))  # before a restart too
        memory = self._remembered(message.get("turn"))
        stopped = self.outcome == "stopped" or code == "revoked"
        if stopped or code in _BROKE:
            if self.events.web_turn is not None and memory is not None:
                how, open_ended = "stopped" if stopped else "failed", objs(message.get("receipts"))
                self.events.web_turn.memory = cut_short(memory, open_ended, how)
            if stopped:
                raise ModelCancelledError
        if self.outcome == "completed":
            reply = str(message.get("reply", ""))
        else:
            reply = without_reply(code, str(message.get("error", "")))
        made, ms = self._written
        stats = {
            "outcomes": self._outcomes,
            **({"tps": made / (ms / 1000)} if made and ms else {}),
        }
        if self._context:
            turns = len(objs(self.chat.get("turns"))) + 1
            stats["context"] = {**self._context, "turns": turns}
        done: dict[str, object] = {"stats": stats}
        self.done = done
        if memory is not None:
            done["memory"] = memory
        if (summary := kept_summary(message.get("chat"), self.chat)) is not None:
            done["summary"] = summary
        return reply

    def _remembered(self, told: object) -> dict[str, Any] | None:
        """Return what the chat keeps of the turn, never without where its text came from."""
        memory = kept_turn(told)
        marks = self._marks(memory or {})
        if memory is not None:
            memory.update(marks)
        if not marks["outside"]:
            return memory
        if memory is not None:
            memory.pop("thought", None)  # it may repeat outside text as Jarvis's own
            if clean_turn_memory(memory) is not None:
                return memory
        return marks  # what cannot be kept must not take them along

    def _marks(self, told: Mapping[str, object]) -> dict[str, object]:
        """Return where the turn's text came from, never less than this server knows itself."""
        seen = self.request.outside | self._origins
        there = sorted(seen - ON_THE_PC_VALUES - REMEMBERED_ORIGINS)
        here = sorted(seen & ON_THE_PC_VALUES)
        outside = origin_name(told.get("outside", ""))
        if there and (not outside or outside in ON_THE_PC_VALUES):
            outside = there[0]
        elif here and outside in {"", Origin.PROCESS.value}:
            outside = here[0]
        elif not outside and seen:
            outside = Origin.PROCESS.value if seen == {REMEMBERED_LISTING} else REMEMBERED
        private = (
            told.get("private") is True
            or self._private
            or "private" in self._strict
            or REMEMBERED_PRIVATE in seen
        )
        marks: dict[str, object] = {"outside": outside, "private": private and bool(outside)}
        return {**marks, **({"pictures": True} if "pictures" in self._strict else {})}

    def close(self, reply: str, change: object) -> str:
        """Hand the reply on, with what the chat keeps and a change to one of the user's sites."""
        self.tick()
        if intent := self.limits.intent():
            obj(self.done["stats"])["intent"] = intent
        site = {"site_change": change} if change else {}
        return (
            self.events.accept(json.dumps({"done": reply, **self.done, **site}).encode()) or reply
        )


def read_by_engine(name: str, heard: Heard, args: Mapping[str, object]) -> Heard:
    """Return what a file tool of the engine printed, a listing's names apart from its text.

    A name a listing shows is no word of a file that names it: the user's own file may be acted
    on by it (as in `grounding.workspace_source`).
    """
    kind = name
    if name == "search_files" and args.get("mode") in {"files", "count"}:
        kind = str(args["mode"])
    if name == "search_files" and "query" not in args:
        kind = "files"
    row = _LISTED.get(kind)
    if row is None or name not in _LISTED:
        return heard
    entries: dict[FileReference, None] = {}
    prose: list[str] = []
    for line in heard.text.split("\n"):  # a name may hold any other line break
        unclear = kind == "search_files" and len(_NAME_ENDS.findall(line)) > 1
        if line == "No entries." or unclear or (found := row.fullmatch(line)) is None:
            prose.append(line)
            continue
        said = found.groupdict()
        path = said.get("path") or said.get("dir") or said.get("link") or said.get("file") or ""
        shown = path if "path" in said else path.rsplit("/", 1)[-1]
        source = STEP_NAMES.get(name, name)
        entries[FileReference(f"{WORKSPACE}/{path}", "", source, WORKSPACE, shown)] = None
        prose.append(said.get("text") or "")
    return heard._replace(listing=True, entries=tuple(entries), prose="\n".join(prose))


def cut_short(turn: dict[str, Any], receipts: list[dict[str, Any]], how: str) -> dict[str, Any]:
    """Return the turn of a request cut short, with the calls that may have done something."""
    open_ended = [f"{r.get('op')} (unconfirmed)" for r in receipts if r.get("certain") is False]
    done = [part for part in (str(turn.get("actions") or ""),) if part]
    named = [*done, *(one for one in open_ended if one not in ", ".join(done))]
    return {**turn, "actions": ", ".join(named), "unfinished": how}


def without_reply(code: str, error: str) -> str:
    """Return what the user reads of a request that failed.

    Raises:
        WorkspaceError: this server started the engine wrongly.
        ModelError: the engine ended early.
    """
    if code == "invalid_start":
        log.error("The engine could not read the request it was given.")
        raise WorkspaceError
    if code == "ended":
        raise ModelError(error)
    if code == "invalid_checkpoint":
        return INTERRUPTED
    if code in {"model", "no_answer", "invalid_response"} or not error:
        return MAINTENANCE
    return error


def _taken[T](waiting: queue.SimpleQueue[T]) -> list[T]:
    """Return what a queue holds now."""
    found = []
    while True:
        try:
            found.append(waiting.get_nowait())
        except queue.Empty:
            return found


def _key(message: Mapping[str, object]) -> str:
    key = message.get("id")
    if not isinstance(key, str) or not 0 < len(key) <= LONGEST_KEY:
        raise WorkspaceError
    return key


def _arguments(function: Mapping[str, object]) -> dict[str, Any]:
    try:
        return obj(read_json(str(function.get("arguments") or "{}").encode()))
    except ValueError:
        return {}


def how_it_ended(event: Mapping[str, object], outcome: str) -> str:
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
