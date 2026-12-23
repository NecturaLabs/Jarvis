"""Run a web request's tools that need the network or the profile, for the server.

The Rust engine answers the request in a sandbox without network. A tool it cannot run itself is
asked of the server, which checks the call and hands it to this program, in a second sandbox of the
same user. Nothing here talks to a model or decides what to do next.

One JSON object per line. The server sends the set-up first, then `{"call": {...}}`,
`{"words": ...}` for what the user added, the answers `watched`, `scoped`, `verified` and `left`,
`{"fetched": ...}` for a download that it made itself, `{"finish": ...}` once the engine has
replied, `{"cancel": id}` for one call and `{"stop": true}` for all. This program writes `ready`,
`result`, `finished`, the questions `scope`, `verify` and `leaves`, and the lines `alive`, `watch`
and `shown_image`.

Calls run in the order they come, one at a time. Only neighbouring look-ups run side by side, as
they do in the Python agent.
"""

import contextlib
import contextvars
import json
import math
import queue
import re
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Self

from jarvis import config, contract, operationdata
from jarvis.agent.calls import think_harder
from jarvis.agent.constants import MAX_SIDE_BY_SIDE, THINK_HARDER
from jarvis.agent.limits import Limits
from jarvis.agent.longrun import heard_again, take_in
from jarvis.callgate import ApprovedCall
from jarvis.failures import audit_args, failure
from jarvis.jsonutil import obj, objs
from jarvis.model import ModelCancelledError, StrataModel
from jarvis.operations import (
    ArgumentError,
    Request,
    Result,
    inert,
    request_scope,
    validate_args,
)
from jarvis.policy import GIVES_ADDRESSES, Origin, Verdict, action_hash, decide
from jarvis.redact import typed_how
from jarvis_host import enginelink
from jarvis_host.app import build, files_boundary
from jarvis_host.media import watch
from jarvis_host.webchat import childio, download, shell, webconfig
from jarvis_host.webchat.proof import UNFINISHED, WRITERS, Proof
from jarvis_host.webchat.reply_images import ShownImages
from jarvis_host.webchat.sandbox import TOOL_PROGRAM
from jarvis_host.webchat.site_tools import SiteTools
from jarvis_host.webchat.videos import VideoRelay
from jarvis_host.webchat.web_state import restore_web_state, snapshot_web_state
from jarvis_host.webchat.webfilter import NO_WEB

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from jarvis.model import Thinking
    from jarvis.operations import Operation, Registry
    from jarvis_host.app import Jarvis
    from jarvis_host.web.found import Found

_WEB: Final[dict[str, Any]] = operationdata.INDEX["web"]
# The engine has file tools of its own, with other names and arguments than these.
FILE_TOOLS = frozenset({"list_dir", "read_file", "search_files", "write_file"})
# The engine runs these beside its own files and commands, or answers them itself.
ENGINES = frozenset[str](_WEB["engine_has"])
# Its tools of the same name do what a guide asks of these. `files` also needs the other two: it
# explains the arguments of the tools here, so the engine is never sent to it.
GUIDED = ("read_file", "write_file")
# Of these the engine takes the words from here, as its own catalog tells of the user's computer.
SAME_ARGUMENTS: Final[list[str]] = _WEB["takes_words_of"]
# The groups of `[tools]` that the Rust program may do in this sandbox.
GROUPS = ("web", "web_answers", "artifacts", "documents")
GATE = "gate"  # and what says that it is asked beside the gate here
# The engine's own tools by the operation whose setting holds for them too.
THEIRS: Final[dict[str, str]] = _WEB["engine_calls"]
# What the engine calls a tool whose own name it keeps for itself.
RENAMED: Final[dict[str, str]] = _WEB["renamed"]
NAMES = {given: name for name, given in RENAMED.items()}
_OTHER_NAMES = re.compile(r"\bremember\b(?= for )")  # where a description sends the model to it
# Where a tool's results come from, if the engine is not told with the result itself.
ORIGINS = {name: Origin(origin) for name, origin in _WEB["origins"].items()}
# Why a call never ran that may be made as it is once the file was read, or read again.
_READ_FIRST = frozenset({"incomplete", "stale"})
NO_LIMIT_S = 86_400.0
SAID: Final = contract.TEXTS["tools"]
STOPPED: Final[str] = contract.GATE["web"]["refused"]["cancelled"]


