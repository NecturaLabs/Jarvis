"""Run a web request's tools that need the network or the profile, for the server.

The Rust engine answers the request in a sandbox without network. A tool it cannot run itself is
asked of the server, which checks the call and hands it to this program, in a second sandbox of the
same user. Nothing here talks to a model or decides what to do next.

One JSON object per line. The server sends the set-up first, then `{"call": {...}}`,
`{"words": ...}` for what the user added, the answers `watched`, `scoped` and `verified`,
`{"finish": ...}` once the engine has replied, `{"cancel": id}` for one call and `{"stop": true}`
for all. This program writes `ready`, `result`, `finished`, the questions `scope` and `verify`, and
the worker's own lines `alive`, `watch` and `shown_image`.
"""

import base64
import contextlib
import json
import math
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from jarvis import config
from jarvis.agent.calls import think_harder
from jarvis.agent.constants import THINK_HARDER
from jarvis.agent.failures import failure
from jarvis.agent.hooks import audit_args
from jarvis.agent.limits import Limits
from jarvis.agent.longrun import heard_again, take_in
from jarvis.jsonutil import obj, objs
from jarvis.model import ModelCancelledError, StrataModel
from jarvis.operations import ArgumentError, Request, Result, request_scope, validate_args
from jarvis.policy import Origin, Verdict, action_hash, decide
from jarvis_host.app import build, files_boundary
from jarvis_host.media import watch
from jarvis_host.webchat import download, shell, worker
from jarvis_host.webchat.engine_scope import STOPPED
from jarvis_host.webchat.engine_tools import failed
from jarvis_host.webchat.proof import UNFINISHED, WRITERS, Proof
from jarvis_host.webchat.reply_images import ShownImages
from jarvis_host.webchat.site_tools import SiteTools
from jarvis_host.webchat.videos import VideoRelay
from jarvis_host.webchat.web_state import restore_web_state, snapshot_web_state

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.model import Thinking
    from jarvis.operations import Operation, Registry
    from jarvis.pictures import Picture
    from jarvis_host.app import Jarvis
    from jarvis_host.web.found import Found

# The engine has file tools of its own, with other names and arguments than these.
FILE_TOOLS = frozenset({"list_dir", "read_file", "search_files", "write_file"})
# The engine runs these beside its own files and commands, or answers them itself.
ENGINES = FILE_TOOLS | {
    "calculate",
    "no_action",
    "run_command",
    "todo_write",
    "use_tools",
}
# Of these the engine takes the words from here, as its own catalog tells of the user's computer.
SAME_ARGUMENTS = ("calculate", "run_command")
# The engine's own tools by the operation whose setting holds for them too.
THEIRS = {
    "calculate": "calculate",
    "list_dir": "list_files",
    "read_file": "read_file",
    "run_command": "run_command",
    "search_files": "search_files",
    "write_file": "write_file",
}
# What the engine calls a tool whose own name it keeps for itself.
RENAMED = {"remember": "keep_instruction"}
NAMES = {given: name for name, given in RENAMED.items()}
_OTHER_NAMES = re.compile(r"\bremember\b(?= for )")  # where a description sends the model to it
# Where a tool's results come from, if the engine is not told with the result itself.
ORIGINS = {
    "spotify": Origin.SPOTIFY,
    "memory_search": Origin.TRANSCRIPT,
    "search_transcripts": Origin.TRANSCRIPT,
    "see_pictures": Origin.PICTURE,
}
NO_LIMIT_S = 86_400.0


@dataclass(slots=True)
class Clock:
    """How long the current call may take, and whether it or the request was stopped."""

    ends: float = math.inf
    stopped: threading.Event = field(default_factory=threading.Event)
    withdrawn: set[str] = field(default_factory=set[str])  # calls, also ones not begun yet
    call: str = ""

    def over(self) -> bool:
        """Whether the current call must end, by itself or with the request."""
        return self.stopped.is_set() or self.call in self.withdrawn

    def left(self) -> float:
        """Return the seconds the current call still has."""
        return self.ends - time.monotonic()


def origin_of(op: Operation) -> str:
    """Return where an operation's results come from before it says so itself."""
    if op.name in WRITERS:
        return Origin.FILE.value  # so the engine counts it among the changes of the workspace
    known = ORIGINS.get(op.name) or ORIGINS.get(op.name.partition("_")[0])
    return (known or Origin.WEB).value


