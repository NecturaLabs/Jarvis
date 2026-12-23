"""Runs the tests of `jarvisctl acp` with the protocol in Rust.

`uv run pytest -p rust_acp_plugin tests/test_acp.py`, after `cargo build -p jarvis-acp --example
served` in `host-rs`. The program speaks with the test's client, and asks the test for what an
agent, the voice service or T3 Code would say. A test that reaches into the Python server is left to
Python: `INSIDE` names them, and `host-rs/acp/src/tests.rs` has one of the same name for each.
"""

import base64
import contextlib
import json
import os
import signal
import socket
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TextIO

import pytest
import test_acp

from jarvis import pictures
from jarvis.agent import Hooks, Progress
from jarvis.pictures import Picture
from jarvis_host import acp, acpstore
from jarvis_host.announce import Announcement

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from jarvis.todos import Todo

HOST = Path(__file__).parents[1] / "host-rs"
PROGRAM = Path(os.environ.get("JARVIS_ACP_PROGRAM", HOST / "target/debug/examples/served"))
ENDS_S = 30.0
INSIDE = {
    "test_busy_delivery_before_push_returns_preserves_its_pending_copy",
    "test_a_deferred_prompt_rechecks_the_session_before_reserving_a_run",
    "test_a_validation_refusal_finishing_after_close_emits_no_chunk",
    "test_a_chunk_waiting_to_write_is_dropped_after_cancel",
    "test_a_worker_flushing_announcements_does_not_hold_off_cancel",
    "test_a_prompt_typed_right_after_clear_runs_on_the_cleared_session",
    "test_a_pushed_line_is_written_whole_before_a_prompt_starts_answering",
}
STARTED: list[int] = []


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Leave the tests of Python's inside out."""
    for item in items:
        if item.name.partition("[")[0] in INSIDE:
            item.add_marker(pytest.mark.skip(reason="host-rs/acp/src/tests.rs has the same one"))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program served {len(STARTED)} connections")


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_acp(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    if not PROGRAM.is_file():
        pytest.fail("build the program first: cargo build -p jarvis-acp --example served")
    monkeypatch.setattr(RustServer, "folders", tmp_path_factory, raising=False)
    monkeypatch.setattr(test_acp, "AcpServer", RustServer)


class Line:
    """Lines of JSON over one connection."""

    def __init__(self, connection: socket.socket) -> None:
        self.connection = connection
        self._file = connection.makefile("rwb")

    def close(self) -> None:
        with contextlib.suppress(OSError):  # what the other end no longer takes
            self._file.close()
        self.connection.close()

    def read(self) -> Any:  # ruff: ignore[any-type] - whatever the program says
        line = self._file.readline()
        return json.loads(line) if line else None

    def send(self, value: object) -> None:
        self._file.write(json.dumps(value).encode() + b"\n")
        self._file.flush()

    def ask(self, value: object) -> Any:  # ruff: ignore[any-type] - whatever the program says
        self.send(value)
        return self.read()


class RustServer:
    """`acp.AcpServer`, with the program in its place."""

    folders: pytest.TempPathFactory  # a test may only use sockets in there

    def __init__(  # ruff: ignore[too-many-parameters] - as `acp.AcpServer` has them
        self,
        make_agent: Callable[[str, str], Any],
        out: TextIO,
        *,
        version: str = "",
        follow: Callable[[], acp.Feed | None] | None = None,
        retry_s: float = acp.FEED_RETRY_S,
        pusher: acp.Pusher | None = None,
        record: Callable[..., None] | None = None,
        models: Sequence[acp.ModelChoice] = (),
        store: Path | None = None,
        more: dict[str, object] | None = None,
    ) -> None:
        super().__init__()
        self._make_agent = make_agent
        self._out = out
        self._follow = follow
        self._pusher = pusher
        self._record = record
        self._agents: list[Any] = []
        self._here = threading.local()  # the connection a call is answered on
        self._socket = self.folders.mktemp("acp") / "test"
        self._listener = socket.socket(socket.AF_UNIX)
        self._listener.bind(str(self._socket))
        self._listener.listen(64)
        threading.Thread(target=self._listen, daemon=True).start()
        settings = {
            "version": version,
            "modes": [
                {"id": m.id, "name": m.name, "about": m.description, "effort": m.effort}
                for m in models
            ],
            "kept": None if store is None else str(store),
            "news": follow is not None,
            "pushes": pusher is not None,
            "line": acp.MAX_LINE,
            "sessions": acp.MAX_SESSIONS,
            "most_kept": acpstore.MAX_KEPT,
            "stopped_s": acp.CANCEL_WAIT_S,
            "close_s": acp.CLOSE_WAIT_S,
            "feed_s": retry_s,
        }
        self.program = subprocess.Popen(
            [PROGRAM, self._socket, json.dumps(settings | (more or {}))],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        self._ends = 0
        STARTED.append(self.program.pid)

    def kill(self) -> None:
        """End the program in the middle of whatever it does."""
        self._ends = -signal.SIGKILL
        self.program.kill()

    # The two ends

    def serve(self, source: TextIO) -> None:
        into, back = self.program.stdin, self.program.stdout
        assert into is not None
        assert back is not None

        def copy() -> None:
            for line in back:
                self._out.write(line.decode())
                self._out.flush()

        copying = threading.Thread(target=copy, daemon=True)
        copying.start()
        with contextlib.suppress(BrokenPipeError):
            for line in source:
                into.write(line.encode())
                into.flush()
        with contextlib.suppress(BrokenPipeError):
            into.close()
        assert self.program.wait(ENDS_S) == self._ends
        copying.join(ENDS_S)
        back.close()
        self._listener.shutdown(socket.SHUT_RDWR)  # `accept` ends

    def _look(self, question: object) -> Any:  # ruff: ignore[any-type] - whatever the program says
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(str(self._socket.with_suffix(".asked")))
            with contextlib.closing(Line(connection)) as line:
                return line.ask(question)

    def close(self) -> None:
        self._look({"close": True})

    @property
    def _sessions(self) -> Any:  # ruff: ignore[any-type] - as `pending` of the tests looks at them
        look = self._look

        class Sessions:
            def __getitem__(self, session: str) -> object:
                waits = look({"waiting": session})
                if waits is None:
                    raise KeyError(session)
                notes = [SimpleNamespace(text=line) for line in waits]
                return SimpleNamespace(
                    lock=contextlib.nullcontext(), pending=dict(enumerate(notes))
                )

        return Sessions()

    # What the program asks

    def _listen(self) -> None:
        with self._listener, contextlib.suppress(OSError):
            while True:
                connection, _ = self._listener.accept()
                threading.Thread(target=self._answer, args=(connection,), daemon=True).start()

    def _answer(self, connection: socket.socket) -> None:
        with contextlib.closing(Line(connection)) as line:
            self._told(line)

    def _told(self, line: Line) -> None:
        asked = line.read()
        if asked is None:
            return  # the program was killed before it asked
        call = asked["call"]
        threading.current_thread().name = f"acp-{call}"
        self._here.line = line
        with contextlib.suppress(OSError):  # the program may end first
            if call == "follow":
                self._feed(line)
                return
            try:
                done = getattr(self, f"_{call}")(asked)
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the program has to hear of it
                refused = isinstance(exc, pictures.PictureError)
                line.send({"failed": str(exc) if refused else type(exc).__name__})
            else:
                line.send({"done": done})

    def _feed(self, line: Line) -> None:
        assert self._follow is not None
        feed = self._follow()
        line.send(feed is not None)
        if feed is None:
            return

        def ended() -> None:
            line.connection.recv(1)  # nothing comes but the end
            feed.close()

        ending = threading.Thread(target=ended, daemon=True)
        ending.start()
        with contextlib.suppress(OSError):
            for item in feed:
                line.send(item.to_json())
            line.connection.shutdown(socket.SHUT_RDWR)
        ending.join(ENDS_S)

    def _open(self, asked: dict[str, Any]) -> object:
        try:
            agent = self._make_agent(asked["session"], asked["mode"])
        except acp.StartError as exc:
            return {"because": str(exc)}
        self._agents.append(agent)
        return {"agent": len(self._agents) - 1}

    @staticmethod
    def _picture(asked: dict[str, Any]) -> object:
        try:
            made = pictures.prepare(base64.b64decode(asked["bytes"]), asked["name"])
        except (OSError, ValueError, SyntaxError) as exc:
            raise pictures.PictureError from exc  # the program has words for a reader's failure
        return _sent(made)

    def _audit(self, asked: dict[str, Any]) -> None:
        if self._record is not None:
            self._record(**asked["event"])

    def _push(self, asked: dict[str, Any]) -> list[str]:
        assert self._pusher is not None
        item = Announcement.from_json(asked["item"])
        assert item is not None
        return sorted(self._pusher.push(item, asked["projects"]))

    def _marked(self, asked: dict[str, Any]) -> bool:
        assert self._pusher is not None
        return self._pusher.marked(asked["prompt"])

    def _verified(self, asked: dict[str, Any]) -> object:
        assert self._pusher is not None
        found = self._pusher.verified_delivery(asked["prompt"])
        return found and {"id": found.id, "at": found.at, "text": found.text}

    # An agent

    def _set_effort(self, asked: dict[str, Any]) -> None:
        self._agents[asked["agent"]].set_effort(asked["with"])

    def _set_folder(self, asked: dict[str, Any]) -> None:
        agent = self._agents[asked["agent"]]
        if isinstance(agent, acp.InFolder):
            agent.set_folder(asked["with"])

    def _follow_plan(self, asked: dict[str, Any]) -> None:
        agent = self._agents[asked["agent"]]
        if isinstance(agent, acp.Planned):
            agent.follow_plan(self._planned)

    def _planned(self, items: tuple[Todo, ...]) -> None:
        tasks = [{"content": item.content, "status": item.status.value} for item in items]
        self._here.line.ask({"plan": tasks})

    def _forget(self, asked: dict[str, Any]) -> None:
        agent = self._agents[asked["agent"]]
        if isinstance(agent, acp.Forgets):
            agent.forget()

    def _save(self, asked: dict[str, Any]) -> None:
        agent = self._agents[asked["agent"]]
        if isinstance(agent, acp.Kept):
            agent.save(Path(asked["with"]))

    def _load(self, asked: dict[str, Any]) -> None:
        agent = self._agents[asked["agent"]]
        if isinstance(agent, acp.Kept):
            agent.load(Path(asked["with"]))

    def _history(self, asked: dict[str, Any]) -> list[tuple[str, str]]:
        agent = self._agents[asked["agent"]]
        return agent.history() if isinstance(agent, acp.Kept) else []

    def _answer_request(self, asked: dict[str, Any]) -> str:
        line: Line = self._here.line

        def hook(name: str) -> Callable[..., Any]:
            return lambda *value: line.ask({"hook": name, "value": value[0] if value else None})

        def progress(heard: Progress) -> None:
            value = {"doing": heard.doing, "tokens": heard.tokens, "rate": heard.rate}
            line.ask({"hook": "progress", "value": value})

        hooks = Hooks(
            waking=hook("waking"),
            still_waiting=hook("still_waiting"),
            cancelled=hook("cancelled"),
            draft=hook("draft"),
            condensed=hook("note"),
            recorded=hook("recorded"),
            progress=progress,
        )
        given = [
            Picture(p["name"], p["mime"], base64.b64decode(p["bytes"]), p["width"], p["height"])
            for p in asked["with"]["pictures"]
        ]
        agent = self._agents[asked["agent"]]
        return agent.handle(asked["with"]["words"], hooks, pictures=given)


def _sent(made: Picture) -> dict[str, object]:
    data = base64.b64encode(made.data).decode()
    return {
        "name": made.name,
        "mime": made.mime,
        "bytes": data,
        "width": made.width,
        "height": made.height,
    }
