"""Helpers: Jarvis Web on the real Rust engine in its real sandbox, with a model that is a list."""

import base64
import io
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from PIL import Image

from jarvis import contract
from jarvis.config import ModelConfig, ToolsConfig
from jarvis.model import ModelCancelledError, StrataModel
from jarvis_host import toolprogram
from jarvis_host.enginelink import BUILT, problem
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.sandbox import Sandbox, worker_command
from jarvis_host.webchat.shell import BWRAP
from jarvis_host.webchat.videos import VideoHost

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.webchat.workspaces import Workspaces

REFUSED: str = next(iter(contract.filters().values()))["says"]
LOOK_TOKENS = 64  # for a verdict; a second look has more
PROGRAM = Path(os.environ.get("JARVIS_ENGINE_PROGRAM", BUILT))
TOOLS = Path(os.environ.get("JARVIS_TOOLS_PROGRAM", toolprogram.BUILT))


@cache
def _missing(*, engine: bool) -> str:
    if engine and (why := problem(PROGRAM)):
        return f"build the engine first: {why}"
    if not Path(BWRAP).is_file():
        return "bwrap is not installed"
    if not Path(sys.executable).resolve().is_relative_to("/usr"):
        return "the sandbox holds the system's Python only, and these tests run on another one"
    tried = subprocess.run(
        [BWRAP, "--unshare-all", "--ro-bind", "/", "/", "/usr/bin/true"],
        capture_output=True,
        check=False,
    )
    return "" if tried.returncode == 0 else "no sandbox can be made here"


def require_sandbox(*, engine: bool = True) -> None:
    """Skip where no sandbox or, with `engine`, no engine is, unless this run is to test it."""
    if why := _missing(engine=engine):
        if os.environ.get("JARVIS_NEEDS_SANDBOX"):
            pytest.fail(why)
        pytest.skip(why)


def require_engine() -> None:
    """Skip where no engine was built, unless this run is to test it."""
    if why := problem(PROGRAM):
        if os.environ.get("JARVIS_NEEDS_SANDBOX"):
            pytest.fail(why)
        pytest.skip(f"build the engine first: {why}")


def require_tools() -> None:
    """Skip where the tool program is not built, unless this run is to test it."""
    if why := toolprogram.problem(TOOLS):
        if os.environ.get("JARVIS_NEEDS_SANDBOX"):
            pytest.fail(why)
        pytest.skip(f"build the tool program first: {why}")


def said(text: str) -> dict[str, Any]:
    """An answer in words."""
    return {"role": "assistant", "content": text, "finish_reason": "stop"}


def called(name: str, key: str = "", **args: object) -> dict[str, Any]:
    """An answer that calls one tool."""
    function = {"name": name, "arguments": json.dumps(args)}
    call = {"id": key or f"call_{name}", "type": "function", "function": function}
    return {
        "role": "assistant",
        "content": "",
        "reasoning_content": f"I should use {name}.",
        "tool_calls": [call],
        "finish_reason": "tool_calls",
        "usage": {"prompt_tokens": 900, "completion_tokens": 20},
    }


def judged(ask: Callable[..., dict[str, Any]], asked: dict[str, Any]) -> dict[str, Any]:
    """The answer of `ask` to the question of the filters in Rust.

    A test's model knows the question of `FilterProgram` only, and answers in one word.
    """
    about = json.loads(asked["messages"][1]["content"])
    about["again"] = asked["max_tokens"] > LOOK_TOKENS
    word = ask(
        [{"role": "user", "content": json.dumps(about)}],
        asked.get("tools", []),
        require_tool="judge",
        max_tokens=asked["max_tokens"],
        cancelled=lambda: False,
    )["content"]
    verdict = next(iter(contract.filters())) if word == "refuse" else word
    return called("verdict", "v", verdict=verdict) | {"content": None}


@dataclass
class ListModel:
    """Gives its answers in order and keeps what it was asked.

    `scope` is what it says when the server asks what the user's words allow, and `scopes` holds
    those questions apart.
    """

    answers: list[Any]
    scope: dict[str, object] = field(default_factory=lambda: {"label": "CHANGE"})
    scopes: list[dict[str, Any]] = field(default_factory=list)
    asked: list[list[dict[str, Any]]] = field(default_factory=list)
    given: list[dict[str, Any]] = field(default_factory=list)
    missing: list[dict[str, Any]] = field(default_factory=list)  # asked with no answer left
    # What it says of requests to the web, by what they send, and the questions about them.
    refuses: Callable[[list[str]], str | Exception] = field(default=lambda _sent: "allow")
    judged: list[dict[str, Any]] = field(default_factory=list)
    # The same when it looks a second time at what it refused; None: it says the same again.
    second: Callable[[list[str]], str | Exception] | None = None
    looked_again: list[dict[str, Any]] = field(default_factory=list)
    pinned: list[bool] = field(
        default_factory=list
    )  # whether the model server is to keep its start
    limits: list[dict[str, Any]] = field(default_factory=list)  # what each of those was asked with

    def chat(
        self, messages: list[dict[str, Any]], tools: list[Any], **more: object
    ) -> dict[str, Any]:
        """Give the next answer, or raise it when it is an error.

        Raises:
            ModelCancelledError: the call was stopped.
        """
        if more.get("require_tool") == "workspace_intent":
            self.scopes.append(json.loads(messages[1]["content"]))
            return called("workspace_intent", "scope", **self.scope) | {"content": None}
        if more.get("require_tool") == "site_completion":
            return called("site_completion", "vote", complete=True) | {"content": None}
        if more.get("require_tool") == "judge":
            asked = json.loads(messages[0]["content"])
            again = asked.pop("again", False)
            (self.looked_again if again else self.judged).append(asked)
            self.limits.append(more)
            says = self.second if again and self.second is not None else self.refuses
            verdict = says([request["sends"] for request in asked["requests"]])
            if isinstance(verdict, Exception):
                raise verdict
            return said(verdict)
        self.asked.append(messages)
        self.given.append({"tools": tools, **more})
        if cast("Callable[[], bool]", more["cancelled"])():
            raise ModelCancelledError
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return cast("dict[str, Any]", answer(messages) if callable(answer) else answer)


