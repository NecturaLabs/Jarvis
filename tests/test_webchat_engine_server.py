"""The server's side of the Rust engine's line, against an engine that is not to be trusted.

The engine here is a small script that says whatever a test has it say, as a broken or taken over
sandbox could. The tools beside it are a script too. What the real programs do together is in
`test_webchat_engine.py` and `test_webchat_both.py`.
"""

import contextlib
import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from webchat_engine import Folders, ListModel, called, said, with_model

from jarvis.agent.constants import MAINTENANCE
from jarvis.model import ModelCancelledError, ModelError
from jarvis_host.webchat import engine, engine_turn
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.engine_model import MAX_TOKENS
from jarvis_host.webchat.engine_sandbox import Prepared
from jarvis_host.webchat.proof import INTERRUPTED
from jarvis_host.webchat.sandbox import Sandbox
from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Generator

    from jarvis_host.webchat.workspaces import Workspaces

RUN = "ab" * 16
# Says the lines of its plan, waits where it says "wait", and keeps what it was told.
ENGINE = """
import json, pathlib, sys
plan, heard = json.loads(pathlib.Path(sys.argv[1]).read_text()), open(sys.argv[2], "w")
def read():
    line = sys.stdin.readline()
    heard.write(line); heard.flush()
    return json.loads(line) if line else {"type": "end"}
while (start := read())["type"] != "start":
    pass
run = start["request"]
for step in plan:
    if "wait" in step:
        while (kind := read()["type"]) not in (step["wait"], "end"):
            pass
    elif "raw" in step:
        print(step["raw"], flush=True)
    elif "mark" in step:
        pathlib.Path(sys.argv[2]).with_name("mark").touch()
    else:
        print(json.dumps({"request": run, **step}), flush=True)
"""
# Offers three tools, and answers `tide_table` only.
TOOLS = """
import json, sys
def say(message): print(json.dumps(message), flush=True)
def tool(name, effect):
    function = {"name": name, "description": name, "parameters": {"type": "object"}}
    return {"schema": {"type": "function", "function": function}, "effect": effect}
for line in sys.stdin:
    message = json.loads(line)
    if message.get("describe"):
        tools = [tool("tide_table", False), tool("tide_save", True), tool("site_manage", True)]
        say({"ready": {"prompt": "You are Jarvis.", "tools": tools, "described": {}}})
    elif "finish" in message:
        change = {"site_change": {"action": "build"}} if message["site"] else {}
        said = {"reply": message["finish"], "notes": ["Seen."], "checked": True}
        say({"finished": {**said, **change}})
    elif call := message.get("call"):
        if call["args"].get("die"):
            sys.exit(1)
        if call["args"].get("rave"):
            print("no line of ours", flush=True)
            continue
        if call["args"].get("scope"):
            say({"scope": 1})
            call["args"] = json.loads(sys.stdin.readline())
        text = json.dumps([call["name"], call["args"], call["heard"]])
        say({"result": {"id": call["id"], "ok": True, "text": text, "origin": "web"}})
"""


@dataclass
class Line:
    """An engine with a plan, and what the server said to it and showed its user."""

    root: Path
    monkeypatch: pytest.MonkeyPatch
    plan: list[dict[str, Any]] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    saved: list[dict[str, object]] = field(default_factory=list)
    todos: list[object] = field(default_factory=list)
    stats: dict[str, object] = field(default_factory=dict)
    turn: WebTurn = field(default_factory=lambda: WebTurn(run_id=RUN))
    engine: str = "rust"

    def ask(
        self,
        *plan: dict[str, Any],
        model: ListModel | None = None,
        **more: Any,  # ruff: ignore[any-type] - whatever `reply` takes
    ) -> str:
        """Run one request with an engine that says `plan`."""
        (self.root / "plan.json").write_text(json.dumps(plan))
        (self.root / "engine.py").write_text(ENGINE)
        (self.root / "tools.py").write_text(TOOLS)
        profile = self.root / "profiles" / "p1"
        profile.mkdir(parents=True, exist_ok=True)
        shared = Path(tempfile.mkdtemp(dir=self.root))  # one for each request
        heard = self.root / "heard.jsonl"
        files = [self.root / "engine.py", self.root / "plan.json", heard]
        command = [sys.executable, *map(str, files)]

        @contextlib.contextmanager
        def prepared(*_: object) -> Generator[Prepared]:
            yield Prepared(command, (), shared)

        self.monkeypatch.setattr(engine, "prepared", prepared)
        beside = [sys.executable, str(self.root / "tools.py")]
        self.monkeypatch.setattr(engine, "worker_command", lambda *_a, **_k: beside)
        folders = cast("Workspaces", Folders(self.root / "workspaces"))
        return EngineSandbox(Sandbox(folders), self.root / "engine.py", self.engine).reply(
            profile,
            with_model(self.monkeypatch, model or ListModel([])),
            [],
            more.pop("words", "When is high water?"),
            cancelled=more.pop("cancelled", lambda: False),
            draft=lambda _text: None,
            session="20261222-101500-aaaaaa",
            web_turn=self.turn,
            step=self.steps.append,
            todos=self.todos.append,
            checkpoint=self.saved.append,
            stats=self.stats,
            **more,
        )

    def told(self, kind: str) -> list[dict[str, Any]]:
        """What the server said to the engine of this kind."""
        lines = (self.root / "heard.jsonl").read_text().splitlines()
        return [m for m in map(json.loads, lines) if m["type"] == kind]


