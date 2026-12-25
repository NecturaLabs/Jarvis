"""The turn of Jarvis Web in Rust, as a program of its own, and the model server it asks.

For tools and tests. The program is `host-rs/web/examples/turn.rs`: it has the modules of
`jarvis-web` and answers one request. `TurnProgram` follows it as the server follows `jarvis-web`.
`Relay` stands before the model: it notes what is asked and passes it on as it is.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Self, cast, override
from urllib.parse import urlsplit

import httpx

from jarvis.jsonutil import obj, objs, unbroken_json
from jarvis.model import StrataModel, tls_context
from jarvis_host import hostprogram

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Mapping

    from jarvis.model import ChatModel
    from jarvis_host.webchat.steering import Steering

NAME: Final = "jarvis-turn"
PROTOCOL: Final = 1  # as in host-rs/web/examples/turn.rs
BUILT: Final = Path(__file__).parents[1] / "host-rs/target/release/examples/turn"
ENDS_S: Final = 20


def program() -> Path:
    """Return where the program is: the one the environment names, else the release build."""
    return Path(os.environ.get("JARVIS_TURN_PROGRAM", BUILT))


def problem(path: Path) -> str:
    """Return why the program at `path` cannot be used, or ""."""
    return hostprogram.problem(path, NAME, PROTOCOL)


def tools_command(
    toolbox: object, profile: Path, workspace: Path, asked_of: Path | None = None
) -> list[str]:
    """Return the command that starts a request's tools in their sandbox, without its scope.

    `toolbox` says what the sandbox gets, as `turn_front.toolbox` does. `asked_of` is the program
    that says it, when it is another than `program()`.
    """
    asked = {"toolbox": toolbox, "profile": str(profile), "workspace": str(workspace)}
    line = json.dumps(asked) + "\n"
    done = subprocess.run(
        [asked_of or program()], input=line, stdout=subprocess.PIPE, text=True, check=True
    )
    return json.loads(done.stdout)["command"]


@dataclass
class TurnProgram:
    """The program while it answers one request."""

    path: Path
    cancelled: Callable[[], bool] = lambda: False
    steering: Steering | None = None  # what the user adds
    is_lost: bool = False  # a stop kills it, as a server may be killed
    beside: Mapping[str, object] = field(
        default_factory=dict[str, object]
    )  # what is asked for, too
    over: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _adding: threading.Lock = field(default_factory=threading.Lock)
    _process: subprocess.Popen[str] | None = None

    def say(self, what: str, **values: object) -> None:
        """Tell it something."""
        self._write({"say": what, **values})

    def follow(
        self, asked: Mapping[str, object], server: Mapping[str, object]
    ) -> Generator[dict[str, Any]]:
        """Have it answer `asked`, and yield what it says of that up to its last line."""
        with subprocess.Popen(
            [self.path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8"
        ) as process:
            self._process = process
            try:
                self._write({"asked": {**asked, **self.beside}, "server": server})
                threading.Thread(target=self._watch, name="turn-line", daemon=True).start()
                for line in process.stdout or ():
                    said = json.loads(line)
                    if said["say"] == "want":
                        self.say("turn")
                    elif said["say"] != "leaves":
                        yield said
                        self._adds()  # who heard it may have added words
                    if said["say"] == "ended":
                        break
            finally:
                self._close(process)

    def _adds(self) -> None:
        """Pass on what the user has added by now."""
        with self._adding:  # so that all of it is sent once this returns
            for words in self.steering.pending() if self.steering is not None else ():
                self.say("steer", text=words)

    def _write(self, line: Mapping[str, object]) -> None:
        process = self._process
        # It may have ended.
        with self._lock, contextlib.suppress(BrokenPipeError, ValueError):
            if process is not None and process.stdin is not None:
                process.stdin.write(json.dumps(unbroken_json(line)) + "\n")
                process.stdin.flush()

    def _watch(self) -> None:
        while not self.over.wait(0.02):
            self._adds()
            if self.cancelled():
                if self.is_lost and self._process is not None:
                    self._process.kill()
                else:
                    self.say("stop")
                return

    def _close(self, process: subprocess.Popen[str]) -> None:
        self.over.set()
        if process.stdin is not None:
            with self._lock, contextlib.suppress(BrokenPipeError):
                process.stdin.close()
        try:
            process.wait(ENDS_S)
        except subprocess.TimeoutExpired:
            process.kill()


type Asks = Callable[..., dict[str, Any]]


def straight(ask: Asks, messages: list[Any], tools: list[Any], **more: Any) -> dict[str, Any]:  # ruff: ignore[any-type] - passed on
    """Ask, and note nothing."""
    return ask(messages, tools, **more)


class Relay(ThreadingHTTPServer):
    """A model server on loopback that has `model` answer.

    A `StrataModel` is only where the server is: its bytes go on and come back as they are. Any
    other answers by its `chat`. `through` is called with what asks it, and returns the answer that
    this gave: the message, with the counts of the server beside it.
    """

    daemon_threads = True

    def __init__(
        self,
        model: ChatModel,
        through: Callable[..., dict[str, Any]] = straight,
        draft: Callable[[str], None] = lambda _text: None,
        chat: Asks | None = None,
    ) -> None:
        """Serve it from when it is entered. `chat` answers a request in the place of the model.

        `draft` hears the reply as far as it is written, once more with each piece of it.
        """
        super().__init__(("127.0.0.1", 0), _Handler)
        self.model, self.through, self.draft = model, through, draft
        self.chat = chat or (None if isinstance(model, StrataModel) else self._asks)

    @property
    def address(self) -> str:
        """What stands in the settings as the address of the server."""
        model = self.model
        path = urlsplit(model.config.base_url).path if isinstance(model, StrataModel) else "/v1"
        return f"http://127.0.0.1:{self.server_port}{path}"

    def client(self) -> httpx.Client:
        """Return what reaches the real server."""
        model = cast("StrataModel", self.model)
        verify = True if model.tls_ca is None else tls_context(model.tls_ca)
        return httpx.Client(
            transport=model.transport,
            verify=verify,
            timeout=model.config.request_timeout_s,
            trust_env=False,
        )

    def upstream(self, path: str) -> str:
        """Return the address of a path at the real server."""
        base = urlsplit(cast("StrataModel", self.model).config.base_url)
        return f"{base.scheme}://{base.netloc}{path}"

    def _asks(self, asked: dict[str, Any], *, wanted: bool | str) -> dict[str, Any]:
        chat = cast("Asks", self.model.chat)
        return chat(
            asked["messages"],
            asked.get("tools", []),
            require_tool=wanted,
            max_tokens=asked.get("max_tokens"),
            cancelled=lambda: False,
        )

    @override
    def __enter__(self) -> Self:
        threading.Thread(target=self.serve_forever, name="turn-relay", daemon=True).start()
        return self

    @override
    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.shutdown()
        self.server_close()


class _RefusedError(Exception):
    """The server gave no answer, and whoever asked knows it."""


class _Handler(BaseHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        relay, asked = cast("Relay", self.server), json.loads(body)
        choice = asked.get("tool_choice")
        wanted = choice["function"]["name"] if isinstance(choice, dict) else choice == "required"

        def ask(*_args: object, **_more: object) -> dict[str, Any]:
            if relay.chat is None:
                of = {
                    "is_reply": not isinstance(wanted, str),
                    "is_stream": asked.get("stream") is True,
                }
                return self._pass_on(relay, body, **of)
            return self._answer(relay, asked, wanted=wanted)

        # Whoever asked is gone, or was told.
        with contextlib.suppress(_RefusedError, httpx.HTTPError, ConnectionError):
            relay.through(ask, asked["messages"], asked.get("tools", []), require_tool=wanted)

    def _head(self, status: int, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Connection", "close")
        self.end_headers()

    def _pass_on(
        self, relay: Relay, body: bytes, *, is_reply: bool, is_stream: bool
    ) -> dict[str, Any]:
        kept = {"content-type", "authorization", "accept"}
        headers = {name: value for name, value in self.headers.items() if name.lower() in kept}
        headers["Accept-Encoding"] = "identity"
        given, written = Written(), ""
        with (
            relay.client() as client,
            client.stream("POST", relay.upstream(self.path), content=body, headers=headers) as said,
        ):
            usual = "text/event-stream" if is_stream else "application/json"
            self._head(said.status_code, said.headers.get("Content-Type", usual))
            for piece in said.iter_bytes():  # as they are: it is asked for nothing packed
                self.wfile.write(piece)
                self.wfile.flush()
                given.add(piece)
                if is_reply and given.text != written:
                    written = given.text
                    relay.draft(written)
        if not said.is_success:
            raise _RefusedError
        return given.message()

    def _answer(self, relay: Relay, asked: dict[str, Any], *, wanted: bool | str) -> dict[str, Any]:
        chat = cast("Callable[..., dict[str, Any]]", relay.chat)
        try:
            answer = chat(asked, wanted=wanted)
        except Exception as error:
            self._head(400, "application/json")
            self.wfile.write(json.dumps({"error": {"message": str(error)}}).encode())
            raise _RefusedError from error
        message = {
            k: v for k, v in answer.items() if k not in {"finish_reason", "usage", "timings"}
        }
        reason, counts = answer.get("finish_reason", "stop"), ("usage", "timings")
        beside = {name: answer[name] for name in counts if name in answer}
        if not asked.get("stream"):
            self._head(200, "application/json")
            whole = {"choices": [{"message": message, "finish_reason": reason}], **beside}
            self.wfile.write(json.dumps(whole).encode())
            return answer
        if (text := message.get("content")) and not isinstance(wanted, str):
            relay.draft(text)
        calls = [
            call | {"index": index} for index, call in enumerate(message.get("tool_calls") or ())
        ]
        delta = message | ({"tool_calls": calls} if calls else {})
        choices = [{"index": 0, "delta": delta, "finish_reason": reason}]
        self._head(200, "text/event-stream")
        chunk = json.dumps({"choices": choices, **beside})
        self.wfile.write(f"data: {chunk}\n\ndata: [DONE]\n\n".encode())
        return answer


@dataclass
class Written:
    """An answer of a model server, put together from its bytes."""

    text: str = ""
    _line: bytes = b""
    _calls: dict[int, dict[str, Any]] = field(default_factory=dict[int, dict[str, Any]])
    _beside: dict[str, Any] = field(default_factory=dict[str, Any])

    def add(self, piece: bytes) -> None:
        """Take the next bytes."""
        *lines, self._line = (self._line + piece).split(b"\n")
        for line in lines:
            self._take(line)

    def message(self) -> dict[str, Any]:
        """Return the message, with the counts beside it."""
        self._take(self._line)
        self._line = b""
        calls = [self._calls[index] for index in sorted(self._calls)]
        return {"role": "assistant", "content": self.text, "tool_calls": calls, **self._beside}

    def _take(self, line: bytes) -> None:
        try:
            said = obj(json.loads(line.removeprefix(b"data:")))
        except ValueError:
            return  # an empty line, a comment or the end
        self._beside |= {k: said[k] for k in ("usage", "timings") if isinstance(said.get(k), dict)}
        for choice in objs(said.get("choices")):
            part = obj(choice.get("delta")) or obj(choice.get("message"))
            self.text += str(part.get("content") or "")
            self._called(objs(part.get("tool_calls")))

    def _called(self, parts: Iterable[Mapping[str, Any]]) -> None:
        for at, part in enumerate(parts):
            index = part.get("index", at)
            empty = {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
            call, function = self._calls.setdefault(index, empty), obj(part.get("function"))
            call["id"] = part.get("id") or call["id"]
            call["function"]["name"] += str(function.get("name") or "")
            call["function"]["arguments"] += str(function.get("arguments") or "")