@dataclass
class FilterProgram:
    """In place of `jarvis-tools`: the question is what was asked, the answer the one word said."""

    told: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    gives: dict[str, Any] | None = None  # to every call, instead of an answer

    def call(self, name: str, args: dict[str, Any], **_more: object) -> dict[str, Any] | None:
        """Answer as the program does."""
        self.told.append((name, args))
        if self.gives is not None:
            return self.gives
        if name == "filter_question":
            asked = {key: args[key] for key in ("requests", "user", "again") if key in args}
            tool = {"type": "function", "function": {"name": "judge", "parameters": {}}}
            words = [{"role": "user", "content": json.dumps(asked)}]
            return {"messages": words, "tool": tool, "max_tokens": 64}
        word = args["message"]["content"]
        if word == "allow":
            return {"allowed": True}
        if word == "refuse":
            return {"allowed": False, "filter": "tides", "says": REFUSED}
        return {"allowed": None}


class Videos(VideoHost):
    """The server's side of `watch_video`, which finds the same in every video."""

    def __init__(self) -> None:
        """Keep what is asked, and for which workspace."""
        super().__init__(classes=dict)
        self.asked: list[dict[str, object]] = []
        self.places: list[Path] = []

    @override
    def answer(
        self, asked: object, workspace: Path, cancelled: Callable[[], bool]
    ) -> dict[str, Any]:
        call = cast("dict[str, object]", asked)
        self.asked.append(call)
        self.places.append(workspace)
        file = io.BytesIO()
        Image.new("RGB", (64, 64), "teal").save(file, "PNG")
        look = {"name": "frame at 0m08s", "data": base64.b64encode(file.getvalue()).decode()}
        text = "Video: 2:10 long. The harbour is full at noon."
        return {"id": call["id"], "text": text, "note": "Answer from it.", "looks": [look]}


@dataclass
class Folders:
    """In place of `Workspaces`: a workspace that is a folder, not a mounted file."""

    root: Path

    def mount(self, profile: str) -> Path:
        """Return the profile's folder."""
        path = self.root / profile
        path.mkdir(parents=True, exist_ok=True)
        return path


def engine_sandbox(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    search_url: str = "",
    tools: ToolsConfig | None = None,
) -> EngineSandbox:
    """An `EngineSandbox` whose every request the engine answers.

    `search_url` and `tools` are the server's own settings. A small script stands for the browser
    of its tools. Its sandbox is the real one, without the systemd scope around it that only limits
    memory.
    """
    require_sandbox()
    monkeypatch.setattr("jarvis_host.webchat.engine_sandbox.SCOPE", ())

    def without_scope(profile: Path, workspace: Path, **more: object) -> list[str]:
        command = cast("Callable[..., list[str]]", worker_command)(profile, workspace, **more)
        return command[command.index("--") + 1 :]

    monkeypatch.setattr("jarvis_host.webchat.engine.worker_command", without_scope)
    folders = cast("Workspaces", Folders(root / "workspaces"))
    browser = Path(__file__).with_name("webchat_browser.py")
    python = Sandbox(folders, agent_browser=browser, search_url=search_url)
    tools = tools or ToolsConfig.without_program()
    return EngineSandbox(python, PROGRAM, tools=tools, filters=FilterProgram())


def with_model(monkeypatch: pytest.MonkeyPatch, model: ListModel) -> StrataModel:
    """A `StrataModel` whose calls `model` answers: the engine's side copies the real class."""

    def chat(asks: StrataModel, *args: Any, **more: Any) -> dict[str, Any]:  # ruff: ignore[any-type] - whatever is asked
        if more.get("require_tool") == "judge":
            more["temperature"] = asks.config.temperature
        model.pinned.append(asks.pin_prefix)
        return model.chat(*args, **more)

    monkeypatch.setattr(StrataModel, "chat", chat)
    return StrataModel(ModelConfig(), "key")