def definition(op: Operation) -> dict[str, object]:
    """Return what the engine must know of an operation: the fields of its own catalogue."""
    return {
        "schema": {
            "type": "function",
            "function": {
                "name": RENAMED.get(op.name, op.name),
                "description": _OTHER_NAMES.sub(lambda m: RENAMED[m[0]], op.description),
                "parameters": op.parameters,
            },
        },
        "group": "preview" if op.name.startswith("browser_") else "core",
        "effect": op.side_effect,
        "targets": sorted(op.target_args),
        "verbatim": sorted(op.verbatim),
        "origin": origin_of(op),
    }


def data_url(picture: Picture) -> str:
    """Return a picture as the engine and the model take it."""
    return f"data:{picture.mime};base64,{base64.b64encode(picture.data).decode('ascii')}"


@dataclass(slots=True)
class ToolHost:
    """The profile's operations, run one call at a time as the server asks."""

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
            self.proof.event({"event": "web_answer_complete"}, 0)
        self.proof.finish(reply)
        output["notes"] = self.proof.notes()
        output["checked"] = any(check.kind != "command" for check in self.proof.record.checks)
        if message.get("site") is True and self.classes.get("site_manage") != "deny":
            if self.proof.change_check is not None:  # the words may ask for a site nobody staged
                self.proof.change_check(self.request)
            reply = self.sites.deliver(reply, output, verify=lambda: self.verified(reply))
        return {"reply": reply, **output}

    def call(self, given: str, raw: object) -> dict[str, object]:
        """Run one call and return its result; what goes wrong is a result too."""
        name = NAMES.get(given, given)
        op = None if name in ENGINES else self.registry.get(name)
        if op is None or decide(op, name, self.classes).verdict is not Verdict.RUN:
            self.jarvis.audit.record("tool_denied", op=name[:80], reason="not offered")
            return self._answer(Result("Not run: there is no such tool.", ok=False), op)
        try:
            args = validate_args(op, raw)
        except ArgumentError as exc:
            self.jarvis.audit.record("tool_rejected", op=name, reason=str(exc))
            return self._answer(Result(f"Not run: {exc}", ok=False, category="invalid"), op)
        if (refused := self.jarvis.agent.outside_refused(op, args, self.request)) is not None:
            return self._answer(refused, op)
        return self._answer(self._run(op, args), op)

    def _run(self, op: Operation, args: dict[str, Any]) -> Result:
        audit, digest = self.jarvis.audit, action_hash(op.name, args)

        def carried_out() -> Result:
            nonlocal args, digest
            if op.prepare is not None:
                args = op.prepare(dict(args))
                digest = action_hash(op.name, args)
            audit.record("tool_call", op=op.name, args=audit_args(op, args), action=digest)
            if op.side_effect:
                self.request.ran(op.name, args)
            return op.run(args)

        try:
            result = carried_out()
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - reported to the model
            failed = failure(exc, op, args, web=True)
            audit.record(failed.event, op=op.name, action=digest, **failed.fields)
            return failed.result
        entry: dict[str, object] = {
            "event": "tool_result",
            "op": op.name,
            "ok": result.ok,
            "picture": result.picture,
            "caption": result.caption,
        }
        audit.record("tool_result", op=op.name, action=digest, ok=result.ok)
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
        looks = (*((result.look,) if result.look is not None else ()), *result.looks)
        if result.delivered is not None:
            result.delivered(result.text)
        return {
            "ok": result.ok,
            "text": result.text,
            "origin": "own" if result.origin is Origin.TOOL_STATUS else result.origin.value,
            "note": "\n".join(notes),
            **({"reason": result.category} if result.category and not result.ok else {}),
            "acted": result.acted or (result.ok and op is not None and op.side_effect),
            "uncertain": result.uncertain,
            "truncated": result.truncated,
            **({"effort": result.effort} if result.effort else {}),
            "pictures": [data_url(look) for look in looks],
            "web_state": snapshot_web_state(self.found),
        }


@dataclass(slots=True)
class Inbox:
    """What the server sends while this program runs; a reader thread sorts it."""

    clock: Clock
    videos: VideoRelay
    calls: queue.SimpleQueue[dict[str, Any] | None] = field(default_factory=queue.SimpleQueue)
    answers: queue.SimpleQueue[dict[str, Any] | None] = field(default_factory=queue.SimpleQueue)

    def ask(self, question: dict[str, object]) -> dict[str, Any]:
        """Ask the server, and wait for its answer: one question at a time.

        Raises:
            ModelCancelledError: the request ended first.
        """
        worker.emit(question)
        answer = self.answers.get()
        if answer is None:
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
                elif "scoped" in message or "verified" in message:
                    self.answers.put(message)
                else:
                    self.calls.put(message)
        finally:  # the server is gone, or it sent something this program does not understand
            self.clock.stopped.set()
            self.videos.answer(None)
            self.answers.put(None)
            self.calls.put(None)