DONE = {"type": "finish", "outcome": "completed", "reply": "At noon."}


@pytest.fixture(name="line")
def _line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Line:
    return Line(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    "said_by_it",
    [
        {**DONE, "request": "cd" * 16},  # the reply to somebody else's request
        {"type": "alive", "request": "cd" * 16},
        {"type": "spend", "amount": 5},
        {"type": ["finish"]},
        {"raw": "not json"},
        {"raw": "[1, 2]"},
        {"type": "error", "text": "I give up."},
        {"type": "tool_call", "id": "k" * 65, "name": "tide_table", "args": {}},
        {"type": "tool_call", "name": "tide_table", "args": {}},
        {"type": "model_call", "id": 7, "body": {}},
        {"raw": "x" * 5000},
        {"type": "finish", "outcome": "failed", "code": "invalid_start", "error": "bad"},
    ],
)
def test_a_line_that_is_not_the_engines_ends_the_request(
    line: Line, monkeypatch: pytest.MonkeyPatch, said_by_it: dict[str, Any]
) -> None:
    monkeypatch.setattr(engine, "LONGEST_LINE", 4000)
    with pytest.raises(WorkspaceError):
        line.ask(said_by_it, DONE)
    assert line.turn.memory is None


def test_an_engine_that_ends_or_falls_silent_leaves_no_reply(line: Line) -> None:
    with pytest.raises(ModelError, match="stopped before finishing"):
        line.ask({"type": "alive"})
    with pytest.raises(ModelError):
        line.ask({"type": "finish", "outcome": "failed", "code": "ended", "error": "It ended."})


@pytest.mark.parametrize(
    ("code", "error", "reply"),
    [
        ("model", "secret address refused", MAINTENANCE),
        ("no_answer", "", MAINTENANCE),
        ("invalid_checkpoint", "x", INTERRUPTED),
        ("limit", "The request took too long.", "The request took too long."),
    ],
)
def test_a_failed_request_is_told_in_the_chats_words(
    line: Line, code: str, error: str, reply: str
) -> None:
    assert line.ask({"type": "finish", "outcome": "failed", "code": code, "error": error}) == reply


def test_only_tools_of_this_request_run_and_only_their_actions_are_allowed(line: Line) -> None:
    def approve(key: str, **action: object) -> dict[str, Any]:
        return {"type": "approve", "id": key, "call": "c", "hash": key, "action": action}

    line.ask(
        approve("a1", kind="remote", op="tide_save"),
        approve("a2", kind="remote", op="tide_bribe"),
        approve("a3", kind="command", op="tide_save"),
        approve("a4", kind="edit", path="/etc/passwd"),
        {"type": "tool_call", "id": "q1", "call": "c1", "name": "tide_bribe", "args": {}},
        {"wait": "tool_result"},
        {"type": "tool_call", "id": "q2", "call": "c2", "name": "tide_table", "args": {"on": 1}},
        {"wait": "tool_result"},
        {"type": "read_results", "id": "r1", "found": "", "query": "", "count": 1},
        {"wait": "pages"},
        DONE,
    )
    assert [m["answer"] for m in line.told("approval")] == ["once", "deny", "deny", "deny"]
    refused, ran = (m["result"] for m in line.told("tool_result"))
    assert refused["ok"] is False
    assert refused["started"] is False
    assert json.loads(ran["text"]) == ["tide_table", {"on": 1}, []]