@dataclass(frozen=True, slots=True)
class Timed:
    """A call and when its time is up."""

    call: str = ""
    ends: float = math.inf


# The look-up that runs in this context, beside others.
_BESIDE: contextvars.ContextVar[Timed | None] = contextvars.ContextVar("beside", default=None)


@dataclass(slots=True)
class Clock:
    """How long a call may take, and whether it or the request was stopped."""

    alone: Timed = field(default_factory=Timed)  # the call that runs by itself
    stopped: threading.Event = field(default_factory=threading.Event)
    withdrawn: set[str] = field(default_factory=set[str])  # calls, also ones not begun yet

    def _now(self) -> Timed:
        return _BESIDE.get() or self.alone

    def over(self) -> bool:
        """Whether the call that asks must end, by itself or with the request."""
        return self.stopped.is_set() or self._now().call in self.withdrawn

    def left(self) -> float:
        """Return the seconds the call that asks still has."""
        return self._now().ends - time.monotonic()


def failed(text: str, *, started: bool, reason: str = "denied") -> dict[str, Any]:
    """Return the result of a call that did not run, or of which nobody knows what it did."""
    return {
        "ok": False,
        "started": started,
        "uncertain": started,
        "reason": reason,
        "text": text,
        "origin": "own",
    }


def origin_of(op: Operation) -> str:
    """Return where an operation's results come from before it says so itself."""
    if op.name in WRITERS:
        return Origin.FILE.value  # so the engine counts it among the changes of the workspace
    known = ORIGINS.get(op.name) or ORIGINS.get(op.name.partition("_")[0])
    return (known or Origin.WEB).value


def definition(op: Operation) -> dict[str, object]:
    """Return what the engine must know of an operation, under the name the engine has for it."""
    group = "preview" if op.name.startswith("browser_") else "core"
    said = replace(
        op,
        name=RENAMED.get(op.name, op.name),
        description=_OTHER_NAMES.sub(lambda m: RENAMED[m[0]], op.description),
    )
    return {**enginelink.definition(said, origin_of(op), group), "concurrent": op.concurrent}


def _guides(op: Operation) -> Operation:
    """Return `read_skill` without the guide to the file tools the engine does not have."""
    names = op.parameters["properties"]["name"]
    kept = [name for name in names["enum"] if name not in _WEB["without_guides"]]
    properties = {**op.parameters["properties"], "name": {**names, "enum": kept}}
    return replace(op, parameters={**op.parameters, "properties": properties})


@dataclass(frozen=True, slots=True)
class Refused:
    """A call that does not run, and the result it has all the same."""

    op: Operation | None
    result: Result


type Decided = ApprovedCall | Refused


