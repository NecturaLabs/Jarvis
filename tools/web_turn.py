"""One request of Jarvis Web, answered by the turn in Rust with the real engine in its real sandbox.

For tools and tests: the model is the caller's, and so are the settings (`config.load`) and the
workspace (`web_files`), which the engine's profile gets. The systemd scope around the
sandbox is left out, as it only limits memory. A command reaches no host: the program of the turn
knows the web only by what `JARVIS_TURN_SITES` names.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast, override
from unittest import mock

import turn_line
from turn_line import Asks, Relay, TurnProgram

from jarvis import config
from jarvis.config import FilesConfig, ModelConfig
from jarvis.jsonutil import obj, objs
from jarvis.model import StrataModel
from jarvis_host import enginelink, hostprogram
from jarvis_host.webchat import turn_front
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.sandbox import Limits, Sandbox
from jarvis_host.webchat.turn_front import FrontTurn
from jarvis_host.webchat.web_state import WebTurn

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from typing import BinaryIO

    from jarvis.model import ChatModel
    from jarvis.operations import Result
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.turns import Keeper
    from jarvis_host.webchat.workspaces import Workspaces

SESSION = "20261222-101500-aaaaaa"
# The tools the engine runs itself, in its sandbox. Of those in `OWN_TOOLS` no page is told.
HERE: Final = (
    "calculate",
    "list_files",
    "read_file",
    "read_guide",
    "run_command",
    "search_files",
    "write_file",
    "no_action",
    "todo_write",
)
OWN_TOOLS: Final = frozenset({"no_action", "todo_write", "use_tools"})
# Joins its input and output to a socket, in the place of the tools beside the engine.
JOINS: Final = """
import socket, sys, threading
line = socket.socket(socket.AF_UNIX); line.connect(sys.argv[1])
def sends():
    while piece := sys.stdin.buffer.read1(65536): line.sendall(piece)
    line.shutdown(socket.SHUT_WR)
threading.Thread(target=sends, daemon=True).start()
while piece := line.recv(65536): sys.stdout.buffer.write(piece); sys.stdout.buffer.flush()
"""
_LOAD = config.load
type Stands = Callable[[str, dict[str, Any]], Result | None]


def web_program() -> Path:
    """Return the program that runs the tools: the one the environment names, else the build."""
    return Path(os.environ.get("JARVIS_WEB_PROGRAM", hostprogram.BUILT / "jarvis-web"))


def web_files() -> FilesConfig:
    """Return the folder of the user's files. A caller with one of its own replaces this."""
    return FilesConfig(
        workspace="/workspace",
        read_roots=["/workspace"],
        write_roots=["/workspace"],
        hidden_allow=[],
    )


class _Workspace:
    """In place of `Workspaces`: the caller's own folder, not a mounted file."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def mount(self, _profile: str) -> Path:
        """Return the folder."""
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root


def _settings(profile: Path, workspace: FilesConfig) -> None:
    """Write what the caller has set for the owner as the profile's own settings."""
    saved, plain = config.load(), config.Config()
    files = [*saved.files.deny, *workspace.deny]
    lines = [f"[files]\ndeny = {json.dumps(files, ensure_ascii=False)}", "[boundaries.classes]"]
    lines += [
        f"{json.dumps(name)} = {json.dumps(value)}"
        for name, value in saved.boundaries.classes.items()
        if value != plain.boundaries.classes.get(name)
    ]
    folder = profile / "config" / "jarvis"
    folder.mkdir(exist_ok=True)
    (folder / "config.toml").write_text("\n".join(lines) + "\n")