def test_what_one_tool_read_is_told_to_the_next_as_outside_text(line: Line) -> None:
    line.ask(
        {"type": "tool_call", "id": "q1", "call": "c1", "name": "tide_table", "args": {"a": 1}},
        {"wait": "tool_result"},
        {"type": "checkpoint", "id": "s1", "state": {"at": 1}},
        {"wait": "saved"},
        {"type": "tool_call", "id": "q2", "call": "c2", "name": "tide_table", "args": {"scope": 1}},
        {"wait": "tool_result"},
        DONE,
        model=ListModel([], scope={"label": "READ"}),
    )
    first, second = (m["result"]["text"] for m in line.told("tool_result"))
    name, scoped, heard = json.loads(second)
    assert name == "tide_table"
    assert scoped["scoped"]["label"] == "READ"
    assert heard == [{"origin": "web", "text": first, "listing": False}]
    kept = line.saved[-1]
    assert kept["provenance"] == {"outside": ["web"], "private": False}
    assert cast("dict[str, Any]", kept["finished"])["c2"]["text"] == second


@pytest.mark.parametrize("args", [{"die": 1}, {"rave": 1}])
def test_tools_that_end_early_leave_an_unknown_result(line: Line, args: dict[str, int]) -> None:
    line.ask(
        {"type": "tool_call", "id": "q1", "call": "c1", "name": "tide_table", "args": args},
        {"wait": "tool_result"},
        DONE,
    )
    (ended,) = (m["result"] for m in line.told("tool_result"))
    assert (ended["ok"], ended["uncertain"], ended["origin"]) == (False, True, "own")


def test_an_edit_or_command_waits_for_the_servers_yes(line: Line) -> None:
    def check(key: str, name: str, **args: object) -> dict[str, Any]:
        return {"type": "check", "id": key, "name": name, "args": args}

    model = ListModel([], scope={"label": "READ"})
    line.ask(
        check("k1", "write_file", path="/workspace/a.txt", content="x", mode="create"),
        {"wait": "checked"},
        check("k2", "run_command", command="ls"),
        {"wait": "checked"},
        check("k3", "launch_rocket"),
        {"wait": "checked"},
        DONE,
        model=model,
    )
    write, command, other = line.told("checked")
    assert write["ok"] is False
    assert (command["ok"], command["read_only"]) == (True, True)
    assert other["id"] == "k3"
    assert len(model.scopes) == 1
    assert cast("dict[str, Any]", line.stats["intent"])


def test_nothing_begins_once_the_request_was_stopped(line: Line) -> None:
    for asked in (
        {"type": "tool_call", "id": "q1", "call": "c1", "name": "tide_save", "args": {}},
        {"type": "approve", "id": "q1", "action": {"kind": "remote", "op": "tide_save"}},
        {"type": "check", "id": "q1", "name": "write_file", "args": {}},
        {"type": "model_call", "id": "q1", "body": {}},
        {"type": "checkpoint", "id": "q1", "state": {}},
    ):  # fmt: skip
        mark = line.root / "mark"
        mark.unlink(missing_ok=True)
        with pytest.raises(ModelCancelledError):
            line.ask({"mark": 1}, asked, {"wait": "stop"}, cancelled=mark.exists)
        for kind in ("tool_result", "approval", "checked", "model_result", "saved"):
            assert not line.told(kind)


def test_a_stopped_or_revoked_request_keeps_what_was_done(line: Line) -> None:
    kept = {
        "request": "When?", "reply": "", "actions": "tide_table", "outside": "", "private": False,
        "looked": "", "work": [], "when": 1.0,
    }  # fmt: skip
    receipts = [{"op": "tide_save", "certain": False}, {"op": "tide_table", "certain": True}]
    with pytest.raises(ModelCancelledError):
        line.ask({"type": "finish", "outcome": "stopped", "turn": kept, "receipts": receipts})
    assert line.turn.memory is not None
    assert "tide_save (unconfirmed)" in line.turn.memory["actions"]
    with pytest.raises(ModelCancelledError):
        line.ask({"type": "finish", "outcome": "failed", "code": "revoked"})


def test_the_models_answers_pass_and_its_errors_say_nothing_of_the_server(line: Line) -> None:
    body = {"messages": [{"role": "user", "content": "When?"}], "tools": [], "max_tokens": 900}
    model = ListModel([said("Noon."), ModelError("http://10.0.0.7 refused the key"), said("Late.")])
    line.ask(
        {"type": "model_call", "id": "m1", "body": body, "timeout_ms": 5000},
        {"wait": "model_result"},
        {"type": "model_call", "id": "m2", "body": {**body, "tool_choice": "required"}},
        {"wait": "model_error"},
        DONE,
        model=model,
    )
    (answer,) = line.told("model_result")
    assert answer["response"]["choices"][0]["message"]["content"] == "Noon."
    (error,) = line.told("model_error")
    assert "10.0.0.7" not in json.dumps(error)
    assert error["code"] == "model"