@dataclass(slots=True)
class ToolHost:
    """The profile's operations, run as the server asks. `lock` is over all but a call's work."""

    jarvis: Jarvis
    registry: Registry  # the web chat's operations, with the web's own guards around them
    classes: Mapping[str, str]
    found: Found
    request: Request
    clock: Clock
    proof: Proof
    sites: SiteTools
    shown: ShownImages = field(default_factory=ShownImages)
    verified: Callable[[str], bool] = lambda _reply: False
    introduced: set[str] = field(default_factory=set[str])
    limits: Limits = field(default_factory=Limits)  # how hard the model may think
    thinking: Thinking | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def beside(self, given: str) -> bool:
        """Whether a call of this tool may run beside its neighbours."""
        op = self.registry.get(NAMES.get(given, given))
        return op is not None and op.concurrent and op.name not in ENGINES

    def described(self) -> dict[str, object]:
        """Return the instructions and tools of a request, for the server to give the engine."""
        ops = [
            op
            for name in self.registry.names()
            if name not in ENGINES
            and (op := self.registry.get(name)) is not None
            and decide(op, op.name, self.classes).verdict is Verdict.RUN
            and (op.offered is None or op.offered())
        ]
        described = {op.name: op.description for op in map(self.registry.get, SAME_ARGUMENTS) if op}
        return {
            "prompt": self.jarvis.agent.instructions(),
            "tools": [definition(op) for op in ops],
            "described": described,
            "without": {theirs: True for name, theirs in THEIRS.items() if self._denied(name)},
        }

    def _denied(self, name: str) -> bool:
        op = self.registry.get(name)
        return op is None or decide(op, name, self.classes).verdict is not Verdict.RUN

    def finish(self, message: dict[str, Any]) -> dict[str, object]:
        """Return the reply as `SiteTools.deliver` leaves it, with the change to a site it holds.

        `notes` is what the user is told of the work of the tools here.
        """
        reply, output = str(message.get("finish", "")), dict[str, object]()
        if message.get("complete") is True:
            self.proof.complete = True
        self.proof.finish()
        output["notes"] = self.proof.notes()
        output["checked"] = bool(self.proof.record.checks)
        if message.get("site") is True and self.classes.get("site_manage") != "deny":
            if self.proof.change_check is not None:  # the words may ask for a site nobody staged
                self.proof.change_check(self.request)
            reply = self.sites.deliver(reply, output, verify=lambda: self.verified(reply))
        return {"reply": reply, **output}

    def decide(self, given: str, raw: object, read: str = "") -> Decided:
        """Decide one call and log it; `carry_out` runs it. What goes wrong is a result too.

        `read` is the revision at which the engine read all of the file the call changes.
        """
        name = NAMES.get(given, given)
        op = None if name in ENGINES else self.registry.get(name)
        if self.clock.over():
            return Refused(op, Result(STOPPED, ok=False, category="cancelled"))
        with self.lock:
            admitted = self._admitted(name, op, raw)
        if isinstance(admitted, Result):
            return Refused(op, admitted)
        op, args = admitted
        if read:
            self.proof.edits.read_by_engine(str(args.get("path", "")), read)
        digest = action_hash(op.name, args)
        try:
            args = args if op.prepare is None else op.prepare(dict(args))
            digest = action_hash(op.name, args)
            self.jarvis.audit.record(
                "tool_call", op=op.name, args=audit_args(op, args), action=digest
            )
            if op.side_effect:
                self.request.ran(op.name, args)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - reported to the model
            return Refused(op, self._failed(exc, op, args, digest))
        return ApprovedCall(op, args, digest)

    def carry_out(self, decided: Decided) -> dict[str, object]:
        """Run a call that was allowed, unless it must end by now, and return its result."""
        if self.clock.over():  # while others were decided, or while it waited its turn
            if isinstance(decided, ApprovedCall):
                op, digest = decided.op.name, decided.digest
                self.jarvis.audit.record("tool_result", op=op, action=digest, ok=False)
            return failed(STOPPED, started=False, reason="cancelled")
        result = decided.result if isinstance(decided, Refused) else self._run(decided)
        with self.lock:
            return self._answer(result, decided.op)

    def _admitted(
        self, name: str, op: Operation | None, raw: object
    ) -> tuple[Operation, dict[str, Any]] | Result:
        """Return what runs, with its arguments, or why nothing does."""
        if op is None or decide(op, name, self.classes).verdict is not Verdict.RUN:
            self.jarvis.audit.record("tool_denied", op=name[:80], reason="not offered")
            return Result(SAID["unknown"], ok=False)
        try:
            args = validate_args(op, raw)
        except ArgumentError as exc:
            self.jarvis.audit.record("tool_rejected", op=name, reason=str(exc))
            return Result(f"Not run: {exc}", ok=False, category="invalid")
        refused = self.jarvis.agent.outside_refused(op, args, self.request)
        return (op, args) if refused is None else refused

    def _failed(self, exc: Exception, op: Operation, args: dict[str, Any], digest: str) -> Result:
        failed = failure(exc, op, args, web=True)
        self.jarvis.audit.record(failed.event, op=op.name, action=digest, **failed.fields)
        return failed.result

    def _run(self, call: ApprovedCall) -> Result:
        audit, op, args, digest = self.jarvis.audit, call.op, call.args, call.digest
        try:
            result = op.run(args)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - reported to the model
            return self._failed(exc, op, args, digest)
        entry: dict[str, object] = {
            "event": "tool_result",
            "op": op.name,
            "ok": result.ok,
            "picture": result.picture,
            "caption": result.caption,
        }
        audit.record("tool_result", op=op.name, action=digest, ok=result.ok)
        with self.lock:
            self.shown.record(entry)
        if op.name != THINK_HARDER:
            return result
        result, harder = think_harder(result, self.thinking, self.limits.raised)
        if harder is not None:
            self.thinking = harder
            audit.record("thinking_raised", effort=harder.effort, tokens=harder.tokens)
        return replace(result, effort=harder.effort if harder is not None else "")

    def _answer(self, result: Result, op: Operation | None) -> dict[str, object]:
        """Return a result as the server takes it, with the tool's first note once a request."""
        notes = [result.note] if result.note else []
        if op is not None and result.ok and op.first_note and op.name not in self.introduced:
            self.introduced.add(op.name)
            notes.append(op.first_note)
        if result.delivered is not None:
            # As the engine shows it: it cuts what is longer.
            result.delivered(inert(result.text[: self.limits.tool_text_chars]))
        told = enginelink.told(result, op, notes)
        if not result.ok and result.category in _READ_FIRST:
            told["retry"] = True
        return told