def _scope(proof: Proof, inbox: Inbox) -> Callable[[Request], str]:
    """Return the check of what the user's words allow, which the server makes for both sides."""

    def decide(_request: Request) -> str:
        scoped = obj(inbox.ask({"scope": 1}).get("scoped"))
        proof.task.clear()
        read = obj(scoped.get("task"))
        proof.task.update({k: v for k, v in read.items() if isinstance(v, str)})
        return str(scoped.get("label", UNFINISHED))

    return decide


def set_up(first: dict[str, Any], request: Request, inbox: Inbox) -> ToolHost:
    """Build the profile's operations for one request, as the Python worker does."""
    cfg = worker.web_config(
        spotify=str(first.get("spotify", "")),
        search_url=str(first.get("search_url", "")),
        vision=first.get("vision") is True,
        videos=first.get("videos") is True,
        limits=first.get("limits"),
        window=worker.served_window(first.get("window")),
        effort=str(first.get("effort", "")),
    )
    proof = Proof(
        files_boundary(cfg),
        root=Path(cfg.files.workspace),
        session="",  # the server keeps the request's record
        run=str(first.get("run_id", "")),
        words=request.typed,
        resume=None,
        recovering=False,
    )
    proof.change_check = _scope(proof, inbox)
    began = first.get("began")
    proof.began = began if type(began) is int else None
    sites = SiteTools(proof, objs(first.get("sites")))
    found = restore_web_state(first.get("web_state", ""))
    # It is never asked: the engine speaks with the model, through the server.
    model = StrataModel(config.ModelConfig(), "", pin_prefix=False)
    kept: list[Registry] = []

    def guarded(registry: Registry) -> Registry:
        """Keep every operation to run here, and leave out of the instructions what is not."""
        whole = proof.registry(registry)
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
            *proof.edits.document_operations(cfg.boundaries.classes),
            sites.operation(),
            download.operation(proof.edits.root, found),
            shell.operation(),  # its words only: the engine runs commands
        ),
        web_owner=first.get("web_owner") is True,
        web_workspace_shell=True,
        mode="normal",
    )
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


def _marked(request: Request, marks: Mapping[str, object]) -> None:
    """Note what the server knows of outside text in the request, also of its earlier turns."""
    outside, first, lost = (
        [str(origin) for origin in found] if isinstance(found := marks.get(key), list) else []
        for key in ("outside", "first", "lost")
    )
    request.outside.update(outside)
    request.first_outside.extend(o for o in first if o not in request.first_outside)
    request.lost_sources.update(lost)


def serve(emit: Callable[[dict[str, object]], None] = worker.emit) -> None:
    """Take the set-up and then calls, until the server's input ends."""
    first = json.loads(sys.stdin.readline())
    worker.log_at(first.get("log_level"))
    clock = Clock()
    videos = VideoRelay()
    watch.RELAY = videos.watch
    inbox = Inbox(clock, videos).listen()
    with request_scope(
        foreign=False,
        words=str(first.get("words", "")),
        time_left=clock.left,
        cancelled=clock.over,
    ) as request:
        host = set_up(first, request, inbox)
        emit({"ready": host.described() if first.get("describe") is True else {}})
        try:
            while (message := inbox.calls.get()) is not None:
                if isinstance(words := message.get("words"), str):
                    request.added(words)
                    host.proof.event({"event": "steered"}, 0)
                    continue
                if "finish" in message:
                    emit({"finished": host.finish(message)})
                    continue
                call = obj(message.get("call"))
                for heard in objs(call.get("heard")):
                    take_in(request, heard_again(heard))
                _marked(request, obj(call.get("marks")))
                seconds = call.get("seconds")
                left = float(seconds) if isinstance(seconds, int | float) else NO_LIMIT_S
                clock.ends = time.monotonic() + left
                clock.call = str(call.get("id", ""))
                if clock.over():  # while it waited its turn
                    result = failed(STOPPED, started=False, reason="cancelled")
                else:
                    result = host.call(str(call.get("name", "")), call.get("args"))
                emit({"result": {"id": call.get("id"), **result}})
        finally:
            host.jarvis.agent.release_operations()


def main() -> None:
    """Serve one request's tools, with a heartbeat, and log as the worker does."""
    worker.log_to_server("web-tools")
    beating = worker.start_heartbeat()
    with contextlib.suppress(BrokenPipeError):
        try:
            serve()
        finally:
            beating.set()


if __name__ == "__main__":
    main()
