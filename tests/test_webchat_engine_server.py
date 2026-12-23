"""The server's side of the Rust engine's line, against an engine that is not to be trusted.

The engine here is a small script that says whatever a test has it say, as a broken or taken over
sandbox could. The tools beside it are a script too. What the real programs do together is in
`test_webchat_engine.py` and `test_webchat_both.py`.
"""

import contextlib
import json
import os
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from webchat_engine import REFUSED, FilterProgram, Folders, ListModel, called, said, with_model

from jarvis import config
from jarvis.agent.constants import LOOKED_ENOUGH, MAINTENANCE
from jarvis.audit import AuditLog
from jarvis.model import ModelCancelledError, ModelError
from jarvis.pictures import Picture
from jarvis.ratelimit import ActionRate
from jarvis.transcript import Transcript
from jarvis_host.enginelink import MAX_TOKENS, PROTOCOL
from jarvis_host.web.found import Found
from jarvis_host.webchat import engine, engine_turn, filterswitch, webfilter
from jarvis_host.webchat.attachments import UNREAD_PICTURES
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.engine_sandbox import Prepared
from jarvis_host.webchat.engine_scope import RequestLimits
from jarvis_host.webchat.engine_shut import UNMASKED
from jarvis_host.webchat.proof import INTERRUPTED
from jarvis_host.webchat.sandbox import Limits, Sandbox
from jarvis_host.webchat.site_tools import INCOMPLETE
from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.turn_memory import stopped_turn
from jarvis_host.webchat.web_state import WebTurn, snapshot_web_state
from jarvis_host.webchat.wire import clean_checkpoint
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis.operations import Request
    from jarvis_host.webchat.engine_model import OwnCalls
    from jarvis_host.webchat.workspaces import Workspaces