@dataclass(slots=True)
class Inbox:
    """What the server sends while this program runs; a reader thread sorts it."""

    clock: Clock
    videos: VideoRelay
    calls: queue.SimpleQueue[dict[str, Any] | None] = field(default_factory=queue.SimpleQueue)
    answers: queue.SimpleQueue[dict[str, Any] | None] = field(default_factory=queue.SimpleQueue)
    _asking: threading.Lock = field(default_factory=threading.Lock)

    def ask(self, question: dict[str, object]) -> dict[str, Any]:
        """Ask the server, and wait for its answer: one question at a time.

        Raises:
            ModelCancelledError: the request ended first.
        """
        with self._asking:
            childio.emit(question)
            answer = self.answers.get()
        if answer is None:
            self.answers.put(None)  # for whoever asks next
            raise ModelCancelledError
        return answer

    def listen(self) -> Self:
        """Read on a thread of its own until the server's input ends."""
        threading.Thread(target=self._read, name="jarvis-tool-inbox", daemon=True).start()
        return self

    def _read(self) -> None:
        try:
            for line in sys.stdin:
                message = json.loads(line)
                if "watched" in message:
                    self.videos.answer(message["watched"])
                elif message.get("stop") is True:
                    self.clock.stopped.set()
                elif "cancel" in message:
                    self.clock.withdrawn.add(str(message["cancel"]))
                elif not message.keys().isdisjoint({"scoped", "verified", "left"}):
                    self.answers.put(message)
                else:
                    self.calls.put(message)
        finally:  # the server is gone, or it sent something this program does not understand
            self.clock.stopped.set()
            self.videos.answer(None)
            self.answers.put(None)
            self.calls.put(None)


def leaves(inbox: Inbox, addresses: Sequence[str]) -> list[str]:
    """Ask the server which of these addresses may not be reached, and why ("" for one that may)."""
    whys = inbox.ask({"leaves": list(addresses)}).get("left")
    if isinstance(whys, list) and len(whys) == len(addresses):
        return [why if isinstance(why, str) else NO_WEB for why in whys]
    return [NO_WEB] * len(addresses)


def _scope(proof: Proof, inbox: Inbox) -> Callable[[Request], str]:
    """Return the check of what the user's words allow, which the server makes for both sides."""

    def decide(_request: Request) -> str:
        scoped = obj(inbox.ask({"scope": 1}).get("scoped"))
        proof.task.clear()
        read = obj(scoped.get("task"))
        proof.task.update({k: v for k, v in read.items() if isinstance(v, str)})
        return str(scoped.get("label", UNFINISHED))

    return decide


def program(groups: object) -> config.ToolsConfig | None:
    """Return what the Rust tool program does here, or None when this sandbox has none.

    `groups` names those of `GROUPS` that the settings give it, and `GATE`. It writes the reports
    in any case. Spotify stays with Python: the program may be saving a renewed login, and with
    this sandbox it would end in the middle of that.
    """
    if not Path(TOOL_PROGRAM).is_file():
        return None
    given = groups if isinstance(groups, list) else []
    chosen = {name: "rust" for name in GROUPS if name in given}
    if GATE in given:
        chosen[GATE] = "compare"
    return config.ToolsConfig.without_program().model_copy(
        update={**chosen, "program": TOOL_PROGRAM}
    )


