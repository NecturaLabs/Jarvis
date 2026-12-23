"""Answers a request with the turn in Rust, in place of `EngineSandbox.reply`.

The program is `host-rs/web/examples/turn.rs`. It says in lines of JSON what happens, and this
passes each on as the Python server would have it.
"""

import base64
import contextlib
import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

import certifi
import PIL
import pytest

import jarvis_host
from jarvis import contract, logfiles
from jarvis.config import Config
from jarvis.jsonutil import unbroken_json
from jarvis.model import ModelCancelledError, ModelError, StrataModel
from jarvis_host.hostprogram import log_level
from jarvis_host.webchat import engine, filterswitch, steps, verification
from jarvis_host.webchat.engine_shut import Shut
from jarvis_host.webchat.reply_images import clean_reply_image
from jarvis_host.webchat.sandbox import Sandbox, find_agent_browser
from jarvis_host.webchat.toolhost import GATE, GROUPS
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

    from jarvis.pictures import Picture
    from jarvis_host.webchat.engine import EngineSandbox
    from jarvis_host.webchat.engine_sandbox import Prepared
    from jarvis_host.webchat.steering import Steering
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.web_state import WebTurn
    from jarvis_host.webchat.workspaces import Workspaces

HOST = Path(__file__).parents[1] / "host-rs"
PROGRAM = Path(os.environ.get("JARVIS_TURN_PROGRAM", HOST / "target/debug/examples/turn"))
ENDS_S = 20
STOPS_S = 2
LOOK_TOKENS = 64  # for a verdict; a second look has more
# What they are before a test puts its own in their place.
PREPARED, CHAT = engine.prepared, vars(StrataModel)["chat"]


def require_turn() -> None:
    """Skip where the program is not built, unless this run is to test it."""
    if not PROGRAM.is_file():
        why = "build the turn first: cargo build -p jarvis-web --example turn"
        if os.environ.get("JARVIS_NEEDS_SANDBOX"):
            pytest.fail(why)
        pytest.skip(why)


@dataclass
class _Nowhere:
    """In place of `Workspaces` where a request ends before it needs one."""

    folder: Path

    def mount(self, _profile: str) -> Path:
        return self.folder