@dataclass
class Beside:
    """The tools beside the engine, some of which `stands` answers for. None of those run."""

    command: list[str]
    shut: frozenset[str]
    stands: Stands | None
    acting: set[str] = field(default_factory=set[str])  # those that change something
    _together: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])

    @contextlib.contextmanager
    def serving(self, listens: socket.socket) -> Generator[None]:
        """Take calls until this ends.

        A socket that is closed under the thread leaves its number to the next one, whose caller the
        thread would take.
        """
        serves = threading.Thread(target=self.serve, args=(listens,), daemon=True)
        serves.start()
        try:
            yield
        finally:
            listens.shutdown(socket.SHUT_RDWR)
            serves.join()

    def serve(self, listens: socket.socket) -> None:
        """Take the place of the tools once for each time they are started."""
        with contextlib.suppress(OSError):  # it is closed once the request is over
            while True:
                line, _ = listens.accept()
                # Its sandbox ends with the thread that starts it.
                threading.Thread(target=self._stand, args=(line,), daemon=True).start()

    def _stand(self, line: socket.socket) -> None:
        lock = threading.Lock()

        def answers(said: dict[str, Any]) -> None:
            with lock, contextlib.suppress(OSError):  # the request may be over
                line.sendall(json.dumps(said).encode() + b"\n")

        pipe = subprocess.PIPE
        with (
            line,
            subprocess.Popen(
                self.command, stdin=pipe, stdout=pipe, stderr=subprocess.DEVNULL
            ) as real,
        ):
            tells = threading.Thread(
                target=self._tells, args=(real.stdout, answers, line), daemon=True
            )
            tells.start()
            with line.makefile("rb") as lines, contextlib.suppress(OSError):
                for said in lines:
                    for one in self.asked(json.loads(said), answers):
                        cast("BinaryIO", real.stdin).write(json.dumps(one).encode() + b"\n")
                    cast("BinaryIO", real.stdin).flush()
            with contextlib.suppress(OSError):
                cast("BinaryIO", real.stdin).close()
            real.kill()
            tells.join(turn_line.ENDS_S)  # its pipe is closed next

    def _tells(
        self, output: BinaryIO, answers: Callable[[dict[str, Any]], None], line: socket.socket
    ) -> None:
        for said in output:
            answers(self._offers(json.loads(said)))
        with contextlib.suppress(OSError):
            line.shutdown(socket.SHUT_RDWR)

    def _offers(self, said: dict[str, Any]) -> dict[str, Any]:
        """Pass on what they say, without the tools that nobody is to be offered."""
        ready = said.get("ready")
        if not isinstance(ready, dict):
            return said
        named = [(_name(tool), tool) for tool in objs(ready.get("tools"))]
        self.acting |= {name for name, tool in named if tool.get("effect") is True}
        offered = [tool for name, tool in named if name not in self.shut]
        without = obj(ready.get("without")) | dict.fromkeys(self.shut, True)
        return {**said, "ready": {**ready, "tools": offered, "without": without}}

    def asked(
        self, said: dict[str, Any], answers: Callable[[dict[str, Any]], None]
    ) -> list[dict[str, Any]]:
        """Answer what is asked, and return what the tools are to hear of it."""
        if self.stands is None:
            return [said]
        if "finish" in said:  # they know nothing of what was only answered for
            told = {"reply": said["finish"], "notes": [], "checked": False}
            answers({"finished": told})
            return []
        if (call := said.get("call")) is None:
            return [said]
        self._together.append(call)
        if call["following"]:
            return []
        together, self._together = self._together, []
        runs = [call for call in together if not self._stood(call, answers)]
        return [
            {"call": {**call, "following": len(runs) - sent}} for sent, call in enumerate(runs, 1)
        ]

    def _stood(self, call: dict[str, Any], answers: Callable[[dict[str, Any]], None]) -> bool:
        name = str(call["name"])
        result = self.stands(name, obj(call.get("args"))) if self.stands is not None else None
        if result is None:
            return False
        told = enginelink.told(result, None, ())
        told["acted"] = result.ok and name in self.acting
        answers({"result": {"id": call["id"], **told}})
        return True


def _name(tool: dict[str, Any]) -> str:
    return str(obj(obj(tool.get("schema")).get("function")).get("name", ""))