def set_up(first: dict[str, Any], request: Request, inbox: Inbox) -> ToolHost:
    """Build the profile's operations for one request."""
    cfg = webconfig.web_config(
        spotify=str(first.get("spotify", "")),
        search_url=str(first.get("search_url", "")),
        vision=first.get("vision") is True,
        videos=first.get("videos") is True,
        limits=first.get("limits"),
        window=webconfig.served_window(first.get("window")),
        effort=str(first.get("effort", "")),
        tools=program(first.get("in_rust")),
    )
    proof = Proof(
        files_boundary(cfg),
        root=Path(cfg.files.workspace),
        run=str(first.get("run_id", "")),
        words=request.typed,
    )  # the server keeps what the request leaves to do
    proof.change_check = _scope(proof, inbox)
    began = first.get("began")
    proof.began = began if type(began) is int else None
    sites = SiteTools(
        proof,
        objs(first.get("sites")),
        str(first.get("chat_site", "")),
        went_on=first.get("chat_went_on") is not False,
    )
    found = restore_web_state(first.get("web_state", ""))
    found.leaves = lambda addresses: leaves(inbox, addresses)
    # It is never asked: the engine speaks with the model, through the server.
    model = StrataModel(config.ModelConfig(), "", pin_prefix=False)
    kept: list[Registry] = []

    def guarded(registry: Registry) -> Registry:
        """Keep every operation to run here, and leave out of the instructions what is not."""
        whole = proof.registry(registry)
        if read := whole.get("read_skill"):
            whole = whole.with_replaced([_guides(read)])
        kept.append(whole)
        return whole.without(FILE_TOOLS)

    jarvis = build(
        cfg,
        via="web",
        session="web",
        model_client=model,
        web_found=found,
        web_registry=guarded,
        additional=(
            *proof.edits.document_operations(cfg.boundaries.classes, cfg.tools),
            sites.operation(),
            download.operation(proof.edits.root, found),
            shell.operation(),  # its words only: the engine runs commands
        ),
        web_owner=first.get("web_owner") is True,
        web_workspace_shell=True,
        web_elsewhere=[name for name in GUIDED if cfg.boundaries.classes.get(name) != "deny"],
        mode="normal",
    )
    # The server keeps the chat's transcript. A search of earlier chats leaves this one out.
    jarvis.agent.memory.session = str(first.get("session", ""))
    return ToolHost(
        jarvis,
        kept[-1],
        cfg.boundaries.classes,
        found,
        request,
        inbox.clock,
        proof,
        sites,
        verified=lambda reply: inbox.ask({"verify": reply}).get("verified") is True,
        limits=(limits := Limits.of(cfg.chat, cfg.strata.context)),
        thinking=limits.thinking,
    )