@dataclass
class _Ask:
    """A request as `EngineSandbox.reply` was given it."""

    sandbox: EngineSandbox
    profile: Path
    model: StrataModel
    history: list[Message]
    words: str
    turn: WebTurn | None
    pictures: Sequence[Picture]
    more: dict[str, Any]
    stats: dict[str, object]

    @property
    def setup(self) -> Sandbox:
        """The server's own. A test that has nothing prepared may give none."""
        setup = cast("Sandbox | None", self.sandbox.setup)
        return setup or Sandbox(cast("Workspaces", _Nowhere(self.profile)))

    @property
    def workspace(self) -> Path:
        return self.setup.workspaces.mount(self.profile.name)

    def asked(self) -> dict[str, object]:
        """What is asked for."""
        turn, more, known = self.turn, self.more, logfiles.current()
        return {
            "profile": str(self.profile),
            "workspace": str(self.workspace),
            "request": (turn.run_id if turn else "") or os.urandom(16).hex(),
            "logged": known.get("request", ""),
            "account": known.get("account", ""),
            "session": more.get("session", ""),
            "words": self.words,
            "history": [
                {
                    "request": user["content"],
                    "reply": reply["content"],
                    "is_stopped": bool(reply.get("stopped")),
                    "memory": reply.get("memory"),
                }
                for user, reply in zip(self.history[::2], self.history[1::2], strict=True)
            ],
            "summary": turn.prior_summary if turn else None,
            "pictures": [
                {"name": one.name, "mime": one.mime, "data": base64.b64encode(one.data).decode()}
                for one in self.pictures
            ],
            "effort": more.get("effort", ""),
            "sees": more.get("vision", False),
            "window": more.get("window"),
            "resume": more.get("resume"),
            "goes_on": bool(turn and turn.recovering),
            "web_state": turn.previous if turn else "",
            "sites": turn.sites if turn else [],
            "is_owner": bool(turn and turn.web_owner),
        }

    def server(self, address: str, ready: Prepared | None) -> dict[str, object]:
        """What this server has. The model is asked at `address`."""
        sandbox, setup, cfg = self.sandbox, self.setup, self.model.config
        limits, thinking, home = setup.limits, cfg.thinking_temperature, Path.home()
        program = [str(sandbox.program), str(Path(PIL.__file__).parent)]
        return {
            "is_usable": sandbox.usable(),
            "engine": {"program": program}
            if ready is None
            else {"command": [ready.command, ready.commands]},
            "tools": engine.worker_command(
                self.profile,
                self.workspace,
                agent_browser=find_agent_browser(setup.agent_browser),
                tool_program=sandbox.tool_program(),
            ),
            "modules": str(Path(jarvis_host.__file__).parents[1]),
            "watches": setup.videos is not None,
            "model": {
                "address": address,
                "key": self.model.api_key,
                "patience_s": cfg.request_timeout_s,
                "connect_s": cfg.request_timeout_s,
                "is_remote": False,
                "certificates": certifi.where(),
            },
            "served": {
                "name": cfg.model,
                "temperature": cfg.temperature,
                "thinking_temperature": None if thinking == "model" else thinking,
                "logit_bias": dict(self.model.logit_bias),
                "efforts": self.model.efforts.table(),
                "patience_s": cfg.request_timeout_s,
            },
            "shown": {
                "private": steps.private_values(),
                "receipt_label": verification.LABEL,
                "receipt": verification.RECEIPT_SENTENCE.pattern,
            },
            "chat": limits.chat,
            "coding": limits.coding,
            "shell_s": limits.shell_s,
            "setup": {
                "in_rust": [
                    name for name in (*GROUPS, GATE) if getattr(sandbox.tools, name) != "python"
                ],
                "spotify": setup.spotify_client_id,
                "search_url": setup.search_url,
                "videos": setup.videos is not None and setup.videos.offered(),
            },
            "log_level": log_level(),
            "filters": str(filterswitch.file()),
            "folders": [str(home), *(str(home / name) for name in (".config", ".state", ".data"))],
        }

    def hear(self, kind: str, value: Any) -> None:  # ruff: ignore[any-type] - what the kind has
        """Pass an event on to whoever listens for it."""
        if kind == "spent":
            before, now = self.stats.get("spent"), Spent(*value)
            self.stats["spent"] = before + now if isinstance(before, Spent) else now
        elif kind == "picture":
            if self.turn is not None and (picture := clean_reply_image(*value)) is not None:
                self.turn.images.append(picture)
        elif kind == "steered" and (steering := self.more.get("steering")) is not None:
            taken, hears = steering.took(value), self.more.get(kind)
            if taken is not None and hears is not None:
                hears(taken)
        elif (hears := self.more.get(kind)) is not None:
            hears(value)

    def ends(self, said: dict[str, Any]) -> str:
        """Return the reply.

        Raises:
            ModelCancelledError: the request was stopped.
            ModelError: there is no engine, or it ended early.
            WorkspaceError: its sandbox could not be made, or no engine says what came out of it.
        """
        if self.turn is not None:
            self.turn.memory, self.turn.summary = said.get("memory"), said.get("summary")
            self.turn.current = said.get("web_state")
            self.turn.site_change = said.get("site_change") or {}
        self.stats.update(said.get("stats") or {})
        match said.get("end"):
            case "reply":
                return said["text"]
            case "stopped":
                raise ModelCancelledError
            case "workspace":
                raise WorkspaceError
            case _ if not self.sandbox.usable():
                msg = "There is no usable engine."
                raise ModelError(msg)
            case _:
                msg = "The engine stopped before finishing."
                raise ModelError(msg)


@contextlib.contextmanager
def _engine(ask: _Ask) -> Generator[Prepared | None]:
    """What a test put in the engine's place, or None for the real one."""
    if engine.prepared is PREPARED:
        yield None
        return
    shut = Shut.of(Config().files.deny, ask.workspace)
    with engine.prepared(ask.sandbox.program, ask.profile, ask.workspace, shut) as ready:
        yield ready


class _Relay(ThreadingHTTPServer):
    """A model server that has the Python class answer, which a test has changed."""

    def __init__(self, model: StrataModel) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.model = model

    def answer(self, asked: dict[str, Any]) -> tuple[int, str, str]:
        choice = asked.get("tool_choice")
        wanted = choice["function"]["name"] if isinstance(choice, dict) else choice == "required"
        messages = asked["messages"]
        is_filter = wanted == "verdict"
        if is_filter:  # A test's model knows the question of its own filters.
            about = json.loads(messages[1]["content"]) | {
                "again": asked["max_tokens"] > LOOK_TOKENS
            }
            wanted, messages = "judge", [{"role": "user", "content": json.dumps(about)}]
        try:
            answer = dict(
                self.model.chat(
                    messages,
                    asked.get("tools", []),
                    require_tool=wanted,
                    max_tokens=asked["max_tokens"],
                    cancelled=lambda: False,
                )
            )
        except ModelCancelledError:
            time.sleep(STOPS_S)  # The request is stopped before it hears more.
            return 400, "application/json", "{}"
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception] - whatever a test raises
            return 400, "application/json", json.dumps({"error": {"message": str(error)}})
        if is_filter:
            answer = _verdict(str(answer["content"]))
        reason = answer.pop("finish_reason", "stop")
        beside = {name: answer.pop(name) for name in ("usage", "timings") if name in answer}
        if not asked.get("stream"):
            choices = [{"message": answer, "finish_reason": reason}]
            return 200, "application/json", json.dumps({"choices": choices, **beside})
        for index, call in enumerate(answer.get("tool_calls") or ()):
            call["index"] = index
        chunk = {"choices": [{"index": 0, "delta": answer, "finish_reason": reason}], **beside}
        return 200, "text/event-stream", f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"