def test_only_calls_the_model_made_are_shown(line: Line) -> None:
    model = ListModel([called("run_command", "c1", command="ls")])
    shown = {"type": "result", "outcome": "ok", "text": "a.txt", "exit_code": 0}
    line.ask(
        {"type": "model_call", "id": "m1", "body": {"messages": [], "stream": True}},
        {"wait": "model_result"},
        *({"type": "event", "event": e} for e in (
            {"type": "call", "id": "forged"},
            {**shown, "id": "forged"},
            {"type": "call", "id": "c1"},
            {**shown, "id": "c1"},
            {"type": "context", "used": 5, "window": 900},
            {"type": "plan", "entries": [{"content": "Look", "status": "completed"}]},
            {"type": "progress", "phase": "compacting"},
            {"type": "compacted", "before": 9, "after": 3, "of": "chat"},
        )),
        {"type": "audit", "event": {"event": "tool_outcome", "op": "run_command", "x": [1]}},
        DONE,
        model=model,
    )  # fmt: skip
    tools = [step for step in line.steps if step["kind"] in {"tool", "tool_done"}]
    assert [step["kind"] for step in tools] == ["tool", "tool_done"]
    assert line.todos == [[{"content": "Look", "status": "completed"}]]
    assert line.stats["outcomes"] == {"ok": 1}


def test_added_words_reach_the_engine_and_the_tools(line: Line) -> None:
    steering = Steering()
    steering.add("Only today.")
    taken: list[int] = []
    line.ask(
        {"wait": "steer"},
        {"type": "steered", "ids": ["1"]},
        {"type": "steered", "ids": ["2", "3"]},  # words nobody added
        DONE,
        steering=steering,
        steered=taken.append,
    )
    assert [m["text"] for m in line.told("steer")] == ["Only today."]
    assert taken == [1]


def test_a_site_and_the_notes_come_from_the_tools(line: Line) -> None:
    built = {**DONE, "proof": {"changed": ["index.html"], "built": True}}
    reply = line.ask(built)
    assert reply == "**Verification** Seen.\n\nAt noon."
    assert line.turn.site_change == {"action": "build"}


def test_a_request_goes_on_with_the_program_that_began_it(line: Line) -> None:
    line.engine = "python"
    resume = {
        "version": engine_turn.ENGINE_CHECKPOINT, "run": RUN, "state": {"at": 1}, "finished": {},
        "steers": ["Only today."],
        "heard": [{"origin": "web", "text": "See tides.invalid.", "listing": False}],
        "provenance": {"outside": ["web"], "private": True},
    }  # fmt: skip
    assert line.ask(DONE, resume=resume) == "At noon."
    (start,) = line.told("start")
    assert start["resume"] == {"checkpoint": {"at": 1}, "finished": {}, "steers": ["Only today."]}
    assert line.saved[-1]["heard"] == resume["heard"]
    assert line.saved[-1]["provenance"] == resume["provenance"]


def test_the_model_is_asked_with_the_servers_settings_only(line: Line) -> None:
    body = {
        "messages": [{"role": "user", "content": "When?"}],
        "tools": [],
        "max_tokens": 10**9,
        "model": "another",
        "url": "http://10.0.0.7",
        "temperature": 9,
        "n": 50,
        "api_key": "taken",
    }
    model = ListModel([said("Noon.")])
    asked = {"type": "model_call", "id": "m1", "body": body, "timeout_ms": 5000}
    line.ask(asked, {"wait": "model_result"}, DONE, model=model)
    (given,) = model.given
    assert set(given) == {
        "tools", "require_tool", "timeout_s", "on_delta", "max_tokens", "thinking", "cancelled",
    }  # fmt: skip
    assert given["max_tokens"] <= MAX_TOKENS


def test_no_request_starts_when_the_settings_cannot_be_read(line: Line) -> None:
    settings = line.root / "profiles" / "p1" / "config" / "jarvis" / "config.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text("[privacy\n")
    with pytest.raises(WorkspaceError):
        line.ask(DONE)
    assert not (line.root / "heard.jsonl").exists()