@dataclass
class _Calls:
    """The calls of a request, by what the model wrote and what the request's records say."""

    profile: Path
    asks: Asks
    _asked: dict[str, list[dict[str, Any]]] = field(default_factory=dict[str, list[dict[str, Any]]])
    _before: tuple[int, int] = (0, 0)

    def __post_init__(self) -> None:
        """Leave out what earlier requests wrote."""
        self._before = len(_rows(self._transcript)), len(_rows(self._audit))

    @property
    def _transcript(self) -> list[Path]:
        return [*(self.profile / "state/jarvis").rglob(f"{SESSION}.jsonl")]

    @property
    def _audit(self) -> list[Path]:
        return [self.profile / "state/jarvis/audit.jsonl"]

    def through(self, ask: Asks, messages: list[Any], tools: list[Any], **more: Any) -> Any:  # ruff: ignore[any-type] - passed on
        """Ask the model, and keep the calls of its answer."""
        answer = self.asks(ask, messages, tools, **more)
        for call in objs(answer.get("tool_calls")):
            self._asked.setdefault(str(call.get("id")), []).append(
                _arguments(obj(call.get("function")))
            )
        return answer

    def ended(self) -> list[tuple[str, dict[str, Any], bool]]:
        """Return each call that is over: its name, its arguments and whether it began.

        Raises:
            ValueError: the records do not name the same calls.
        """
        said, noted = (
            _rows(files)[before:]
            for files, before in zip((self._transcript, self._audit), self._before, strict=True)
        )
        outcomes = [
            row for row in noted if row.get("event") == "tool_outcome" and row.get("by") == "engine"
        ]
        over: list[tuple[str, dict[str, Any], bool]] = []
        for row in said:
            if not (result := obj(row.get("toolUseResult"))):
                continue
            name = str(result["name"])
            for wanted in (name, "other"):  # the engine's word for a tool of the server
                at = next((n for n, one in enumerate(outcomes) if one.get("op") == wanted), None)
                if at is not None:
                    break
            else:
                msg = f"no outcome of {name} is in the audit log"
                raise ValueError(msg)
            key = str(obj(row.get("message"))["content"][0]["tool_use_id"])
            over.append((name, self._asked[key].pop(0), outcomes.pop(at).get("started") is True))
        return over


def _rows(files: list[Path]) -> list[dict[str, Any]]:
    lines = [line for file in files if file.exists() for line in file.read_text().splitlines()]
    return [obj(json.loads(line)) for line in lines]


def _arguments(function: dict[str, Any]) -> dict[str, Any]:
    raw = function.get("arguments")
    if isinstance(raw, dict):
        return raw
    try:
        return obj(json.loads(str(raw or "{}")))
    except ValueError:
        return {}


@dataclass(frozen=True, slots=True)
class _Turn(FrontTurn):
    """The turn of the program, with a model server and tools of the caller's."""

    address: str = ""
    beside: str = ""  # the socket of what stands for the tools

    @override
    def server(self, model: StrataModel) -> dict[str, object]:
        """Return what `FrontTurn` does, with those in their place."""
        said = super(_Turn, self).server(model)
        cast("dict[str, object]", said["model"])["address"] = self.address
        if self.beside:
            said["tools"] = {"command": [sys.executable, "-I", "-c", JOINS, self.beside]}
        return said

    @override
    def _hear(
        self,
        kind: str,
        value: Any,
        turn: WebTurn,
        stats: dict[str, object],
        more: dict[str, Any],
    ) -> None:
        if kind == "steered":  # here the words are the caller's own
            more["steered"](more["steering"].took(len(value)))
        else:
            super(_Turn, self)._hear(kind, value, turn, stats, more)

    @override
    def _ends(self, said: dict[str, Any], turn: WebTurn, stats: dict[str, object]) -> str:
        if isinstance(turn, AskedTurn):
            turn.site_change = said.get("site_change") or {}  # nobody makes it here
        return super(_Turn, self)._ends(said, turn, stats)


@dataclass
class AskedTurn(WebTurn):
    """A request with its account's sites. `jarvis-web` has those itself, and changes them."""

    sites: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    site_change: dict[str, object] = field(default_factory=dict[str, object])