def _verdict(said: str) -> dict[str, Any]:
    """The word of a test's model as the filters in Rust hear it."""
    verdict = next(iter(contract.filters())) if said == "refuse" else said
    call = {"name": "verdict", "arguments": json.dumps({"verdict": verdict})}
    calls = [{"id": "v", "type": "function", "function": call}]
    return {"role": "assistant", "content": None, "tool_calls": calls}


class _Handler(BaseHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        status, kind, body = cast("_Relay", self.server).answer(asked)
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())


@contextlib.contextmanager
def _address(model: StrataModel) -> Generator[str]:
    """Where the model is asked: at its server, or here if a test answers in its place."""
    if vars(StrataModel)["chat"] is CHAT:
        yield model.config.base_url
        return
    with _Relay(model) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()


@dataclass
class _Program:
    """The program while it runs."""

    process: subprocess.Popen[str]
    lock: threading.Lock = field(default_factory=threading.Lock)
    over: threading.Event = field(default_factory=threading.Event)

    def write(self, line: Mapping[str, object]) -> None:
        with self.lock, contextlib.suppress(BrokenPipeError, ValueError):  # it may have ended
            if self.process.stdin is not None:
                self.process.stdin.write(json.dumps(unbroken_json(line)) + "\n")
                self.process.stdin.flush()

    def say(self, what: str) -> None:
        self.write({"say": what})

    def watch(
        self, cancelled: Callable[[], bool], steering: Steering | None, *, is_lost: bool
    ) -> None:
        """Say what the user adds, and that the request is stopped, once it is.

        With `is_lost` the program is killed then, as a server may be.
        """
        while not self.over.wait(0.02):
            for words in steering.pending() if steering is not None else ():
                self.write({"say": "steer", "text": words})
            if cancelled():
                if is_lost:
                    self.process.kill()
                else:
                    self.say("stop")
                return

    def follow(self, ask: _Ask) -> dict[str, Any]:
        """Do what its lines ask for, and return the last one."""
        for line in self.process.stdout or ():
            said = json.loads(line)
            match said["say"]:
                case "want":
                    self.say("turn")
                case "checkpoint":
                    ask.hear("checkpoint", said["state"])
                    self.say("kept")
                case "watch":
                    threading.Thread(
                        target=self._watch, args=(ask, said["call"]), daemon=True
                    ).start()
                case "event":
                    ask.hear(said["kind"], said["value"])
                case "end":
                    return said
        return {}

    def _watch(self, ask: _Ask, call: object) -> None:
        """Watch a video as the server does, until the request is over."""
        videos = ask.setup.videos
        answer = videos.answer(call, ask.workspace, self.over.is_set) if videos else {}
        answer.pop("id", None)
        self.write({"say": "watched", "answer": answer})

    def close(self) -> None:
        self.over.set()
        if self.process.stdin is not None:
            with self.lock, contextlib.suppress(BrokenPipeError):
                self.process.stdin.close()
        try:
            self.process.wait(ENDS_S)
        except subprocess.TimeoutExpired:
            self.process.kill()


def reply(  # ruff: ignore[too-many-parameters] - as `EngineSandbox.reply`
    self: EngineSandbox,
    profile: Path,
    model: StrataModel,
    history: list[Message],
    words: str,
    *,
    cancelled: Callable[[], bool],
    pictures: Sequence[Picture] = (),
    stats: dict[str, object] | None = None,
    web_turn: WebTurn | None = None,
    **more: Any,  # ruff: ignore[any-type] - whatever else a request has
) -> str:
    """Run one request and return its reply. It raises what `EngineSandbox.reply` raises."""
    told = stats if stats is not None else {}
    ask = _Ask(self, profile, model, history, words, web_turn, pictures, more, told)
    with _address(model) as address, _engine(ask) as ready:
        first = {"asked": ask.asked(), "server": ask.server(address, ready)}
        with subprocess.Popen(
            [PROGRAM], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8"
        ) as process:
            program = _Program(process)
            try:
                program.write(first)
                watched = (cancelled, more.get("steering"))
                lost = {"is_lost": bool(more.get("lost"))}
                threading.Thread(
                    target=program.watch, args=watched, kwargs=lost, daemon=True
                ).start()
                said = program.follow(ask)
            finally:
                program.close()
    return ask.ends(said)