RUN = "ab" * 16
# Says the lines of its plan, waits where it says "wait", and keeps what it was told.
ENGINE = """
import json, pathlib, sys, time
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
    elif "holds" in step:  # what comes next is long on its way
        time.sleep(step["holds"])
    elif "beats" in step:
        while not time.sleep(0.05):
            print(json.dumps({"request": run, "type": "alive"}), flush=True)
    elif "mark" in step:
        pathlib.Path(sys.argv[2]).with_name("mark").touch()
    elif "until" in step:  # a file is there
        while not pathlib.Path(sys.argv[2]).with_name(step["until"]).exists():
            time.sleep(0.01)
    else:
        alone = {"following": 0} if step.get("type") == "tool_call" else {}
        print(json.dumps({"request": run, **alone, **step}), flush=True)
"""
# Offers four tools, and answers `tide_table` and `browser_open` only.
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
        tools.append(tool("browser_open", False))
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
        if deep := call["args"].get("nest"):
            print("[" * deep, flush=True)
            continue
        if call["args"].get("scope"):
            say({"scope": 1})
            call["args"] = json.loads(sys.stdin.readline())
        if link := call["args"].get("link"):
            call["args"]["left"] = left = []
            for _ in range(2):
                say({"leaves": link if isinstance(link, list) else [link]})
                left.append(json.loads(sys.stdin.readline())["left"])
        if call["args"].get("wait"):
            continue
        if call["args"].get("counts"):
            call["args"]["following"] = call["following"]
        told = [call["name"], call["args"], call["heard"], call["marks"]]
        text = json.dumps(told[: 4 if call["marks"]["outside"] else 3])
        result = {"id": call["id"], "ok": "fail" not in call["args"], "text": text}
        if state := call["args"].get("state"):
            result["web_state"] = state
        result["more"] = {"seconds": 9000}  # which is not for it to grant
        say({"result": {**result, "origin": call["args"].get("from", "web")}})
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
    commands: bool = True
    limits: Limits = field(default_factory=lambda: Limits.from_config(config.Config()))
    filters: FilterProgram = field(default_factory=FilterProgram)

    def ask(
        self,
        *plan: dict[str, Any],
        model: ListModel | None = None,
        **more: Any,  # ruff: ignore[any-type] - whatever `reply` takes
    ) -> str:
        """Run one request with an engine that says `plan`."""
        (self.root / "plan.json").write_text(json.dumps(plan))
        (self.root / "engine.py").write_text(ENGINE)
        fits(self.root / "jarvis-engine")  # which is asked for its version only
        (self.root / "tools.py").write_text(TOOLS)
        profile = self.root / "profiles" / "p1"
        profile.mkdir(parents=True, exist_ok=True)
        shared = Path(tempfile.mkdtemp(dir=self.root))  # one for each request
        heard = self.root / "heard.jsonl"
        files = [self.root / "engine.py", self.root / "plan.json", heard]
        command = [sys.executable, *map(str, files)]

        @contextlib.contextmanager
        def prepared(*_: object) -> Generator[Prepared]:
            yield Prepared(command, (), shared, commands=self.commands)

        self.monkeypatch.setattr(engine, "prepared", prepared)
        beside = [sys.executable, str(self.root / "tools.py")]
        self.monkeypatch.setattr(engine, "worker_command", lambda *_a, **_k: beside)
        folders = cast("Workspaces", Folders(self.root / "workspaces"))
        return EngineSandbox(
            Sandbox(folders, limits=self.limits),
            self.root / "jarvis-engine",
            filters=self.filters,
        ).reply(
            profile,
            with_model(self.monkeypatch, model or ListModel([])),
            more.pop("history", []),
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


def fits(program: Path) -> None:
    """Put a program there that says it is an engine for this version."""
    says = f"#!/bin/sh\necho jarvis-engine 0.1.0 protocol {PROTOCOL}\n"
    program.write_text(says, encoding="utf-8")
    program.chmod(0o755)


DONE = {"type": "finish", "outcome": "completed", "reply": "At noon."}
_CALL = {"type": "tool_call", "id": "q1", "call": "c1", "name": "tide_table", "args": {}}
READ = {"request": "", "reply": "", "outside": "web", "private": False}
OUTSIDE = [
    {"role": "user", "content": "What does the page say?"},
    {"role": "assistant", "content": "It is about boats.", "memory": READ},
]


def _added(words: str) -> Steering:
    steering = Steering()
    steering.add(words)
    return steering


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
        {**_CALL, "following": None},
        {**_CALL, "following": -1},
        {**_CALL, "following": True},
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


def test_a_line_nested_too_deep_to_read_ends_the_request(line: Line) -> None:
    with pytest.raises(WorkspaceError):
        line.ask({"raw": "[" * 200_000}, DONE)


def test_an_engine_that_only_says_it_is_there_ends_with_the_requests_time(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Limits, "worker_s", lambda _self: 0.5)
    monkeypatch.setattr(engine, "END_S", 0.1)
    with pytest.raises(ModelError, match="stopped before finishing"):
        line.ask({"beats": 1})


def test_half_a_character_ends_no_request(line: Line) -> None:
    """A cut emoji cannot be written as UTF-8, wherever it comes from."""
    half = "Noon \ud83d."
    calls = called("tide_table", at=half)
    arguments = calls["tool_calls"][0]["function"]["arguments"]
    assert "\\ud83d" in arguments  # written out, as a model does: it only breaks when read
    reply = line.ask(
        {"type": "model_call", "id": "q1", "body": {"stream": True}},
        {"wait": "model_result"},
        {"type": "model_call", "id": "q2", "body": {"stream": True}},
        {"wait": "model_result"},
        {"type": "event", "event": {"type": "call", "id": "call_tide_table"}},
        {"type": "tool_call", "id": half, "call": half, "name": "tide_table", "args": {"at": half}},
        {"wait": "tool_result"},
        {**DONE, "reply": half},
        model=ListModel([said(half), calls]),
        words=half,
    )
    assert reply == "Noon \N{REPLACEMENT CHARACTER}."
    for kind in ("start", "model_result", "tool_result"):
        assert "\N{REPLACEMENT CHARACTER}" in json.dumps(line.told(kind), ensure_ascii=False)
    assert "\N{REPLACEMENT CHARACTER}" in json.dumps(line.steps, ensure_ascii=False)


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
    name, scoped, heard, _ = json.loads(second)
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


def test_tools_that_say_what_nobody_can_read_leave_an_unknown_result(line: Line) -> None:
    line.ask(
        {"type": "tool_call", "id": "q1", "name": "tide_table", "args": {"nest": 100_000}},
        {"wait": "tool_result"},
        DONE,
    )
    (ended,) = (m["result"] for m in line.told("tool_result"))
    assert (ended["ok"], ended["uncertain"]) == (False, True)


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


def _limited(line: Line, **chat: int) -> None:
    line.limits = Limits.from_config(config.Config(chat=config.ChatConfig.model_validate(chat)))


def test_after_so_many_lookups_a_request_may_only_answer(line: Line) -> None:
    _limited(line, max_lookups=1)
    call = {"type": "tool_call", "call": "c1", "name": "tide_table", "args": {}}
    check = {"type": "check", "id": "k1", "name": "run_command", "args": {"command": "ls"}}
    plan = [
        {**call, "id": "q1"},
        {"wait": "tool_result"},
        {**call, "id": "q2"},
        {"wait": "tool_result"},
        check,
        {"wait": "checked"},
        DONE,
    ]
    line.ask(*plan)
    first, second = (m["result"] for m in line.told("tool_result"))
    assert first["ok"] is True
    assert (second["ok"], second["started"], second["text"]) == (False, False, LOOKED_ENOUGH)
    assert line.told("checked")[0]["text"] == LOOKED_ENOUGH


def test_a_thorough_request_may_look_up_more(line: Line) -> None:
    _limited(line, max_lookups=1, thorough_lookups=2)
    deep = called("tide_table", "c1", depth="thorough")
    ask = {"type": "model_call", "id": "m1", "body": {"messages": [], "stream": True}}
    call = {"type": "tool_call", "name": "tide_table"}
    line.ask(
        ask,
        {"wait": "model_result"},
        {**call, "id": "q1", "call": "c1", "args": {"depth": "thorough"}},
        {"wait": "tool_result"},
        {**call, "id": "q2", "call": "c2", "args": {}},
        {"wait": "tool_result"},
        {**call, "id": "q3", "call": "c3", "args": {}},
        {"wait": "tool_result"},
        DONE,
        model=ListModel([deep]),
    )
    assert [m["result"]["ok"] for m in line.told("tool_result")] == [True, True, False]


def _table(question: str, **args: object) -> dict[str, Any]:
    name, call = "tide_table", f"c{question}"
    return {"type": "tool_call", "id": question, "call": call, "name": name, "args": args}


def test_lookups_under_way_count_and_the_next_waits_for_them(line: Line) -> None:
    ended = {"wait": "tool_result"}
    _limited(line, max_lookups=2)
    line.ask(_table("q1"), _table("q2"), _table("q3"), ended, ended, ended, DONE)
    results = {m["id"]: m["result"] for m in line.told("tool_result")}
    assert [results[key]["ok"] for key in ("q1", "q2", "q3")] == [True, True, False]
    assert results["q3"]["text"] == LOOKED_ENOUGH
    audit = line.root / "profiles" / "p1" / "state" / "jarvis" / "audit.jsonl"
    (capped,) = (
        row for row in map(json.loads, audit.read_text().splitlines())
        if row["event"] == "lookups_capped"
    )  # fmt: skip
    assert (capped["op"], capped["lookups"]) == ("tide_table", 2)
    # Neither a look-up that failed nor what never left the PC takes a place.
    line.ask(_table("q1", fail=1), _table("q2", **{"from": "own"}), _table("q3"), _table("q4"),
             ended, ended, ended, ended, DONE)  # fmt: skip
    assert [m["result"]["ok"] for m in line.told("tool_result")] == [False, True, True, True]


def test_a_lookup_that_waits_can_be_withdrawn_and_no_question_is_asked_twice(line: Line) -> None:
    _limited(line, max_lookups=1)
    line.ask({**_table("q1"), "name": ""}, {"wait": "tool_result"}, DONE)  # answered as any other
    withdraw = {"type": "cancel", "id": "q2"}
    line.ask(_table("q1", wait=1), _table("q2"), withdraw, {"wait": "tool_result"}, DONE)
    (told,) = line.told("tool_result")
    assert (told["id"], told["result"]["started"]) == ("q2", False)
    under_way = _table("q1", wait=1)
    for asked in ([under_way, under_way], [under_way, _table("q2"), _table("q2")]):
        with pytest.raises(WorkspaceError):
            line.ask(*asked, {"wait": "tool_result"}, DONE)


def test_lookups_are_counted_over_a_restart_until_the_user_says_more(line: Line) -> None:
    _limited(line, max_lookups=1)
    save = {"type": "checkpoint", "state": {"at": 1}}
    line.ask(_table("q1"), {"wait": "tool_result"}, save, DONE)
    kept = line.saved[-1]
    ended = {"wait": "tool_result"}
    line.ask(_table("q2"), ended, DONE, resume=kept)
    assert line.told("tool_result")[0]["result"]["text"] == LOOKED_ENOUGH
    said = ({"wait": "steer"}, {"type": "steered", "ids": ["1"]})
    line.ask(*said, _table("q2"), ended, DONE, resume=kept, steering=_added("And at night?"))
    assert line.told("tool_result")[0]["result"]["ok"] is True


def test_a_thorough_look_gets_its_time_and_steps_once(line: Line) -> None:
    _limited(line, max_lookups=1, thorough_lookups=5, max_seconds=60, thorough_seconds=100,
             no_progress_calls=7, tool_text_chars=3000)  # fmt: skip
    model = ListModel([called("tide_table", "c1", depth="thorough")])
    ask = {"type": "model_call", "id": "m1", "body": {"messages": [], "stream": True}}
    save = {"type": "checkpoint", "state": {"at": 1}}
    deep = {**_table("q1", depth="thorough"), "call": "c1"}
    ended = {"wait": "tool_result"}
    line.ask(ask, {"wait": "model_result"}, save, deep, ended, _table("q2"), ended, DONE,
             model=model)  # fmt: skip
    first, second = (m["result"] for m in line.told("tool_result"))
    assert first["more"] == {"seconds": 40, "steps": 4, "calls": 4}
    assert "more" not in second
    (before,) = line.told("start")
    assert before["limits"]["no_progress_calls"] == 7
    assert before["limits"]["tool_text_chars"] == 3000
    # The engine keeps what it was granted, or finds it with the result after a restart.
    finished = cast("dict[str, Any]", line.saved[-1]["finished"])
    assert finished["c1"]["more"] == first["more"]
    line.ask(DONE, resume=line.saved[-1])
    (after,) = line.told("start")
    assert after["limits"] == before["limits"]


def test_tools_that_ended_answer_the_next_call_too(line: Line) -> None:
    call = {"type": "tool_call", "call": "c1", "name": "tide_table"}
    line.ask(
        {**call, "id": "q1", "args": {"die": 1}},
        {"wait": "tool_result"},
        {**call, "id": "q2", "args": {}},
        {"wait": "tool_result"},
        DONE,
    )
    _, second = (m["result"] for m in line.told("tool_result"))
    assert (second["ok"], second["started"], second["uncertain"]) == (False, False, False)


def test_outside_text_is_told_to_the_next_tool_that_runs(line: Line) -> None:
    call = {"type": "tool_call", "call": "c1", "name": "tide_table", "args": {}}
    line.ask(
        {**call, "id": "q1"},
        {"wait": "tool_result"},
        {**call, "id": "q2", "name": "tide_bribe"},  # no such tool: nobody was told
        {"wait": "tool_result"},
        {**call, "id": "q3"},
        {"wait": "tool_result"},
        DONE,
        history=OUTSIDE,
    )
    first, _, third = (m["result"]["text"] for m in line.told("tool_result"))
    _, _, heard, marks = json.loads(third)
    assert [row["text"] for row in heard] == [first]
    assert marks == {"outside": ["memory", "web"], "first": ["web"], "lost": []}


def _asks(key: str, name: str = "tide_table", **args: object) -> dict[str, Any]:
    return {"type": "tool_call", "id": key, "call": key, "name": name, "args": args}


def _ran(line: Line) -> dict[str, dict[str, Any]]:
    return {m["id"]: m["result"] for m in line.told("tool_result")}


def test_nothing_goes_to_the_web_without_a_yes(line: Line) -> None:
    wait = {"wait": "tool_result"}

    def refuses(sent: list[str]) -> str | Exception:
        if "timeout" in sent[0]:
            return ModelError("The server did not answer.")
        return "refuse" if "bad" in sent[0] else "maybe" if "unclear" in sent[0] else "allow"

    model = ListModel([], refuses=refuses)
    names = ("good", "bad", "unclear", "timeout")
    asked = [part for name in names for part in (_asks(name, where=name), wait)]
    line.ask(*asked, DONE, model=model)
    ran = _ran(line)
    assert json.loads(ran["good"]["text"])[1] == {"where": "good"}
    assert ran["bad"] == {
        "ok": False,
        "started": False,
        "uncertain": False,
        "reason": "blocked",
        "text": REFUSED,
        "origin": "own",
    }
    for name in ("unclear", "timeout"):
        assert (ran[name]["reason"], ran[name]["started"]) == ("incomplete", False)
        assert "can be tried again" in ran[name]["text"]
    assert model.judged[0] == {
        "requests": [{"about_to": "use the tool tide_table", "sends": '{"where": "good"}'}],
        "user": "When is high water?",
    }
    logged = (line.root / "profiles/p1/state/jarvis/audit.jsonl").read_text()
    assert "bad" not in logged


@pytest.mark.parametrize("fails", [RuntimeError, ValueError, TimeoutError])
def test_a_judge_that_breaks_gives_no_yes(line: Line, fails: type[Exception]) -> None:
    def breaks(*_: object, **_more: object) -> None:
        raise fails

    line.monkeypatch.setattr(line.filters, "call", breaks)
    line.ask(_asks("q1"), {"wait": "tool_result"}, DONE)
    result = _ran(line)["q1"]
    assert (result["reason"], result["started"]) == ("incomplete", False)
    assert "can be tried again" in result["text"]


@pytest.mark.parametrize("gives", [{}, {"too_long": True}, {"messages": "no"}])
def test_nothing_goes_to_the_web_when_it_cannot_be_asked_about(
    line: Line, gives: dict[str, Any]
) -> None:
    line.filters.gives = gives
    model = ListModel([])
    line.ask(_asks("q1"), {"wait": "tool_result"}, DONE, model=model)
    result = _ran(line)["q1"]
    assert not result["started"]
    assert "nothing was sent" in result["text"]
    assert not model.judged


def test_a_link_is_judged_by_where_it_leads(line: Line) -> None:
    model = ListModel([], refuses=lambda sent: "refuse" if "bad" in sent[0] else "allow")
    links = ("https://good.example/", "https://bad.example/")
    calls = [
        part
        for link in links
        for part in (_asks(link, "browser_open", link=link), {"wait": "tool_result"})
    ]
    line.ask(*calls, DONE, model=model)
    good, bad = (json.loads(result["text"])[1]["left"] for result in _ran(line).values())
    assert (good, bad) == ([[""], [""]], [[REFUSED], [REFUSED]])
    assert [asked["requests"] for asked in model.judged] == [
        [{"about_to": "open a web page", "sends": link}] for link in links for _ in range(2)
    ]


def test_what_an_allowed_search_listed_is_free_in_the_same_request_too(line: Line) -> None:
    road = webfilter.Road("open a web page", frozenset({"state"}))
    line.monkeypatch.setattr(webfilter, "ROADS", {"tide_table": road})
    found, model, wait = Found(), ListModel([]), {"wait": "tool_result"}
    found.listed.last, found.listed.items[1] = 1, "https://listed.example/"
    line.ask(
        _asks("q1", url="https://a.example/", state=snapshot_web_state(found)),
        wait,
        _asks("q2", url="https://listed.example/"),
        wait,
        DONE,
        model=model,
    )
    assert all(result["ok"] for result in _ran(line).values())
    assert [asked["requests"][0]["sends"] for asked in model.judged] == ["https://a.example/"]


def test_what_a_search_listed_stays_after_a_call_that_was_refused(line: Line) -> None:
    road = webfilter.Road("open a web page", frozenset({"state"}))
    line.monkeypatch.setattr(webfilter, "ROADS", {"tide_table": road})
    found, wait = Found(), {"wait": "tool_result"}
    model = ListModel([], refuses=lambda sent: "refuse" if "bad" in sent[0] else "allow")
    found.listed.last, found.listed.items[1] = 1, "https://listed.example/"
    line.ask(
        _asks("q1", url="https://a.example/", state=snapshot_web_state(found)),
        wait,
        _asks("q2", url="https://bad.example/"),
        wait,
        _asks("q3", url="https://listed.example/"),
        wait,
        _asks("q4", url="https://bad.example/again"),
        wait,
        DONE,
        model=model,
    )
    assert [result["ok"] for result in _ran(line).values()] == [True, False, True, False]
    assert not any("listed.example" in str(asked["requests"]) for asked in model.judged)
    assert "https://listed.example/" in str(line.turn.current)


def test_a_question_that_names_no_call_gets_its_result_all_the_same(line: Line) -> None:
    ask = {**_asks("q1"), "call": None}
    line.ask(ask, {"wait": "tool_result"}, DONE)
    assert _ran(line)["q1"]["ok"]
    assert line.saved[-1]["finished"] == {}


def test_one_request_reaches_only_so_many_sites_nobody_named(line: Line) -> None:
    model = ListModel([])
    links = [[f"https://s{n}.example/" for n in range(webfilter.MOST_SITES)], "https://s0.example/"]
    more = [["https://more.example/"], "https://s1.example/x"]
    wait = {"wait": "tool_result"}
    calls = [
        part
        for number, link in enumerate((*links, *more))
        for part in (_asks(f"q{number}", "browser_open", link=link), wait)
    ]
    line.ask(*calls, DONE, model=model)
    left = [json.loads(result["text"])[1]["left"][0] for result in _ran(line).values()]
    assert left == [[""] * webfilter.MOST_SITES, [""], [webfilter.TOO_MANY.text], [""]]
    assert "more.example" not in str(model.judged)


def test_the_owners_switch_holds_from_the_next_look_up(line: Line) -> None:
    for on in (False, True):
        filterswitch.switch("violence", on=on)
        line.ask(_asks("q1"), {"wait": "tool_result"}, DONE)
    asked = [args["off"] for name, args in line.filters.told if name == "filter_question"]
    assert asked == [["violence"], []]


def test_the_owners_own_requests_are_not_judged(line: Line) -> None:
    line.turn.web_owner = True
    wait = {"wait": "tool_result"}
    line.ask(_asks("q1"), wait, _asks("q2", "browser_open", link="https://a.example"), wait, DONE)
    assert _ran(line)["q1"]["ok"]
    assert json.loads(_ran(line)["q2"]["text"])[1]["left"][0] == [""]
    assert not line.filters.told


def test_what_waits_together_is_judged_together_and_alone_after_a_no(line: Line) -> None:
    first = threading.Event()

    def refuses(sent: list[str]) -> str:
        if "one" in sent[0]:
            (line.root / "judged").touch()
            first.wait(2)  # the others come meanwhile
        return "refuse" if any("bad" in text for text in sent) else "allow"

    model = ListModel([], refuses=refuses)
    calls = [_asks(name, where=name) for name in ("one", "two", "bad", "four")]
    calls.insert(1, {"until": "judged"})
    line.ask(*calls, *[{"wait": "tool_result"}] * 4, DONE, model=model)
    ran = _ran(line)
    assert {name for name, result in ran.items() if result["ok"]} == {"one", "two", "four"}
    assert [len(asked["requests"]) for asked in model.judged] == [1, 3, 1, 1, 1]


def _heard(result: dict[str, Any]) -> list[object]:
    """What the tools there knew of outside text when they ran it."""
    return json.loads(result["text"])[2]


@pytest.mark.parametrize("judged", [False, True])
def test_nothing_runs_before_all_calls_that_begin_together_are_decided(
    line: Line, monkeypatch: pytest.MonkeyPatch, judged: bool
) -> None:
    """However long the next call or its yes is on its way, no result comes before it."""
    if not judged:
        monkeypatch.setattr("jarvis_host.webchat.engine_turn.leaving", lambda *_: None)

    def refuses(sent: list[str]) -> str:
        time.sleep(0.2 if "two" in sent[0] else 0)
        return "refuse" if any("bad" in text for text in sent) else "allow"

    calls = [
        {**_asks("one", where="one"), "following": 2},
        {"holds": 0.4},
        {**_asks("bad", "tide_table" if judged else "tide_none", where="bad"), "following": 1},
        {"holds": 0.4},
        _asks("two", where="two"),
    ]
    line.ask(
        *calls, *[{"wait": "tool_result"}] * 3, _asks("last", where="one"),
        {"wait": "tool_result"}, DONE, model=ListModel([], refuses=refuses),
    )  # fmt: skip
    ran = _ran(line)
    assert {key: result["ok"] for key, result in ran.items()} == {
        "one": True, "bad": False, "two": True, "last": True,
    }  # fmt: skip
    assert (_heard(ran["one"]), _heard(ran["two"])) == ([], [])
    assert len(_heard(ran["last"])) == 2


def test_of_calls_that_begin_together_only_the_withdrawn_one_does_not_run(line: Line) -> None:
    ended = {"wait": "tool_result"}
    withdraw = {"type": "cancel", "id": "one"}
    first = {**_asks("one", where="one"), "following": 1}
    line.ask(first, withdraw, ended, _asks("two", where="two"), ended, DONE)
    ran = _ran(line)
    assert (ran["one"]["ok"], ran["one"]["started"], ran["two"]["ok"]) == (False, False, True)

    def refuses(_sent: list[str]) -> str:
        time.sleep(0.3)
        return "allow"

    model = ListModel([], refuses=refuses)  # withdrawn while both are judged
    line.ask(first, _asks("two", where="two"), withdraw, ended, ended, DONE, model=model)
    ran = _ran(line)
    assert (ran["one"]["ok"], ran["one"]["started"], ran["two"]["ok"]) == (False, False, True)


def test_the_tools_are_told_how_many_calls_begin_together(line: Line) -> None:
    """They begin none of them before they have decided all."""
    ended = {"wait": "tool_result"}
    three = [_asks(key, where=key, counts=True) for key in ("one", "two", "three")]
    calls = [{**call, "following": left} for call, left in zip(three, (2, 1, 0), strict=True)]
    line.ask(*calls, ended, ended, ended, _asks("last", where="last", counts=True), ended, DONE)
    counts = {key: json.loads(told["text"])[1]["following"] for key, told in _ran(line).items()}
    assert counts == {"one": 2, "two": 1, "three": 0, "last": 0}


def test_calls_begin_once_the_only_judged_one_beside_them_is_withdrawn(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, over = engine_turn.leaving, threading.Event()

    def leaving(name: str, args: dict[str, Any], *more: Any) -> object:  # ruff: ignore[any-type] - passed on
        return None if args.get("where") == "two" else real(name, args, *more)

    def refuses(_sent: list[str]) -> str:
        over.wait(1)
        return "allow"

    monkeypatch.setattr(engine_turn, "leaving", leaving)
    withdraw = [{"holds": 0.2}, {"type": "cancel", "id": "one"}]
    ended = {"wait": "tool_result"}
    first = {**_asks("one", where="one"), "following": 1}
    model = ListModel([], refuses=refuses)
    line.ask(first, _asks("two", where="two"), *withdraw, ended, ended, DONE, model=model)
    over.set()
    ran = _ran(line)
    assert (ran["one"]["ok"], ran["one"]["started"], ran["two"]["ok"]) == (False, False, True)


def test_a_call_withdrawn_while_it_is_judged_never_runs(line: Line) -> None:
    waits = threading.Event()

    def refuses(_sent: list[str]) -> str:
        waits.wait(0.5)
        return "allow"

    model = ListModel([], refuses=refuses)
    line.ask(
        _asks("q1"),
        {"type": "cancel", "id": "q1"},
        {"wait": "tool_result"},
        _asks("q2"),
        {"wait": "tool_result"},
        DONE,
        model=model,
    )
    ran = _ran(line)
    assert (ran["q1"]["reason"], ran["q1"]["started"]) == ("cancelled", False)
    assert ran["q2"]["ok"]


def test_a_yes_for_a_withdrawn_call_is_none_for_the_next_of_its_name(line: Line) -> None:
    began = threading.Event()

    def refuses(sent: list[str]) -> str:
        if not began.is_set():
            began.set()
            time.sleep(0.5)  # the call is withdrawn, and its name is given to another one
        return "refuse" if any("bad" in text for text in sent) else "allow"

    wait = {"wait": "tool_result"}
    line.ask(
        _asks("q1", where="herons"),
        {"type": "cancel", "id": "q1"},
        wait,
        _asks("q1", where="bad"),
        wait,
        DONE,
        model=ListModel([], refuses=refuses),
    )
    results = [message["result"] for message in line.told("tool_result")]
    assert [(result["reason"], result["started"]) for result in results] == [
        ("cancelled", False),
        ("blocked", False),
    ]


def test_a_yes_after_the_user_stopped_starts_nothing(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked, started = threading.Event(), list[str]()

    def refuses(_sent: list[str]) -> str:
        asked.set()
        time.sleep(0.3)
        return "allow"

    real = engine.HostTools.start

    def start(self: engine.HostTools, key: str, *args: Any) -> None:  # ruff: ignore[any-type] - passed on
        started.append(key)
        real(self, key, *args)

    monkeypatch.setattr(engine.HostTools, "start", start)
    with contextlib.suppress(ModelCancelledError):
        line.ask(
            _asks("q1"),
            {"wait": "tool_result"},
            DONE,
            model=ListModel([], refuses=refuses),
            cancelled=asked.is_set,
        )
    assert asked.is_set()
    assert not started


def test_a_yes_that_comes_with_the_stop_starts_nothing(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[bool] = []  # what the request was told since the yes: stopped, but for the first
    answered, started = threading.Event(), list[str]()
    real = EngineSandbox.checks

    def checks(
        self: EngineSandbox, own: OwnCalls, request: Request, wake: Callable[[], None]
    ) -> webfilter.Checks:
        def rings() -> None:
            answered.set()  # the yes is there
            wake()

        return real(self, own, request, rings)

    def cancelled() -> bool:
        if answered.is_set():
            said.append(bool(said))
        return bool(said) and said[-1]

    monkeypatch.setattr(EngineSandbox, "checks", checks)
    monkeypatch.setattr(engine.HostTools, "start", lambda _self, key, *_: started.append(key))
    with contextlib.suppress(ModelCancelledError):
        line.ask(_asks("q1"), {"wait": "tool_result"}, DONE, cancelled=cancelled)
    assert said[:2] == [False, True]
    assert not started


def test_words_the_user_adds_are_judged_too(line: Line, monkeypatch: pytest.MonkeyPatch) -> None:
    forgot: list[str] = []
    monkeypatch.setattr(engine.CommandNetwork, "reworded", lambda _self: forgot.append("yes"))
    steering = _added("At the pier.")
    model = ListModel([])
    took = {"type": "steered", "ids": ["1"]}
    line.ask(
        {"wait": "steer"},
        _asks("q1"),
        {"wait": "tool_result"},
        took,
        _asks("q2"),
        {"wait": "tool_result"},
        DONE,
        model=model,
        steering=steering,
    )
    words = [asked["user"] for asked in model.judged]
    assert words == ["When is high water?", "When is high water?\nAt the pier."]
    assert forgot == ["yes"]  # what a command was allowed before it


@pytest.mark.parametrize("over", ["", "That is enough for now."])
def test_only_a_command_that_may_run_is_the_one_whose_hosts_are_judged(
    line: Line, monkeypatch: pytest.MonkeyPatch, over: str
) -> None:
    runs: list[str] = []
    monkeypatch.setattr(engine.RequestLimits, "allows", lambda *_: {"ok": True})
    monkeypatch.setattr(engine.Kept, "refused", lambda *_: over)
    monkeypatch.setattr(engine.CommandNetwork, "runs", lambda _self, command: runs.append(command))
    line.ask(
        {"type": "check", "id": "k1", "name": "run_command", "args": {"command": "ls"}},
        {"wait": "checked"},
        DONE,
    )
    (answer,) = line.told("checked")
    assert (answer["ok"], runs) == ((False, []) if over else (True, ["ls"]))


def test_a_check_that_fails_is_a_no(line: Line, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object) -> dict[str, object]:
        raise RuntimeError

    monkeypatch.setattr(engine.RequestLimits, "allows", broken)
    line.ask(
        {"type": "check", "id": "k1", "name": "write_file", "args": {}}, {"wait": "checked"}, DONE
    )
    (answer,) = line.told("checked")
    assert answer["ok"] is False


def test_a_tool_the_engine_does_not_have_gets_a_no_and_no_place_in_the_window(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[str] = []
    monkeypatch.setattr(engine.RequestLimits, "allows", lambda *_: {"ok": True})
    monkeypatch.setattr(engine.Kept, "refused", lambda _self, op: counted.append(op) or "")
    line.ask(
        {"type": "check", "id": "k1", "name": "launch_rocket", "args": {}},
        {"wait": "checked"},
        {"type": "check", "id": "k2", "name": "write_file", "args": {}},
        {"wait": "checked"},
        DONE,
    )
    assert [answer["ok"] for answer in line.told("checked")] == [False, True]
    assert counted == ["write_file"]


def test_an_action_that_cannot_be_counted_is_a_no(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> str:
        raise MemoryError

    monkeypatch.setattr(engine.Kept, "refused", broken)
    line.ask(
        {"type": "check", "id": "k1", "name": "run_command", "args": {"command": "ls"}},
        {"wait": "checked"},
        DONE,
    )
    (answer,) = line.told("checked")
    assert answer["ok"] is False


def test_a_check_that_ends_after_its_request_writes_nothing(tmp_path: Path) -> None:
    kept = engine.Kept(
        Transcript(tmp_path / "transcripts", "web"),
        AuditLog(tmp_path / "audit.jsonl"),
        "20261222-101500-aaaaaa",
        ActionRate(tmp_path / "actions.json", limit=1, window_s=60),
        tmp_path,
    )
    kept.end()
    assert kept.refused("write_file")
    assert not (tmp_path / "actions.json").exists()


@pytest.mark.parametrize(
    "asked",
    [
        {"type": "model_call", "body": {}},
        {"type": "tool_call", "call": "c", "name": "tide_table", "args": {"wait": 1}},
        {"type": "check", "name": "write_file", "args": {}},
    ],
)
def test_an_engine_that_asks_without_end_is_ended(
    line: Line, monkeypatch: pytest.MonkeyPatch, asked: dict[str, Any]
) -> None:
    slow = threading.Event()
    monkeypatch.setattr(engine.RequestLimits, "allows", lambda *_: {"ok": not slow.wait(5)})
    model = ListModel([lambda _: slow.wait(5) or said("Late.")] * 20)
    with pytest.raises(WorkspaceError):
        line.ask(*({**asked, "id": f"q{n}"} for n in range(20)), {"wait": "end"}, model=model)
    slow.set()


def test_a_check_that_outlives_its_request_writes_nowhere(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    allows, late = engine.RequestLimits.allows, threading.Event()
    answers: list[dict[str, object]] = []

    def slow(self: engine.RequestLimits, name: str, args: dict[str, object]) -> dict[str, object]:
        assert late.wait(20)
        answers.append(allows(self, name, args))
        return {"ok": True}  # even then

    monkeypatch.setattr(engine.RequestLimits, "allows", slow)
    line.ask({"type": "check", "id": "k1", "name": "run_command", "args": {"command": "ls"}}, DONE)
    away = line.root / "away"
    away.mkdir()
    # The folders the request had open are closed, and their numbers go to other files.
    taken = [os.open(away, os.O_RDONLY | os.O_DIRECTORY) for _ in range(64)]
    try:
        (check,) = [t for t in threading.enumerate() if t.name == "jarvis-web-check"]
        late.set()
        check.join(20)
    finally:
        for number in taken:
            os.close(number)
    assert answers[0]["ok"] is False
    assert not list(away.iterdir())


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


def test_a_request_that_breaks_off_keeps_what_may_have_been_done(line: Line) -> None:
    kept = {"request": "x", "reply": "", "actions": "read_file"}
    receipts = [{"op": "tide_save", "certain": False}]
    ended = {"type": "finish", "outcome": "failed", "code": "ended", "error": "It ended."}
    with pytest.raises(ModelError):
        line.ask({**ended, "turn": kept, "receipts": receipts})
    assert line.turn.memory is not None
    assert line.turn.memory["unfinished"] == "failed"
    assert "tide_save (unconfirmed)" in line.turn.memory["actions"]


@pytest.mark.parametrize("told", [False, True])
def test_the_log_says_which_call_never_told_its_end(line: Line, *, told: bool) -> None:
    ask = {"type": "model_call", "id": "m1", "body": {"messages": [], "stream": True}}
    begun = {"type": "event", "event": {"type": "call", "id": "c1"}}
    ended = {"type": "event", "event": {"type": "result", "id": "c1", "outcome": "ok"}}
    model = ListModel([called("run_command", "c1", command="make")])
    with pytest.raises(ModelError):
        line.ask(ask, {"wait": "model_result"}, begun, *([ended] if told else []), model=model)
    log = line.root / "profiles/p1/state/jarvis/audit.jsonl"
    events = [json.loads(row) for row in log.read_text().splitlines()]
    ends = [(e["op"], e["outcome"]) for e in events if e["event"] == "tool_outcome"]
    assert ends == ([] if told else [("run_command", "uncertain")])


def test_a_reply_never_loses_the_marks_this_server_knows(line: Line) -> None:
    turn = {"request": "When?", "reply": "Noon.", "outside": "", "private": False, "thought": "x"}
    ask = {"type": "tool_call", "id": "q1", "call": "c1", "name": "tide_table", "args": {}}
    line.ask(ask, {"wait": "tool_result"}, {**DONE, "turn": turn})
    kept = line.turn.memory
    assert kept is not None
    assert (kept["outside"], kept["private"], "thought" in kept) == ("web", False, False)
    line.ask({**DONE, "turn": turn}, history=OUTSIDE)
    assert line.turn.memory is not None
    assert line.turn.memory["outside"] == "memory"
    line.ask(ask, {"wait": "tool_result"}, DONE)  # it says nothing at all of its turn
    assert line.turn.memory == {"outside": "web", "private": False}
    line.ask(ask, {"wait": "tool_result"}, {**DONE, "turn": {**turn, "at": "x"}})  # no such turn
    assert line.turn.memory == {"outside": "web", "private": False}


def test_a_request_that_read_files_is_never_remembered_as_clean(line: Line) -> None:
    line.ask(
        {"type": "model_call", "id": "m1", "body": {"messages": [], "stream": True}},
        {"wait": "model_result"},
        {"type": "event", "event": {"type": "call", "id": "c1"}},
        {"type": "event", "event": {"type": "result", "id": "c1", "outcome": "ok", "text": "x"}},
        {"type": "checkpoint", "state": {"at": 1}},
        DONE,
        model=ListModel([called("read_file", "c1", path="a.txt")]),
    )
    line.turn.memory, line.turn.checkpoint = None, line.saved[-1]  # stopped before it was kept
    kept = stopped_turn(line.turn, "When?", "")
    assert kept is not None
    assert (kept["outside"], kept["private"]) == ("file", True)


def test_only_the_engines_own_decisions_are_kept_and_marked_as_its_word(line: Line) -> None:
    line.ask(
        {"type": "audit", "event": {"event": "request", "origin": "owner_speech", "text": "x"}},
        {"type": "audit", "event": {"event": "tool_call", "op": "pc_off", "by": "web"}},
        {"type": "audit", "event": {"event": "answer_sent_back", "why": "x" * 9000, "by": "web"}},
        DONE,
    )
    log = line.root / "profiles" / "p1" / "state" / "jarvis" / "audit.jsonl"
    events = [json.loads(row) for row in log.read_text().splitlines()]
    assert [e["event"] for e in events] == ["request", "answer_sent_back", "reply"]
    assert [e.get("by") for e in events] == [None, "engine", None]
    assert len(events[1]["why"]) <= 2000


def test_a_picture_is_asked_about_by_its_bytes_only(line: Line) -> None:
    inside = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    parts = [{"type": "text", "text": "Look."}, inside]
    away = {"type": "image_url", "image_url": {"url": "http://10.0.0.7/private.png"}}
    model = ListModel([said("Teal.")])
    body = {"messages": [{"role": "user", "content": [*parts, away, {"type": "file"}]}]}
    line.ask(
        {"type": "model_call", "id": "m1", "body": body},
        {"wait": "model_result"},
        DONE,
        model=model,
    )
    assert model.asked[0][-1]["content"] == parts


def test_the_users_limits_hold(line: Line) -> None:
    line.limits = Limits.from_config(
        config.Config(
            chat=config.ChatConfig(max_steps=50, max_seconds=700),
            coding=config.CodingConfig(chat=config.CodingChatConfig(max_steps=9000)),
        )
    )
    line.ask(DONE)
    (start,) = line.told("start")
    assert (start["limits"]["max_steps"], start["limits"]["max_seconds"]) == (50, 700)


def test_the_meter_is_kept_with_the_reply(line: Line) -> None:
    line.ask({"type": "event", "event": {"type": "context", "used": 5, "window": 900}}, DONE)
    assert line.stats["context"] == {"used": 5, "window": 900, "turns": 1, "estimated": True}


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


@pytest.mark.parametrize(
    ("seen", "good"),
    [
        ({}, True),
        ({"uncertain": True}, False),  # nobody knows how a command ended
        ({"failed": [{"op": "write_file"}]}, False),
        ({"open_tasks": ["Test it"]}, False),
    ],
    ids=["good", "uncertain", "failed", "open"],
)
def test_work_that_may_have_gone_wrong_is_not_told_as_complete(
    line: Line, monkeypatch: pytest.MonkeyPatch, seen: dict[str, object], *, good: bool
) -> None:
    """Else a site is handed over as it is, and the user can no longer have the work go on."""
    told: list[tuple[str, object]] = []
    finish, ended = engine.HostTools.finish, RequestLimits.ended

    def finishes(self: engine.HostTools, reply: str, *, complete: bool, site: bool) -> None:
        told.append(("tools", complete))
        finish(self, reply, complete=complete, site=site)

    def ends(self: RequestLimits, *, complete: bool) -> None:
        told.append(("limits", complete))
        ended(self, complete=complete)

    monkeypatch.setattr(engine.HostTools, "finish", finishes)
    monkeypatch.setattr(RequestLimits, "ended", ends)
    line.ask({**DONE, "proof": {"changed": ["a.md"], "built": True, **seen}})
    assert told == [("tools", good), ("limits", good)]


@pytest.mark.parametrize(("served", "planned"), [(65536, 65536), (None, 49152), (10**9, 49152)])
def test_a_request_plans_with_the_window_the_model_server_serves(
    line: Line, served: int | None, planned: int
) -> None:
    line.ask(DONE, window=served)
    (start,) = line.told("start")
    assert start["window"] == planned


@pytest.mark.parametrize("trimmed", [False, True])
def test_the_page_is_told_when_the_oldest_exchanges_were_left_out(
    line: Line, *, trimmed: bool
) -> None:
    told: list[dict[str, object]] = []
    event = {"type": "compacted", "of": "chat", "before": 9, "after": 3, "failed": False}
    line.ask({"type": "event", "event": {**event, "trimmed": trimmed}}, DONE, compacted=told.append)
    kept = {"before": 9, "after": 3, "conversation": True}
    assert told == [{**kept, **({"trimmed": True} if trimmed else {})}]


def test_nobody_is_answered_while_the_engines_program_is_gone(
    line: Line, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    program = line.root / "jarvis-engine"
    fits(program)
    sandbox = EngineSandbox(cast("Any", None), program)

    def ask() -> str:
        profile = line.root / "profiles" / "p1"
        model = with_model(monkeypatch, ListModel([]))
        picture = Picture("A tide", "image/png", b"", 1, 1)
        return sandbox.reply(
            profile, model, [], "When?",
            cancelled=lambda: False, draft=lambda _text: None, pictures=[picture],
        )  # fmt: skip

    def refused() -> None:
        with pytest.raises(ModelError, match="no usable engine"):
            ask()

    assert ask() == UNREAD_PICTURES  # the engine's side answers
    program.unlink()
    refused()
    refused()
    told = [r.getMessage() for r in caplog.records if "answers nobody" in r.getMessage()]
    assert len(told) == 1
    assert str(line.root) not in told[0]
    program.write_text("a build of another version")
    refused()
    fits(program)
    assert ask() == UNREAD_PICTURES


@pytest.mark.parametrize(
    ("resume", "usable"),
    [
        (None, True),
        (None, False),
        ({"version": 1}, True),  # the Python worker's, which is gone
        ({"version": 2}, True),
        ({"version": 2}, False),
        ({"version": engine_turn.ENGINE_CHECKPOINT}, False),
    ],
)
def test_an_interrupted_request_is_never_done_twice(
    line: Line, resume: dict[str, object] | None, *, usable: bool
) -> None:
    """Only the engine's own checkpoint is gone on from, and only by the engine."""
    program = line.root / "jarvis-engine"
    if usable:
        fits(program)
    model = ListModel([])
    said = EngineSandbox(cast("Any", None), program).reply(
        line.root / "p1", with_model(line.monkeypatch, model), [], "When?",
        cancelled=lambda: False, draft=lambda _text: None, resume=resume,
        web_turn=WebTurn(run_id=RUN, recovering=True),
    )  # fmt: skip
    assert said == INTERRUPTED
    assert not model.asked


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


def test_a_request_that_was_cut_goes_on_with_what_it_knew(line: Line) -> None:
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


def test_words_added_after_a_restart_are_taken_once(line: Line) -> None:
    steering, taken = Steering(), cast("list[int]", [])
    steering.add("In metres.")
    resume = {
        "version": engine_turn.ENGINE_CHECKPOINT, "run": RUN, "state": {"at": 1}, "finished": {},
        "steers": ["Only today.", "And briefly."], "provenance": {}, "heard": [],
    }  # fmt: skip
    line.ask(
        {"wait": "steer"},
        {"type": "steered", "ids": ["1"]},
        DONE,
        resume=resume,
        steering=steering,
        steered=taken.append,
    )
    assert taken == [1]
    assert steering.left() == ()
    # The engine says so once its checkpoint holds them, so a restart from now on knows them too.
    assert line.saved[-1]["steers"] == ["Only today.", "And briefly.", "In metres."]
    line.ask(
        {"wait": "steer"},
        {"type": "steered", "ids": ["1"]},
        {"type": "checkpoint", "state": {}},
        DONE,
        resume=resume,
        steering=_added("In metres."),
    )
    assert line.saved[-1]["steers"] == ["Only today.", "And briefly.", "In metres."]


def test_a_request_cut_before_the_engine_began_starts_again_whole(line: Line) -> None:
    resume = {
        "version": engine_turn.ENGINE_CHECKPOINT, "run": RUN, "state": None, "finished": {},
        "steers": ["Only today."], "provenance": {}, "heard": [],
    }  # fmt: skip
    (line.root / "workspaces" / "p1" / "attachments").mkdir(parents=True)
    (line.root / "workspaces" / "p1" / "attachments" / "a.txt").write_text("x")
    line.ask(DONE, resume=resume)
    (start,) = line.told("start")
    assert "resume" not in start
    first, added, *beside = start["parts"]
    assert (first["text"], added["text"]) == ("When is high water?", "Only today.")
    assert {part["origin"] for part in beside} <= {"own"}


def test_what_stood_beside_the_words_stands_there_after_a_restart_too(line: Line) -> None:
    picture = Picture("image", "image/png", b"\x89PNG", 8, 8)
    more: dict[str, Any] = {"pictures": [picture], "vision": True}
    line.ask({"type": "checkpoint", "state": {"at": 1}}, DONE, **more)
    parts = line.told("start")[0]["parts"]
    assert "attachments/" in parts[1]["text"]
    kept = clean_checkpoint(json.loads(json.dumps(line.saved[-1])))
    assert kept is not None
    line.ask({"type": "checkpoint", "state": {"at": 2}}, DONE, resume=kept, **more)
    (start,) = line.told("start")
    assert start["resume"]["checkpoint"] == {"at": 1}
    assert start["parts"] == parts
    assert len(list((line.root / "workspaces" / "p1" / "attachments").iterdir())) == 1
    # After a second restart, too.
    assert line.saved[-1]["beside"] == [part["text"] for part in parts[1:]]


@pytest.mark.parametrize("beside", [None, "x", [1, {}]])
def test_a_checkpoint_that_does_not_say_what_stood_beside_goes_on(
    line: Line, beside: object
) -> None:
    line.ask({"type": "checkpoint", "state": {"at": 1}}, DONE)
    kept = clean_checkpoint({**line.saved[-1], "beside": beside})
    assert kept is not None
    assert line.ask(DONE, resume=kept) == "At noon."
    (start,) = line.told("start")
    assert [part["text"] for part in start["parts"]] == ["When is high water?"]


def test_a_failed_command_and_a_staged_site_are_told_after_a_restart(line: Line) -> None:
    model = ListModel([called("run_command", "c1", command="make"), called("site_manage", "c2")])
    ended = {"type": "result", "id": "c1", "outcome": "failed", "text": "no", "exit_code": 2}
    line.ask(
        {"type": "model_call", "id": "m1", "body": {"messages": [], "stream": True}},
        {"wait": "model_result"},
        {"type": "event", "event": {"type": "call", "id": "c1"}},
        {"type": "event", "event": ended},
        {"type": "tool_call", "id": "q1", "call": "c2", "name": "site_manage", "args": {}},
        {"wait": "tool_result"},
        {"type": "checkpoint", "state": {"at": 1}},
        DONE,
        model=model,
    )
    kept = clean_checkpoint(json.loads(json.dumps(line.saved[-1])))
    assert kept is not None
    reply = line.ask(DONE, resume=kept)
    assert "Exit status 2." in reply
    assert line.turn.site_change == {"action": "build"}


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
    assert model.pinned == [False]  # an idle chat gives its place in the model's memory up


@pytest.mark.parametrize("name", ["", "checks", "transcripts", "transcripts/pictures"])
def test_no_record_is_written_through_a_link(line: Line, name: str) -> None:
    away = line.root / "away"
    away.mkdir()
    link = line.root / "profiles" / "p1" / "state" / "jarvis" / name
    link.parent.mkdir(parents=True)
    link.symlink_to(away)
    with pytest.raises(WorkspaceError):
        line.ask(DONE)
    assert not list(away.iterdir())


@pytest.mark.parametrize("name", ["checks/20261222-101500-aaaaaa.json", "audit.jsonl"])
def test_a_pipe_in_a_records_place_holds_nothing_up(line: Line, name: str) -> None:
    pipe = line.root / "profiles" / "p1" / "state" / "jarvis" / name
    pipe.parent.mkdir(parents=True)
    os.mkfifo(pipe)
    check = {"type": "check", "id": "k1", "name": "run_command", "args": {"command": "ls"}}
    line.ask(check, {"wait": "checked"}, DONE)
    (answer,) = line.told("checked")
    assert answer["ok"] is True


def test_a_link_put_there_meanwhile_gets_no_record(line: Line) -> None:
    state, away = line.root / "profiles" / "p1" / "state" / "jarvis", line.root / "away"
    away.mkdir()

    def swap(_messages: object) -> dict[str, Any]:
        state.rename(state.with_name("moved"))
        state.symlink_to(away)
        return said("Noon.")

    line.ask(
        {"type": "model_call", "id": "m1", "body": {"messages": [], "stream": True}},
        {"wait": "model_result"},
        DONE,
        model=ListModel([swap]),
    )
    assert not list(away.iterdir())
    kept = (state.with_name("moved") / "audit.jsonl").read_text()
    assert [json.loads(entry)["event"] for entry in kept.splitlines()][-1] == "reply"


def test_the_engine_is_told_which_files_the_user_shut(line: Line) -> None:
    config_file = line.root / "profiles" / "p1" / "config" / "jarvis" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text('[files]\ndeny = ["*.key", "~/diary/a", "/workspace/tax"]\n')
    assert line.ask(DONE) == "At noon."
    (start,) = line.told("start")
    assert start["shut"] == {"names": ["*.key"], "paths": ["/workspace/tax"]}


def test_no_command_is_allowed_that_could_read_what_the_user_shut(line: Line) -> None:
    line.commands = False
    line.ask(
        {"type": "check", "id": "k1", "name": "run_command", "args": {"command": "ls"}},
        {"wait": "checked"},
        DONE,
    )
    (told,) = line.told("checked")
    assert (told["ok"], told["text"]) == (False, UNMASKED)


def test_no_request_starts_when_the_settings_cannot_be_read(line: Line) -> None:
    settings = line.root / "profiles" / "p1" / "config" / "jarvis" / "config.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text("[privacy\n")
    with pytest.raises(WorkspaceError):
        line.ask(DONE)
    assert not (line.root / "heard.jsonl").exists()


def test_a_request_that_failed_says_that_the_site_is_unchanged(line: Line) -> None:
    call = {"type": "tool_call", "id": "q1", "call": "c1", "name": "site_manage", "args": {}}
    failed = {"type": "finish", "outcome": "failed", "code": "model", "error": "gone"}
    assert line.ask(call, {"wait": "tool_result"}, failed) == MAINTENANCE + INCOMPLETE
    assert not line.turn.site_change