@dataclass(slots=True)
class Calls:
    """Runs what the server asks for, and says what came of it."""

    host: ToolHost
    request: Request
    clock: Clock
    emit: Callable[[dict[str, object]], None]
    pool: ThreadPoolExecutor
    wake: Callable[[], None]  # ends the wait for the next message
    _marks: dict[str, Any] = field(default_factory=dict[str, Any])  # as last noted
    _under_way: set[Future[None]] = field(default_factory=set[Future[None]])
    # Look-ups that begin together, by context, until the last one of them is decided.
    _decided: list[tuple[contextvars.Context, str, Decided]] = field(
        default_factory=list[tuple[contextvars.Context, str, Decided]]
    )

    def settle(self) -> None:
        """Wait for the look-ups under way.

        What they raised, which is no tool's failure, is raised here.
        """
        ended, self._under_way = wait(self._under_way).done, set()
        for one in ended:
            one.result()

    def run(self, call: dict[str, Any]) -> None:
        """Run a call after those before it, or begin a look-up beside its neighbours.

        `following` calls come after it that begin together with it: none of them runs before all
        are decided, so what one of them reads never counts against another.
        """
        beside = self.host.beside(str(call.get("name", "")))
        heard, marks = objs(call.get("heard")), obj(call.get("marks"))
        if not beside:  # an action ends whatever group came before it
            self.begin()
        if not beside or heard or marks != self._marks:  # a look-up under way may be reading them
            self.settle()
        for row in heard:
            take_in(self.request, text := heard_again(row))
            if text.origin in GIVES_ADDRESSES:
                self.host.found.given.from_work(text.text)
        if marks != self._marks:
            _marked(self.request, marks)
            self._marks = marks
        seconds = call.get("seconds")
        left = float(seconds) if isinstance(seconds, int | float) else NO_LIMIT_S
        timed = Timed(str(call.get("id", "")), time.monotonic() + left)
        context = contextvars.copy_context()
        if beside:
            context.run(_BESIDE.set, timed)
        else:
            self.clock.alone = timed
        question = str(call.get("id", ""))
        name, read = str(call.get("name", "")), str(call.get("read") or "")
        decided = context.run(self.host.decide, name, call.get("args"), read)
        if not beside:
            self._answered(question, decided, call)
            return
        self._decided.append((context, question, decided))
        if not call.get("following"):
            self.begin()

    def begin(self) -> None:
        """Begin the look-ups that are decided, side by side."""
        decided, self._decided = self._decided, []
        for context, question, one in decided:
            look_up = self.pool.submit(context.run, self._answered, question, one)
            self._under_way.add(look_up)
            look_up.add_done_callback(self._failed)

    def _failed(self, look_up: Future[None]) -> None:
        """End the program if a look-up has no result to tell, as a fault in any call does."""
        if look_up.exception() is not None:
            self.clock.stopped.set()
            self.wake()

    def _answered(
        self, question: str, decided: Decided, action: Mapping[str, Any] = MappingProxyType({})
    ) -> None:
        result = self.host.carry_out(decided)
        with self.host.lock:  # the server keeps the state it is told last
            state = snapshot_web_state(self.host.found)
            how = typed_how(str(action.get("name", "")), obj(action.get("args")))
            self.emit({"result": {"id": question, **result, **how, "web_state": state}})


def _marked(request: Request, marks: Mapping[str, object]) -> None:
    """Note what the server knows of outside text in the request, also of its earlier turns."""
    outside, first, lost = (
        [str(origin) for origin in found] if isinstance(found := marks.get(key), list) else []
        for key in ("outside", "first", "lost")
    )
    request.outside.update(outside)
    request.first_outside.extend(o for o in first if o not in request.first_outside)
    request.lost_sources.update(lost)


def serve(emit: Callable[[dict[str, object]], None] = childio.emit) -> None:
    """Take the set-up and then calls, until the server's input ends."""
    first = json.loads(sys.stdin.readline())
    childio.log_at(first.get("log_level"))
    clock = Clock()
    videos = VideoRelay()
    watch.RELAY = videos.watch
    inbox = Inbox(clock, videos).listen()
    with (
        request_scope(
            foreign=False,
            words=str(first.get("words", "")),
            time_left=clock.left,
            cancelled=clock.over,
        ) as request,
        ThreadPoolExecutor(MAX_SIDE_BY_SIDE, thread_name_prefix="jarvis-lookup") as pool,
    ):
        host = set_up(first, request, inbox)
        calls = Calls(host, request, clock, emit, pool, wake=lambda: inbox.calls.put(None))
        emit({"ready": host.described() if first.get("describe") is True else {}})
        try:
            while (message := inbox.calls.get()) is not None:
                if "call" in message:
                    calls.run(obj(message["call"]))
                    continue
                calls.settle()
                if isinstance(words := message.get("words"), str):
                    request.added(words)
                    host.proof.words_added()
                elif fetched := obj(message.get("fetched")):
                    host.proof.fetched(str(fetched.get("path", "")), str(fetched.get("how", "")))
                elif "finish" in message:
                    emit({"finished": host.finish(message)})
            calls.settle()
        finally:
            pool.shutdown()  # nothing may still use what is released now
            host.jarvis.agent.release_operations()


def main() -> None:
    """Serve one request's tools, with a heartbeat, and log to the server."""
    childio.log_to_server("web-tools")
    beating = childio.start_heartbeat()
    with contextlib.suppress(BrokenPipeError):
        try:
            serve()
        finally:
            beating.set()


if __name__ == "__main__":
    main()
