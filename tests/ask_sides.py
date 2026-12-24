"""One request of `jarvisctl -p` in both languages, each with a home and a model server of its own.

The model server is a stand-in on this computer. What is compared is all that a request leaves: what
the model was sent, both streams, the exit code, the audit log, the transcript and the files.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, Self, cast, override

from ctl_cases import NAMED, without_a_library
from frozen_agent import Left, sent
from webchat_engine import PROGRAM

from jarvis_host import toolprogram

if TYPE_CHECKING:
    import signal
    from pathlib import Path

TOOLS = os.environ.get("JARVIS_TOOLS_PROGRAM", str(toolprogram.BUILT))
HANGS_UP = b""  # the server ends the connection without a word
type Answer = dict[str, Any] | bytes | Callable[[Model], object]
LEFT = Left("asked")
KEY = "a-key-of-a-test"
WAIT_S = 30.0
PAUSE_S = 0.4  # between the parts of an answer that is written slowly
# Python writes warnings of its log to the terminal too; the program writes them to the files alone.
LOGGED = re.compile(r"^(WARNING|ERROR) \S+: .*\n", re.MULTILINE)
# What differs from one run to the next, and says nothing of how a request was answered.
VARIES = {"ts", "timestamp", "request_id", "session", "seconds", "rate", "uuid", "parentUuid"}
VARIES |= {"sessionId", "duration_ms", "took_s", "prompt_id", "id", "call", "available", "credit"}


def says(words: str, **more: object) -> dict[str, Any]:
    """An answer of the model in words."""
    return {"content": words, **more}


def calls(*asked: tuple[str, dict[str, object]], words: str = "") -> dict[str, Any]:
    """An answer of the model that calls tools."""
    made = [
        {
            "id": f"call_{at}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        for at, (name, args) in enumerate(asked)
    ]
    return {"content": words, "tool_calls": made}


class Model(ThreadingHTTPServer):
    """A model server that gives its answers in order, and keeps what it was asked."""

    daemon_threads = True

    def __init__(self, answers: list[Answer], state: str = "loaded") -> None:
        """Give `answers`, and say of the model that it is in `state`."""
        super().__init__(("127.0.0.1", 0), _Answers)
        self.answers = list(answers)
        self.state = state
        self.asked: list[dict[str, Any]] = []
        self.is_asked = threading.Event()
        self.goes_on = threading.Event()  # for an answer that waits

    @override
    def handle_error(self, request: object, client_address: object) -> None:
        """Say nothing of one who left."""


@contextmanager
def serving(answers: list[Answer], state: str = "loaded") -> Generator[Model]:
    """A model server for as long as this is open."""
    with Model(answers, state) as model:
        threading.Thread(target=model.serve_forever, args=(0.01,), daemon=True).start()
        try:
            yield model
        finally:
            model.goes_on.set()
            model.shutdown()


class _Answers(BaseHTTPRequestHandler):
    @property
    def _model(self) -> Model:
        return cast("Model", self.server)

    def _give(self, status: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        listed = {
            "data": [{"id": "m", "status": {"value": self._model.state}, "context_length": 40_000}]
        }
        self._give(200, json.dumps(listed).encode())

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.headers["Authorization"] == f"Bearer {KEY}"
        self._model.asked.append(body)
        self._model.is_asked.set()
        answer = self._model.answers.pop(0) if self._model.answers else b"no answer is left"
        if callable(answer):
            answer = cast("dict[str, Any] | bytes", answer(self._model))
        if answer == HANGS_UP:
            self.close_connection = True
            return
        if isinstance(answer, bytes):
            self._give(500, answer)
            return
        if "slowly" in answer:
            self._write_slowly(answer["slowly"])
            return
        why = "tool_calls" if answer.get("tool_calls") else "stop"
        usage = {"prompt_tokens": 1200, "completion_tokens": 20}
        if not body.get("stream"):
            said = {"message": {"role": "assistant", **answer}, "finish_reason": why}
            self._give(200, json.dumps({"choices": [said], "usage": usage}).encode())
            return
        for at, call in enumerate(answer.get("tool_calls", [])):
            call["index"] = at
        events = [
            {"choices": [{"delta": {"role": "assistant", **answer}, "finish_reason": why}]},
            {"choices": [], "usage": usage},
        ]
        lines = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        self._give(200, f"{lines}data: [DONE]\n\n".encode(), "text/event-stream")

    def _write_slowly(self, parts: list[str]) -> None:
        """Send an answer as a model writes it, until nobody reads on."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.close_connection = True
        with suppress(OSError):
            for part in parts:
                event = {"choices": [{"delta": {"role": "assistant", "content": part}}]}
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                time.sleep(PAUSE_S)
            ends = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
            self.wfile.write(f"data: {json.dumps(ends)}\n\ndata: [DONE]\n\n".encode())

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Say nothing."""


@dataclass
class Side:
    """One language with a home of its own."""

    language: str
    root: Path
    checkout: Path  # its folder of Python
    env: dict[str, str] = field(default_factory=dict[str, str])

    @property
    def state(self) -> Path:
        """Where it keeps what it knows."""
        return self.root / "state" / "jarvis-host"

    def make(self, settings: str, port: int, before: Callable[[Self], object]) -> None:
        """Make the home, whose settings name the model server at `port`."""
        for name in (
            "home",
            "config/jarvis-host",
            "state/jarvis-host",
            "data",
            "cache",
            "runtime",
            "bin",
        ):
            (self.root / name).mkdir(mode=0o700, parents=True)
        # No service of the user's own is ever asked.
        control = self.root / "bin" / "systemctl"
        control.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
        control.chmod(0o700)
        with (self.root / "config/jarvis-host/config.toml").open("w", encoding="utf-8") as out:
            out.write(f'[model]\nbase_url = "http://127.0.0.1:{port}/v1"\n{settings}')
        key = self.state / "strata.env"
        key.write_text(f"STRATA_API_KEY={KEY}\n", encoding="utf-8")
        key.chmod(0o600)
        self.env = {
            "HOME": f"{self.root}/home",
            "XDG_CONFIG_HOME": f"{self.root}/config",
            "XDG_STATE_HOME": f"{self.root}/state",
            "XDG_DATA_HOME": f"{self.root}/data",
            "XDG_CACHE_HOME": f"{self.root}/cache",
            "XDG_RUNTIME_DIR": f"{self.root}/runtime",
            "PATH": f"{self.root}/bin:/usr/bin",
            "PIPEWIRE_REMOTE": "/nonexistent",
            "PULSE_SERVER": "unix:/nonexistent",
            "LANG": "C.UTF-8",
            "JARVIS_ASK_RUST": "1",
        }
        before(self)

    def start(self, *words: str, stdin: int = subprocess.DEVNULL) -> subprocess.Popen[bytes]:
        """Start `jarvisctl` with these words."""
        command = [NAMED, "command", str(self.checkout), *words]
        if self.language == "py":  # as `jarvis-ctl` starts it for a request
            command = [sys.executable, "-P", "-m", "jarvis_host.cli", "-p", *words[1:]]
        return subprocess.Popen(
            command,
            env=self.env,
            cwd=self.root / "home",
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def clean(self, value: object) -> object:
        """The value without what differs from one home or moment to the next."""
        if isinstance(value, dict):
            found = cast("dict[str, object]", value)
            return {
                name: type(one).__name__ if name in VARIES else self.clean(one)
                for name, one in found.items()
            }
        if isinstance(value, list):
            return [self.clean(one) for one in cast("list[object]", value)]
        if isinstance(value, str):
            value = value.replace(f"{self.root}/home", "<home>").replace(str(self.root), "<root>")
            value = value.replace(TOOLS, "<tools>").replace(str(PROGRAM), "<engine>")
            # The words of either library, not of Jarvis.
            value = re.sub(r"(model server unreachable): .*", r"\1", value)
            value = re.sub(r"\d+(\.\d+)? (GiB|GB)", "<memory>", value)
            return re.sub(r"\b\d\d?:\d\d(:\d\d)?( [AP]M)?\b", "<time>", value)
        return value

    def lines(self, *files: Path) -> list[object]:
        """The lines of JSON files, one after the other."""
        text = "".join(file.read_text(encoding="utf-8") for file in files if file.is_file())
        return [self.clean(json.loads(line)) for line in text.split("\n") if line]

    def audit(self) -> list[object]:
        """The events of the audit log."""
        return self.lines(self.state / "audit.jsonl")

    def transcript(self) -> list[object]:
        """The lines of its one session."""
        return self.lines(*sorted((self.state / "transcripts").glob("*.jsonl")))

    def files(self) -> list[tuple[str, str]]:
        """Each file but the logs with its rights, without the names a run makes up."""
        logs = self.state / "logs"
        found = [path for path in self.root.rglob("*") if path.is_file()]
        found = [path for path in found if path.name != "mode.lock"]  # Python looks for idle modes
        found = [path for path in found if logs not in path.parents]
        named = [
            (
                re.sub(
                    r"bad-\d{8}T\d{6}Z|[0-9a-f-]{8,}|\d\d-\d\d-\d\d",
                    "<x>",
                    str(path.relative_to(self.root)),
                ),
                path,
            )
            for path in found
        ]
        return sorted((name, oct(path.stat().st_mode & 0o777)) for name, path in named)


@dataclass
class Done:
    """What a request left."""

    side: Side
    code: int
    out: str
    err: str
    asked: list[dict[str, Any]]
    took: float

    def all(self) -> dict[str, object]:
        """All of it, as the other language must have it too."""
        return {
            "code": self.code,
            "out": self.side.clean(self.out),
            "err": self.side.clean(LOGGED.sub("", without_a_library(self.err))),
            "asked": self.side.clean(sent(self.asked)),
            "audit": self.side.audit(),
            "transcript": self.side.transcript(),
            "files": self.side.files(),
        }


def unlike(mine: object, theirs: object, at: str = "") -> list[str]:
    """Where two values differ, each place with what is there."""
    if isinstance(mine, dict) and isinstance(theirs, dict):
        one, other = cast("dict[str, object]", mine), cast("dict[str, object]", theirs)
        names = list(dict.fromkeys([*one, *other]))
        return [
            line
            for name in names
            for line in unlike(one.get(name, "<none>"), other.get(name, "<none>"), f"{at}.{name}")
        ]
    if isinstance(mine, list) and isinstance(theirs, list):
        first, second = cast("list[object]", mine), cast("list[object]", theirs)
        if len(first) != len(second):
            here = [f"+ {one!r}" for one in first if one not in second]
            there = [f"- {one!r}" for one in second if one not in first]
            return [f"{at}: {len(first)} != {len(second)}", *here, *there]
        pairs = enumerate(zip(first, second, strict=True))
        return [line for number, (a, b) in pairs for line in unlike(a, b, f"{at}[{number}]")]
    if mine == theirs and type(mine) is type(theirs):
        return []
    if isinstance(mine, str) and isinstance(theirs, str):
        pairs = enumerate(zip(mine, theirs, strict=False))
        start = next((at for at, (a, b) in pairs if a != b), min(len(mine), len(theirs)))
        mine, theirs = mine[max(0, start - 60) :][:300], theirs[max(0, start - 60) :][:300]
    return [f"{at}: {mine!r} != {theirs!r}"]


def settings_of(more: str = "") -> str:
    """The settings of a request that both languages work out with the programs that were built.

    `more` may begin with settings of the agent.
    """
    return f'[tools]\nprogram = "{TOOLS}"\n[agent]\nengine_program = "{PROGRAM}"\n{more}'


def nothing(_side: Side) -> None:
    """Change nothing of a home."""


@dataclass
class Asks:
    """How a request is made, in either language."""

    words: tuple[str, ...]
    answers: list[Answer] = field(default_factory=list["Answer"])
    piped: bytes = b""
    settings: str = ""
    before: Callable[[Side], object] = nothing
    loaded: str = "loaded"
    stops: signal.Signals | None = None  # sent once the model is asked

    def ask(self, language: str, root: Path, checkout: Path) -> Done:
        """Ask one language."""
        side = Side(language, root / language, checkout)
        with serving(self.answers, self.loaded) as model:
            side.make(settings_of(self.settings), model.server_port, self.before)
            began = time.monotonic()
            started = side.start(*self.words, stdin=subprocess.PIPE)
            if self.stops is not None:
                with suppress(BrokenPipeError):
                    cast("Any", started.stdin).close()
                started.stdin = None
                assert model.is_asked.wait(WAIT_S)
                started.send_signal(self.stops)
            try:
                out, err = started.communicate(self.piped or None, timeout=WAIT_S)
            finally:
                started.kill()
            took = time.monotonic() - began
        return Done(side, started.returncode, out.decode(), err.decode(), model.asked, took)

    def both(self, root: Path, checkout: Path) -> tuple[Done, Done]:
        """Ask Python and Rust."""
        return self.ask("py", root, checkout), self.ask("rs", root, checkout)


def built() -> bool:
    """Whether the programs a request needs are named or built."""
    return bool(NAMED) and all(os.access(program, os.X_OK) for program in (NAMED, PROGRAM, TOOLS))