def web_turn(  # ruff: ignore[too-many-parameters] - what a request of the web has
    model: ChatModel,
    history: list[Message],
    words: str,
    *,
    program: Path,
    profile: Path,
    kept: Path | None = None,
    turn: WebTurn | None = None,
    limits: Limits | None = None,
    search_url: str = "",
    browser: Path | None = None,
    shut: Sequence[str] = (),
    stands: Stands | None = None,
    ended: Callable[[str, dict[str, Any], bool], None] = lambda _name, _args, _began: None,
    through: Asks = turn_line.straight,
    chat: Asks | None = None,
    **more: Any,  # ruff: ignore[any-type] - whatever `FrontTurn.reply` takes
) -> str:
    """Return the reply of the engine at `program`. `more` goes to `FrontTurn.reply`.

    The turn asks a `StrataModel` at its server, and any other model by its `chat`. `through` is
    called with each question, and `chat` answers in the model's place (`turn_line.Relay`).

    Without `limits` it has those that the server gives a request with the same settings.

    `shut` are tools nobody is offered. `kept` is a state folder of Jarvis's, with its memory and
    its notes: the profile starts with a copy, and what the request changed is copied back.
    `stands` answers for the tools beside the engine, or returns None for one that is to run. The
    engine runs its own (`HERE`) in its sandbox, which reaches only the workspace. Once
    the request is over `ended` hears of each call: its name, its arguments and whether it began. It
    does not hear of the engine's `OWN_TOOLS`.
    """
    workspace = web_files()
    root = Path(workspace.workspace)
    if root == Path("/workspace"):  # the caller sets none of its own
        root = profile.with_name(f"{profile.name}-workspace")
    for part in ("home", "config", "state", "data"):
        (profile / part).mkdir(parents=True, exist_ok=True)
    _settings(profile, workspace)
    state = profile / "state" / "jarvis"
    before = set[Path]()
    if kept is not None and kept.is_dir():
        shutil.copytree(kept, state, dirs_exist_ok=True)
        before = {path.relative_to(state) for path in state.rglob("*") if path.is_file()}
    python = Sandbox(
        cast("Workspaces", _Workspace(root)),
        limits=limits or Limits.from_config(config.load()),
        agent_browser=browser,
        search_url=search_url,
    )
    box = EngineSandbox(python, program, web_program())
    calls = _Calls(profile, through)
    turn = turn or WebTurn(run_id="ab" * 16, web_owner=True)
    line = TurnProgram(
        turn_line.program(),
        more.pop("cancelled", lambda: False),
        more.get("steering"),
        beside={
            "sites": turn.sites if isinstance(turn, AskedTurn) else []
        },  # `jarvis-web` has those of the account itself
    )
    beside = Beside(
        turn_line.tools_command(turn_front.toolbox(browser, box.web), profile, root),
        frozenset(shut),
        stands,
    )
    with (
        mock.patch.object(turn_front, "SCOPED", new=False),
        mock.patch.object(config, "load", _LOAD),  # the profile has those settings now
        tempfile.TemporaryDirectory(prefix="jv-wt-") as folder,
        socket.socket(socket.AF_UNIX) as listens,
        Relay(model, calls.through, more.pop("draft", lambda _text: None), chat) as relay,
    ):
        place = str(Path(folder) / "tools")
        listens.bind(place)
        listens.listen()
        front = _Turn(box, cast("Keeper", line), relay.address, place)
        given: dict[str, Any] = {
            "session": SESSION,
            "stats": {},
            "vision": False,
            "effort": "",
            "window": None,
            "resume": None,
            "steered": lambda _count: None,
            **more,
            "cancelled": line.cancelled,
        }
        model = model if isinstance(model, StrataModel) else StrataModel(ModelConfig(), "")
        with beside.serving(listens):
            reply = front.reply(profile, model, history, words, web_turn=turn, **given)
    for over in calls.ended():
        ended(*over)
    if kept is not None and state.is_dir():
        shutil.copytree(state, kept, dirs_exist_ok=True)
        for gone in before:
            if not (state / gone).exists():
                (kept / gone).unlink(missing_ok=True)
    return reply
