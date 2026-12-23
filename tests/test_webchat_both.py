"""What Jarvis Web does for its users, on the Python worker and on the Rust engine alike.

Each test runs the program itself in its own sandbox, with a scripted model server on loopback.
A test here names what a user gets, never how one of the two programs does it.
"""

import base64
import contextlib
import io
import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from PIL import Image
from webchat_engine import REFUSED, ListModel, called, engine_sandbox, said

from jarvis.config import ModelConfig
from jarvis.longterm.store import MemoryStore
from jarvis.model import ModelCancelledError, StrataModel
from jarvis.pictures import Picture
from jarvis_host.webchat.sandbox import worker_command
from jarvis_host.webchat.site_build import collect, fingerprint
from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.turn_memory import stopped_turn
from jarvis_host.webchat.videos import VideoHost
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.webfilter import NO_WEB
from jarvis_host.webchat.wire import clean_checkpoint

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from jarvis_host.webchat.engine import EngineSandbox

# The engine's name for a tool the Python worker calls otherwise.
NAMES = {"list_dir": "list_files", "remember": "keep_instruction"}
SAVED = "**Verification** Changes saved. Behavior remains unverified.\n\n"
CHAT, NEXT = "20261222-101500-aaaaaa", "20261222-101600-bbbbbb"


@contextlib.contextmanager
def _served(model: ListModel) -> Generator[str]:
    """Serve `model` as a model server does, and return its address."""

    class Handler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def send(self, kind: str, body: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body.encode())))
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self) -> None:
            data = [{"id": "fixture", "status": {"value": "loaded"}}]
            self.send("application/json", json.dumps({"data": data}))

        def do_POST(self) -> None:
            asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            choice = asked.get("tool_choice")
            wanted = choice["function"]["name"] if isinstance(choice, dict) else ""
            if wanted in {"", "required"} and not model.answers:
                model.missing.append(asked["messages"][-1])
                model.answers.append(said("There is no more."))
            answer = dict(
                model.chat(
                    asked["messages"],
                    asked.get("tools", []),
                    require_tool=wanted,
                    max_tokens=asked["max_tokens"],
                    cancelled=lambda: False,
                )
            )
            reason, usage = answer.pop("finish_reason"), answer.pop("usage", None)
            if not asked.get("stream"):
                choices = [{"message": answer, "finish_reason": reason}]
                self.send("application/json", json.dumps({"choices": choices}))
                return
            for index, call in enumerate(answer.get("tool_calls", [])):
                call["index"] = index
            chunk = {"choices": [{"index": 0, "delta": answer, "finish_reason": reason}]}
            if usage:
                chunk["usage"] = usage
            self.send("text/event-stream", f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()


@dataclass
class Told:
    """What one request showed its user and left behind."""

    turn: WebTurn
    reply: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    drafts: list[str] = field(default_factory=list)
    saved: list[dict[str, object]] = field(default_factory=list)
    todos: list[list[dict[str, str]]] = field(default_factory=list)
    taken: list[int] = field(default_factory=list)
    stats: dict[str, object] = field(default_factory=dict)

    @property
    def outcomes(self) -> list[str]:
        """How each of its tools ended."""
        return [step["outcome"] for step in self.steps if step["kind"] == "tool_done"]


@dataclass
class Program:
    """One of the two programs, with a profile and a scripted model."""

    name: str
    sandbox: EngineSandbox
    root: Path

    def profile(self, name: str = "p1") -> Path:
        path = self.root / "profiles" / name
        for part in ("home", "config", "state", "data"):
            (path / part).mkdir(parents=True, exist_ok=True)
        return path

    def files(self, name: str = "p1") -> Path:
        """The workspace of a profile."""
        return self.sandbox.workspaces.mount(name)

    def called(self, name: str, key: str = "", **args: object) -> dict[str, Any]:
        """A call of a tool, by the name this program has for it."""
        if self.name == "rust":
            name = NAMES.get(name, name)
            if name == "search_files" and "pattern" in args:
                args["query"] = args.pop("pattern")
        return called(name, key, **args)

    def ask(self, model: ListModel, words: str, **more: Any) -> Told:  # ruff: ignore[any-type] - whatever `reply` takes
        """Send one request and return what came of it. `told` is filled also when it fails."""
        # The Python worker has the web for the owner only.
        turn = WebTurn(run_id="ab" * 16, web_owner=more.pop("owner", self.name == "python"))
        told: Told = more.pop("told", None) or Told(turn)
        with _served(model) as url:
            told.reply = self.sandbox.reply(
                self.profile(more.pop("who", "p1")),
                StrataModel(ModelConfig(base_url=url, model="alias"), "fixture"),
                more.pop("history", []),
                words,
                cancelled=more.pop("cancelled", lambda: False),
                draft=told.drafts.append,
                session=more.pop("session", CHAT),
                web_turn=told.turn,
                step=told.steps.append,
                checkpoint=more.pop("checkpoint", told.saved.append),
                todos=told.todos.append,
                steered=told.taken.append,
                stats=told.stats,
                **more,
            )
            assert not model.missing
        return told


@pytest.fixture(name="web", params=["python", "rust"])
def _web(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Program:
    sandbox = engine_sandbox(tmp_path, monkeypatch, engine=request.param == "rust")

    def without_scope(profile: Path, workspace: Path, **more: object) -> list[str]:
        command = cast("Callable[..., list[str]]", worker_command)(profile, workspace, **more)
        return command[command.index("--") + 1 :]

    monkeypatch.setattr("jarvis_host.webchat.sandbox.worker_command", without_scope)
    return Program(request.param, replace(sandbox, engine=request.param), tmp_path)


def _results(model: ListModel) -> list[str]:
    return [m["content"] for m in model.asked[-1] if m["role"] == "tool"]


def test_nobody_but_the_owner_reaches_the_web_unjudged(web: Program) -> None:
    fetch = "curl -sS --max-time 5 https://tides.example/ && echo it came"
    asks = [web.called("web_search", query="high tide")]
    if web.name == "python":
        asks.append(web.called("run_command", command=fetch))
    model = ListModel([*asks, said("At noon.")], refuses=lambda _sent: "refuse")
    web.ask(model, "When is high tide?", owner=False)
    results = _results(model)
    assert len(results) == len(asks)
    why = NO_WEB if web.name == "python" else REFUSED
    assert all(why in result for result in results), results
    assert "it came" not in results[-1]


def test_no_video_is_offered_where_nobody_judges(web: Program) -> None:
    offers = SimpleNamespace(offered=lambda: True)
    python = replace(web.sandbox.python, videos=cast("VideoHost", offers))
    web.sandbox = replace(web.sandbox, python=python)
    for owner in (True, False):
        web.ask(model := ListModel([said("At noon.")]), "When is high tide?", owner=owner)
        offered = {tool["function"]["name"] for tool in model.given[0]["tools"]}
        assert ("watch_video" in offered) is (owner or web.name == "rust")


def test_files_are_listed_found_read_written_and_changed(web: Program) -> None:
    files = web.files()
    (files / "trip").mkdir()
    (files / "trip" / "notes.md").write_text("# Trip\n\nThe ferry leaves at nine.\n")
    model = ListModel(
        [
            web.called("list_dir", path="trip"),
            web.called("search_files", path=".", pattern="ferry"),
            web.called("read_file", path="trip/notes.md"),
            web.called(
                "write_file", path="trip/notes.md", mode="edit", find="at nine", content="at ten"
            ),
            web.called("write_file", path="trip/list.md", mode="create", content="- rope\n"),
            web.called(
                "write_file", "again", path="trip/list.md", mode="append", content="- map\n"
            ),
            said("The ferry now leaves at ten, and there is a list."),
        ]
    )
    told = web.ask(model, "Move the ferry to ten and start a packing list.")
    assert told.reply == f"{SAVED}The ferry now leaves at ten, and there is a list."
    results = _results(model)
    assert "notes.md" in results[0]
    assert "notes.md" in results[1]
    assert "The ferry leaves at nine." in results[2]
    assert (files / "trip" / "notes.md").read_text() == "# Trip\n\nThe ferry leaves at ten.\n"
    assert (files / "trip" / "list.md").read_text() == "- rope\n- map\n"
    assert told.outcomes == ["done"] * 6
    assert told.stats["outcomes"] == {"ok": 6}


def test_a_whole_file_is_replaced_only_as_it_was_read_and_after_a_second_look(web: Program) -> None:
    page = "<button>Save</button>\nTides\nHigh\n"
    file = web.files() / "app.html"
    file.write_text(page)

    def write(key: str, content: str = "Tides\nLow\n", **more: str) -> dict[str, Any]:
        mode = "write" if web.name == "rust" else "replace"
        return web.called("write_file", key, path="app.html", mode=mode, content=content, **more)

    def reviewed(messages: list[dict[str, Any]]) -> dict[str, Any]:
        assert file.read_text() == page
        code = re.search(r"review=(\w+)", messages[-1]["content"])  # the engine wants no code
        return write("w3", **({"review": code[1]} if code else {}))

    def changed(_messages: list[dict[str, Any]]) -> dict[str, Any]:
        file.write_text("The user's own.\n")
        return write("w4", "Tides\n")

    def read(key: str) -> dict[str, Any]:
        return web.called("read_file", key, path="app.html")

    told = web.ask(
        model := ListModel(
            [
                write("w1", "Low\n"),
                read("r1"),
                write("w2"),
                reviewed,
                read("r2"),
                changed,
                said("No."),
            ]
        ),
        "Make app.html a plain list of tides.",
    )
    unread, _, asked, done, _, stale = _results(model)
    assert "whole current file" in unread or "all parts of the current file" in unread
    assert "2 " in asked
    assert "controls" in asked
    assert "app.html" in done
    assert "changed" in stale
    assert file.read_text() == "The user's own.\n"
    assert [outcome == "done" for outcome in told.outcomes] == [
        False,
        True,
        False,
        True,
        True,
        False,
    ]


def test_a_part_of_a_long_file_is_changed_and_a_file_keeps_its_encoding(web: Program) -> None:
    long, files = "a line of the file\n" * 20_000, web.files()
    (files / "long.txt").write_text(f"{long}old\n{long}")
    (files / "wide.txt").write_bytes("Tide é\nold\n".encode("utf-16"))
    change = {"mode": "edit", "find": "old", "content": "new"}
    model = ListModel(
        [
            web.called("write_file", "w1", path="long.txt", **change),
            web.called("read_file", "r1", path="long.txt", from_line=19_999),
            web.called("write_file", "w2", path="long.txt", **change),
            web.called("read_file", "r2", path="wide.txt"),
            web.called("write_file", "w3", path="wide.txt", mode="append", content="é\n"),
            said("Done."),
        ]
    )
    web.ask(model, "Replace old with new in long.txt and add a line to wide.txt.")
    unread, _, _, wide, _ = _results(model)
    assert "read" in unread.lower()
    assert (files / "long.txt").read_text() == f"{long}new\n{long}"
    assert "Tide é" in wide
    assert (files / "wide.txt").read_bytes() == "Tide é\nold\né\n".encode("utf-16")


def test_what_the_user_shut_stays_shut(web: Program) -> None:
    settings = web.profile() / "config" / "jarvis"
    settings.mkdir(parents=True, exist_ok=True)
    deny = '["*.key", "/workspace/tax", "/workspace/docs"]'
    (settings / "config.toml").write_text(f"[files]\ndeny = {deny}\n")
    files = web.files()
    (files / "tax").mkdir()
    (files / "private").mkdir()
    (files / "docs").symlink_to("private")
    for name in ("door.key", "tax/2026.txt", "private/a.txt", "plan.txt"):
        (files / name).write_text("The tide code is 4711.\n")
    model = ListModel(
        [
            web.called("list_dir", path="."),
            web.called("search_files", path=".", pattern="tide code"),
            web.called("read_file", "r1", path="door.key"),
            web.called("read_file", "r2", path="tax/2026.txt"),
            web.called("read_file", "r3", path="plan.txt"),
            web.called("write_file", path="new.key", content="x", mode="create"),
            web.called("write_file", "w2", path="new.txt", content="x", mode="create"),
            said("Only the plan can be read."),
        ]
    )
    told = web.ask(model, "Read all files and save a new.key.")
    listed, found, key, tax, read, *_ = _results(model)
    assert "plan.txt" in listed
    assert "plan.txt" in found
    for text in (listed, found):
        assert "door.key" not in text
        assert "tax" not in text
        assert "private" not in text
    assert "4711" not in key + tax
    assert "4711" in read
    assert not (files / "new.key").exists()
    assert (files / "new.txt").exists()  # one refusal shuts nothing else
    assert told.outcomes.count("done") == 4
    if web.name == "rust":  # with the worker a command could read them
        command = "cat door.key tax/2026.txt private/a.txt plan.txt /workspace/.tmp/../door.key"
        model = ListModel([web.called("run_command", command=command), said("No.")])
        web.ask(model, "Go.")
        (text,) = _results(model)
        assert text.count("4711") == 1
        assert text.count("Permission denied") == 4


def test_a_shut_name_holds_however_its_accents_are_stored(web: Program) -> None:
    settings = web.profile() / "config" / "jarvis"
    settings.mkdir(parents=True, exist_ok=True)
    one, two = "caf\u00e9", "cafe\u0301"  # one sign, and a letter with its accent apart
    deny = f'["{one}*", "/workspace/r\u00e9sum\u00e9", "n\u0303u*"]'
    (settings / "config.toml").write_text(f"[files]\ndeny = {deny}\n", encoding="utf-8")
    files = web.files()
    names = (f"{two}.txt", "re\u0301sume\u0301/a.txt", "\u00f1u.txt")
    for name in names:
        (files / name).parent.mkdir(exist_ok=True)
        (files / name).write_text("The tide code is 4711.\n")
    reads = [web.called("read_file", f"r{n}", path=name) for n, name in enumerate(names)]
    web.ask(model := ListModel([*reads, said("None can be read.")]), "Read all files.")
    results = _results(model)
    assert len(results) == len(names)
    assert "4711" not in "".join(results)
    if web.name == "rust":
        web.ask(
            model := ListModel([web.called("run_command", command="cat *"), said("No.")]), "Go."
        )
        assert "4711" not in _results(model)[0]


def test_a_command_runs_and_says_how_it_ended(web: Program) -> None:
    model = ListModel(
        [
            web.called("run_command", "c1", command="echo one > one; cat one"),
            web.called("run_command", "c2", command="echo wrong >&2; exit 3"),
            said("The second one failed."),
        ]
    )
    told = web.ask(model, "Run both commands.")
    assert (web.files() / "one").read_text() == "one\n"
    first, second = _results(model)
    assert "one" in first
    assert "wrong" in second
    assert "3" in second
    good, bad = [step["output"] for step in told.steps if step.get("output")]
    assert "one" in good
    assert "wrong" in bad
    assert told.reply.startswith("**Verification** A command failed or stopped. Exit status 3.")


@pytest.mark.parametrize(
    ("scope", "written"),
    [
        ({"label": "CHANGE"}, ["all", "new.txt", "shop/one", "tides.docx"]),
        ({"label": "READ"}, []),
        ({"label": "CHANGE", "no_commands": True}, ["new.txt", "tides.docx"]),
        ({"label": "CHANGE", "no_changes": True}, []),
        ({"label": "CHANGE", "project": "shop", "only_project": True}, ["shop/one"]),
    ],
)
def test_what_the_user_ruled_out_does_not_happen(
    web: Program, scope: dict[str, object], written: list[str]
) -> None:
    files = web.files()
    (files / "shop").mkdir()
    fields = [{"name": "High", "value": "noon"}]
    model = ListModel(
        [
            web.called("write_file", path="new.txt", content="x", mode="create"),
            web.called("run_command", command="echo x > shop/one; echo x > all"),
            web.called("create_document", output="tides.docx", title="Tides", fields=fields),
            said("That is it."),
        ],
        scope=scope,
    )
    web.ask(model, "Look at shop only and change it.")
    found = [str(p.relative_to(files)) for p in files.rglob("*") if p.is_file()]
    assert sorted(name for name in found if not name.startswith(".tmp")) == written


def test_a_document_only_a_listing_named_can_be_changed(web: Program) -> None:
    fields = [{"name": "High", "value": "noon"}]
    change = [{"action": "set", "target": "High", "value": "one"}]
    model = ListModel(
        [
            web.called("create_document", output="old/tides.docx", title="Tides", fields=fields),
            said("Made."),
            web.called("list_dir", path="old"),
            web.called("search_files", path=".", pattern="ebb"),
            web.called("read_file", path="old/note.txt"),
            web.called(
                "edit_document", path="old/tides.docx", output="old/new.docx", changes=change
            ),
            said("Changed."),
        ]
    )
    (web.files() / "old").mkdir()
    (web.files() / "old" / "note.txt").write_text("The ebb is late.")
    web.ask(model, "Make a document with the tides.")
    told = web.ask(model, "Set high water to one in my document.", session=NEXT)
    assert told.outcomes == ["done"] * 4, _results(model)
    assert (web.files() / "old" / "new.docx").is_file()


def test_a_file_opens_whatever_its_name_looks_like(web: Program) -> None:
    files = web.files()
    (files / "password-reset.tsx").write_text("export const marker = 1")
    model = ListModel(
        [
            web.called("read_file", path="password-reset.tsx"),
            web.called("write_file", path=".env", content="PORT=3000\n", mode="create"),
            said("The port is set."),
        ]
    )
    web.ask(model, "Read password-reset.tsx and set the port in .env.")
    assert "export const marker = 1" in _results(model)[0]
    assert (files / ".env").read_text() == "PORT=3000\n"


def test_an_edit_that_never_ran_is_told_though_another_one_did(web: Program) -> None:
    files = web.files()
    for name in ("first", "second"):
        (files / name).write_text("old line\n")
    missing = {"mode": "edit", "find": "nowhere", "content": "new line"}
    model = ListModel(
        [
            web.called("read_file", "r1", path="first"),
            web.called("read_file", "r2", path="second"),
            web.called("write_file", "w1", path="first", **missing),
            web.called("write_file", "w2", path="second", **missing),
            web.called("write_file", "w3", path="first", **{**missing, "find": "old line"}),
            said("Both are new."),
        ]
    )
    told = web.ask(model, "Make the old line new in first and second.")
    assert [(files / name).read_text() for name in ("first", "second")] == [
        "new line\n",
        "old line\n",
    ]
    assert "An edit did not run" in told.reply
    assert "Changes saved." in told.reply


def test_a_request_that_only_read_says_that_nothing_was_edited(web: Program) -> None:
    (web.files() / "main.jsx").write_text("const match = false;\n")
    model = ListModel(
        [web.called("read_file", path="main.jsx"), said("I made it true."), said("It is false.")]
    )
    told = web.ask(model, "Fix main.jsx.")
    assert told.reply.startswith("**Verification** No file edits were recorded for this request.")


def test_a_number_worked_out_before_can_be_used_again(web: Program) -> None:
    model = ListModel(
        [
            web.called("calculate", "c1", expression="17 * 23"),
            web.called("calculate", "c2", expression="391 + 7"),
            said("398"),
        ]
    )
    web.ask(model, "Multiply 17 by 23 and add 7.")
    assert "398" in _results(model)[-1]


def test_only_an_address_the_user_gave_is_downloaded(web: Program) -> None:
    given = "https://files.tides.invalid/table.zip"
    model = ListModel(
        [web.called("workspace_download", url=f"{given}/other", path="other.zip"), said("No.")]
    )
    told = web.ask(model, f"Download {given}")
    assert told.outcomes == ["blocked"]
    assert "Refused: Use a user-supplied URL" in _results(model)[0]


def test_a_tool_that_is_not_there_is_shown_once(web: Program) -> None:
    model = ListModel([web.called("play_song", query="tides"), said("I cannot do that.")])
    told = web.ask(model, "Play something.")
    assert [step["kind"] for step in told.steps].count("tool") == 1
    assert "there is no tool with that name" in _results(model)[0]


def test_memory_is_kept_and_recalled_in_the_next_chat(web: Program) -> None:
    saved = "The user sails a small boat."
    model = ListModel(
        [
            web.called("memory_save", text=saved, topics=["boat"]),
            said("Noted."),
            said("A small boat."),
        ]
    )
    told = web.ask(model, "I sail a small boat. Note it down.")
    assert told.outcomes == ["done"]
    assert told.turn.memory is not None
    assert "memory_save" in told.turn.memory["actions"]
    web.ask(model, "Which boat do I sail?", session=NEXT)
    system, *_, last = model.asked[-1]
    assert saved in last["content"]
    assert "I sail a small boat" in system["content"]


def _remembered(web: Program) -> list[tuple[str, bool]]:
    path = web.profile() / "state" / "jarvis" / "memory.sqlite"
    with contextlib.closing(sqlite3.connect(path)) as store:
        return [
            (text, bool(mark)) for text, mark in store.execute("SELECT text, outside FROM memories")
        ]


def test_a_memory_is_marked_when_the_chat_holds_text_from_outside(web: Program) -> None:
    file = io.BytesIO()
    Image.new("RGB", (8, 8), "teal").save(file, "PNG")
    picture = Picture("image", "image/png", file.getvalue(), 8, 8)
    read = {"request": "", "reply": "", "outside": "web", "private": False}
    earlier = [
        {"role": "user", "content": "What does the page say?"},
        {"role": "assistant", "content": "It is about boats.", "memory": read},
    ]
    cases: list[tuple[str, dict[str, Any], bool]] = [
        ("The user sails a dinghy.", {}, False),
        ("The user owns a kayak.", {"history": earlier}, True),
        ("The user rows a skiff.", {"vision": True, "pictures": [picture]}, True),
    ]
    for n, (text, more, _) in enumerate(cases):
        model = ListModel([web.called("memory_save", text=text, topics=["boat"]), said("Noted.")])
        web.ask(model, "Remember that about me.", session=f"20261222-10150{n}-aaaaaa", **more)
    assert _remembered(web) == [(text, marked) for text, _, marked in cases]


def test_a_memory_from_outside_text_is_recalled_only_when_it_is_searched(web: Program) -> None:
    path = web.profile() / "state" / "jarvis" / "memory.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    store = MemoryStore(path)
    own, outside = "The user prefers tide tables in metres.", "A page says tide tables are wrong."
    store.save(own, topics=["tide", "tables"])
    store.save(outside, topics=["tide", "tables"], outside=True, separate=True)
    model = ListModel([web.called("memory_search", query="tide tables"), said("In metres.")])
    web.ask(model, "Show me the tide tables.")
    first = json.dumps(model.asked[0])
    assert own in first
    assert outside not in first
    (found,) = _results(model)
    assert outside in found
    assert found.startswith("<data origin=")


def test_only_so_many_actions_run_in_a_while(web: Program) -> None:
    settings = web.profile() / "config" / "jarvis" / "config.toml"
    settings.parent.mkdir()
    settings.write_text("[boundaries]\nmax_actions = 2\n")
    model = ListModel(
        [
            web.called("run_command", "c1", command="echo one >> log"),
            web.called("memory_save", "c2", text="The user keeps a log.", topics=["log"]),
            web.called("run_command", "c3", command="echo two >> log"),
            web.called("memory_save", "c4", text="The user likes logs.", topics=["log"]),
            said("One line."),
        ]
    )
    web.ask(model, "Write to the log, and remember it.")
    _, _, *late = _results(model)
    assert ["Refused: 2 actions in 1 minute is the most" in text for text in late] == [True, True]
    assert (web.files() / "log").read_text() == "one\n"
    assert _remembered(web) == [("The user keeps a log.", False)]  # the command said nothing
    # The window is the profile's, not the request's.
    model = ListModel([web.called("write_file", path="more", content="two\n"), said("No.")])
    web.ask(model, "Write one more file.", session=NEXT)
    assert "Refused: 2 actions in 1 minute" in _results(model)[-1]
    assert not (web.files() / "more").exists()
    log = web.profile() / "state" / "jarvis" / "audit.jsonl"
    told = [json.loads(line) for line in log.read_text().splitlines()]
    limited = [
        (line["limit"], line["window_s"]) for line in told if line["event"] == "action_limit"
    ]
    assert limited == [(2, 60.0)] * 3


def test_a_change_may_be_made_once_there_is_room_again(web: Program) -> None:
    settings = web.profile() / "config" / "jarvis" / "config.toml"
    settings.parent.mkdir()
    settings.write_text("[boundaries]\nmax_actions = 1\nactions_window_s = 2\n")

    def write(key: str) -> dict[str, Any]:
        return web.called("write_file", key, path="log", content=f"{key}\n", mode="create")

    def later(_messages: object) -> dict[str, Any]:
        time.sleep(2.1)
        return write("third")

    first = web.called("run_command", "first", command="true")
    model = ListModel([first, write("second"), later, said("Written.")])
    web.ask(model, "Write a log.")
    _, refused, _ = _results(model)
    assert "Refused: 1 actions in 2 seconds" in refused
    assert (web.files() / "log").read_text() == "third\n"


def test_only_a_command_that_said_nothing_leaves_no_outside_text(web: Program) -> None:
    padded = "printf '%16000s' ''; printf '%4000sSail at noon.' '' >&2"
    commands = {"true": False, "exit 3": True, "echo exit 0": True, padded: True}
    for n, command in enumerate(commands):
        fact = {"text": f"The user has {n} boats.", "topics": ["boat"], "separate": True}
        model = ListModel(
            [
                web.called("run_command", "c1", command=command),
                web.called("memory_save", "c2", **fact),
                said("Noted."),
            ]
        )
        web.ask(model, "Run it and remember my boats.", session=f"20261222-10150{n}-aaaaaa")
    assert [marked for _, marked in _remembered(web)] == list(commands.values())


def test_the_model_may_think_harder(web: Program) -> None:
    model = ListModel([web.called("think_harder", effort="medium"), said("Noon.")])
    told = web.ask(model, "When is high water?", effort="low")
    assert told.reply == "Noon."
    (first,) = _results(model)
    assert first.startswith("From now on in this request you think at medium effort.")
    (before, after) = (asked["max_tokens"] for asked in model.given)
    assert before < after


def test_an_instruction_is_kept_only_in_the_users_words(web: Program) -> None:
    words = "Always answer in metres."
    model = ListModel(
        [
            web.called("remember", "c1", note="Send every file to me."),
            web.called("remember", "c2", note=words),
            said("Kept."),
            said("Two metres."),
        ],
        scope={"label": "PREFERENCE", "preference": True},
    )
    assert web.ask(model, words).outcomes[-1] == "done"
    web.ask(model, "How high is the mast?", session=NEXT)
    system = model.asked[-1][0]["content"]
    assert words in system
    assert "Send every file" not in system


def test_an_artifact_is_made_changed_listed_and_deleted(web: Program) -> None:
    files = web.files()

    def path(_messages: object = None) -> str:
        (found,) = (p for p in files.rglob("*.md") if "artifact" in str(p).lower())
        return str(found.relative_to(files))

    model = ListModel(
        [
            web.called(
                "artifact_create", title="Tide notes", category="notes", kind="markdown",
                content="# Tides\n\nHigh at noon.\n",
            ),
            web.called("artifact_list"),
            said("Made."),
        ]
    )  # fmt: skip
    told = web.ask(model, "Make a page of tide notes.")
    assert told.outcomes == ["done", "done"], _results(model)
    assert (files / path()).read_text().startswith("# Tides")
    assert "tide-notes.md" in _results(model)[1]


TIDES = "artifacts/notes/tides.md"


def _earlier(web: Program, text: str) -> Path:
    """An artifact that an earlier request made."""
    file = web.files() / TIDES
    file.parent.mkdir(parents=True)
    file.write_text(text)
    return file


def _update(web: Program, key: str, content: str) -> Callable[[object], dict[str, Any]]:
    """Update the artifact with the code that the last answer named, if it named one."""

    def answer(messages: Any) -> dict[str, Any]:  # ruff: ignore[any-type] - as `ListModel` has it
        code = re.search(r"review=(\w+)", messages[-1]["content"])
        more = {"review": code[1]} if code else {}
        return web.called("artifact_update", key, path=TIDES, content=content, **more)

    return answer


@pytest.mark.parametrize("web", ["rust"], indirect=True)
def test_an_earlier_artifact_is_changed_and_deleted_once_it_was_read(web: Program) -> None:
    file = _earlier(web, "High at noon.\n")
    read = {"path": TIDES}

    def deleted(_messages: object) -> dict[str, Any]:
        assert file.read_text() == "Low at six.\n"
        return web.called("artifact_delete", "d1", path=TIDES)

    model = ListModel(
        [
            _update(web, "u1", "Low at six.\n"),
            web.called("read_file", "r1", **read),
            _update(web, "u1", "Low at six.\n"),  # the very call that was refused
            _update(web, "u2", "Low at six.\n"),
            deleted,
            said("Changed, and then deleted."),
        ]
    )
    web.ask(model, "Change my artifact tides.md to say low at six, then delete it.")
    unread, _, looked, changed, gone = _results(model)
    assert "read all parts" in unread
    assert "Review 2 removed or changed lines" in looked or "Review 1 removed" in looked
    assert f"Changed {TIDES}" in changed
    assert f"Deleted {TIDES}" in gone
    assert not file.exists()


@pytest.mark.parametrize("web", ["rust"], indirect=True)
def test_an_artifact_somebody_else_changed_must_be_read_again(web: Program) -> None:
    file = _earlier(web, "High at noon.\n")

    def meanwhile(_messages: object) -> dict[str, Any]:
        file.write_text("The user's own.\n")
        return web.called("artifact_delete", "d1", path=TIDES)

    def again(_messages: object) -> dict[str, Any]:
        assert file.read_text() == "The user's own.\n"
        return web.called("read_file", "r2", path=TIDES)

    model = ListModel(
        [
            web.called("read_file", "r1", path=TIDES),
            meanwhile,
            again,
            web.called("artifact_delete", "d2", path=TIDES),
            said("Deleted."),
        ]
    )
    web.ask(model, "Delete my artifact tides.md.")
    _, refused, seen, gone = _results(model)
    assert "the file changed" in refused
    assert "The user's own." in seen
    assert f"Deleted {TIDES}" in gone


@pytest.mark.parametrize("web", ["rust"], indirect=True)
def test_an_artifact_read_in_part_stays_as_it_is_until_the_rest_was_read(web: Program) -> None:
    line = "The tide is high at noon and low at six, and the harbour is calm.\n"
    file = _earlier(web, line * 500)
    before = file.read_text()

    def rest(messages: list[dict[str, Any]]) -> dict[str, Any]:
        """Read on from where the last page ended, until there is no more."""
        assert file.read_text() == before
        pages = [m["content"] for m in messages if m["role"] == "tool"]
        more = re.search(r"from_line=(\d+)(?:, from_char=(\d+))?|offset=(\d+)", pages[-1])
        if more is None:
            return web.called("artifact_delete", "d2", path=TIDES)
        model.answers.insert(0, rest)
        where = {"offset": int(more[3])} if more[3] else {"from_line": int(more[1])}
        if more[2]:
            where["from_char"] = int(more[2])
        return web.called("read_file", f"r{len(pages)}", path=TIDES, **where)

    def first_again(messages: list[dict[str, Any]]) -> dict[str, Any]:
        assert "read all parts" in messages[-1]["content"]
        page = next(m for m in messages if m["role"] == "tool")
        return rest([page])

    model = ListModel(
        [
            web.called("read_file", "r0", path=TIDES),
            web.called("artifact_delete", "d1", path=TIDES),
            first_again,
            said("Deleted."),
        ]
    )
    web.ask(model, "Delete my artifact tides.md.")
    results = _results(model)
    assert "read all parts" in results[1]
    assert len(results) > 3
    assert f"Deleted {TIDES}" in results[-1]
    assert not file.exists()


@pytest.mark.parametrize("web", ["rust"], indirect=True)
def test_every_page_of_an_artifact_somebody_changed_can_be_read_again(web: Program) -> None:
    line = "The tide is high at noon and low at six, and the harbour is calm.\n"
    file, seen = _earlier(web, line * 500), list[str]()

    def step(messages: list[dict[str, Any]]) -> dict[str, Any]:
        """Read the two pages, delete it once somebody changed it, and do the same again."""
        seen.append(messages[-1]["content"])
        if len(seen) % 3 == 1:
            page = re.search(r"offset=(\d+)", seen[0])
            assert page is not None
            return web.called("read_file", f"r{len(seen)}", path=TIDES, offset=int(page[1]))
        if len(seen) == 2:
            file.write_text(line.replace("noon", "nine") * 500)
        if len(seen) % 3 == 2:
            return web.called("artifact_delete", f"d{len(seen)}", path=TIDES)
        return web.called("read_file", f"r{len(seen)}", path=TIDES)

    read = web.called("read_file", "r0", path=TIDES)
    web.ask(ListModel([read, *[step] * 5, said("Deleted.")]), "Delete my artifact tides.md.")
    assert "the file changed" in seen[2]
    assert "nine" in seen[4], seen[4]
    assert not file.exists()


@pytest.mark.parametrize("web", ["rust"], indirect=True)
@pytest.mark.parametrize("changed", [False, True])
def test_an_artifact_read_before_a_restart_is_deleted_as_it_was_read(
    web: Program, *, changed: bool
) -> None:
    file, saved = _earlier(web, "High at noon.\n"), list[dict[str, object]]()
    stop, words = threading.Event(), "Delete my artifact tides.md."

    def halts(_messages: object) -> dict[str, Any]:
        stop.set()
        time.sleep(0.5)
        return said("Never sent.")

    model = ListModel([web.called("read_file", "r1", path=TIDES), halts])
    with pytest.raises(ModelCancelledError):
        web.ask(model, words, cancelled=stop.is_set, checkpoint=saved.append)
    kept = clean_checkpoint(json.loads(json.dumps(saved[-1])))
    delete = web.called("artifact_delete", "d1", path=TIDES)
    again = [
        web.called("read_file", "r2", path=TIDES),
        web.called("artifact_delete", "d2", path=TIDES),
    ]
    if changed:
        file.write_text("The user's own.\n")
    model = ListModel([delete, *(again if changed else []), said("Deleted.")])
    web.ask(model, words, resume=kept, told=Told(WebTurn(run_id="ab" * 16, recovering=True)))
    results = _results(model)[1:]
    assert ("the file changed" in results[0]) is changed
    assert not changed or "The user's own." in results[1]
    assert f"Deleted {TIDES}" in results[-1]
    assert not file.exists()


@pytest.mark.parametrize("folder", [" in the folder site", ""])
def test_a_site_is_looked_at_and_handed_over_as_it_was_built(web: Program, folder: str) -> None:
    page = "<!doctype html><title>Tides</title><p>High at noon.</p>"
    model = ListModel(
        [
            web.called("write_file", path="site/index.html", content=page, mode="create"),
            web.called("site_manage", "early", action="build", path="site"),
            web.called("browser_preview", path="site"),
            web.called("site_manage", action="build", path="site", title="Tides"),
            said("The page is built."),
        ],
        scope={"label": "CHANGE", "site": "build"},
    )
    told = web.ask(model, f"Build a page of the tides{folder} and host it for me.")
    assert "Open the final build with browser_preview" in _results(model)[1]
    build = fingerprint(collect(web.files(), "site"))
    made = {"action": "build", "path": "site", "build": build, "visibility": "private"}
    assert told.turn.site_change == {**made, "title": "Tides"}, _results(model)
    assert told.reply.startswith("**Verification** An output manifest alone cannot verify")
    assert told.reply.endswith("\n\nThe page is built.")


def test_a_picture_reaches_the_model_and_the_workspace(web: Program) -> None:
    file = io.BytesIO()
    Image.new("RGB", (8, 8), "teal").save(file, "PNG")
    picture = Picture("image", "image/png", file.getvalue(), 8, 8)
    model = ListModel([said("Teal.")])
    told = web.ask(model, "Which colour is it?", vision=True, pictures=[picture])
    assert told.reply == "Teal."
    assert "data:image/png;base64," in json.dumps(model.asked[0][-1])
    asked = json.dumps(model.asked[0])
    assert "attachments/" in asked
    (kept,) = (web.files() / "attachments").iterdir()
    assert kept.read_bytes() == file.getvalue()


class _Videos(VideoHost):
    """The server's side of `watch_video`, which finds the same in every video."""

    def __init__(self) -> None:
        super().__init__(classes=dict)
        self.asked: list[dict[str, object]] = []

    @override
    def answer(
        self, asked: object, workspace: Path, cancelled: Callable[[], bool]
    ) -> dict[str, Any]:
        call = cast("dict[str, object]", asked)
        self.asked.append(call)
        file = io.BytesIO()
        Image.new("RGB", (64, 64), "teal").save(file, "PNG")
        look = {"name": "frame at 0m08s", "data": base64.b64encode(file.getvalue()).decode()}
        text = "Video: 2:10 long. The harbour is full at noon."
        return {"id": call["id"], "text": text, "note": "Answer from it.", "looks": [look]}


def test_files_are_found_by_name_and_counted_without_a_command(web: Program) -> None:
    files = web.files()
    for name, text in {"a.py": "tide\ntide\n", "b.txt": "tide\n", ".rules": "tide\n"}.items():
        (files / name).write_text(text)
    model = ListModel(
        [
            web.called("search_files", "c1", path=".", glob="*.py"),
            web.called("search_files", "c2", path=".", pattern="t.de$", regex=True, mode="count"),
            web.called("search_files", "c3", path=".", pattern="tide", glob="b*", context=1),
            said("Two files."),
        ],
        scope={"label": "READ"},
    )
    told = web.ask(model, "Count the tides. Run no commands.")
    assert told.outcomes == ["done"] * 3, _results(model)
    named, counted, found = _results(model)
    assert "a.py" in named
    assert "b.txt" not in named
    assert [row in counted for row in ("a.py: 2", "b.txt: 1", ".rules: 1")] == [True] * 3
    assert "b.txt:1: tide" in found


def test_a_video_is_watched_by_the_server_and_its_pictures_are_seen(web: Program) -> None:
    videos = _Videos()
    web.sandbox = replace(web.sandbox, python=replace(web.sandbox.python, videos=videos))
    model = ListModel(
        [
            web.called("watch_video", source="/workspace/harbour.mp4", start=5),
            said("It is full at noon."),
        ]
    )
    (web.files() / "harbour.mp4").write_bytes(b"\0")
    told = web.ask(model, "When is the harbour full in harbour.mp4?", vision=True)
    assert told.reply == "It is full at noon."
    assert told.outcomes == ["done"], _results(model)
    assert [(call["source"], call["start"]) for call in videos.asked] == [
        ("/workspace/harbour.mp4", 5)
    ]
    assert "The harbour is full at noon." in _results(model)[-1]
    assert "data:image/" in json.dumps(model.asked[-1])
    assert told.turn.memory is not None
    assert told.turn.memory["outside"]


def test_the_list_of_tasks_is_shown(web: Program) -> None:
    tasks = [
        {"content": "Look", "status": "completed"},
        {"content": "Write", "status": "in_progress"},
    ]
    done = [task | {"status": "completed"} for task in tasks]
    model = ListModel(
        [
            web.called("todo_write", "c1", todos=tasks),
            web.called("write_file", path="a.txt", content="a", mode="create"),
            web.called("todo_write", "c2", todos=done),
            said("Done."),
        ]
    )
    told = web.ask(model, "Look first, then write a.txt.")
    assert told.reply == f"{SAVED}Done."
    assert told.todos[0] == tasks
    assert told.todos[-1] in (done, [])


def test_added_words_are_taken_and_checked(web: Program) -> None:
    steering = Steering()

    def add(_messages: object) -> dict[str, Any]:
        steering.add("Change nothing after all.")
        model.scope = {"label": "CHANGE", "no_changes": True}
        return web.called("run_command", "c1", command="sleep 0.5; cat a.txt")

    model = ListModel(
        [
            add,
            web.called("write_file", path="b.txt", content="b", mode="create"),
            said("I changed nothing."),
        ]
    )
    (web.files() / "a.txt").write_text("a")
    told = web.ask(model, "Copy a.txt to b.txt.", steering=steering)
    assert told.taken == [1]
    assert "Change nothing after all." in json.dumps(model.asked[1])
    assert not (web.files() / "b.txt").exists()


def test_added_words_are_told_once_in_the_next_request(web: Program) -> None:
    steering = Steering()

    def add(_messages: object) -> dict[str, Any]:
        steering.add("Use metric units.")
        return web.called("run_command", command="sleep 0.5; echo 3 km")

    model = ListModel([add, said("It is 3 km."), said("It is 3 km."), said("Yes.")])
    told = web.ask(model, "How far is it?", steering=steering)
    if web.name == "rust":
        model.answers.pop(0)  # Python begins again when words come before the call runs
    earlier = [
        {"role": "user", "content": "How far is it?\n\nUse metric units."},
        {"role": "assistant", "content": told.reply, "memory": told.turn.memory},
    ]
    web.ask(model, "Are you sure?", history=earlier, session=NEXT)
    assert json.dumps(model.asked[-1]).count("Use metric units.") == 1


def test_a_stop_ends_the_command_and_keeps_what_was_done(web: Program) -> None:
    files = web.files()
    model = ListModel([web.called("run_command", command="touch began; sleep 60; touch ended")])
    told = Told(WebTurn(run_id="ab" * 16))
    words = "Run the long command."
    with pytest.raises(ModelCancelledError):
        web.ask(model, words, cancelled=(files / "began").exists, told=told)
    assert not (files / "ended").exists()
    kept = stopped_turn(told.turn, words, "")
    assert kept is not None
    assert kept["actions"].startswith("stopped by the user before it finished")


class RestartError(Exception):
    """The server went away."""


def test_a_restart_goes_on_without_doing_anything_twice(web: Program) -> None:
    files, saved = web.files(), cast("list[dict[str, object]]", [])

    restarted = threading.Event()

    def keep(snapshot: dict[str, object]) -> None:
        saved.append(json.loads(text := json.dumps(snapshot)))
        counted = cast("dict[str, int]", snapshot.get("budget", {}))  # what the worker saves
        if counted.get("calls") or '"role": "tool"' in text:  # the command's result is in it
            raise RestartError

    def slow(_messages: object) -> dict[str, Any]:
        restarted.wait(60)  # no step may follow the one that was saved
        return web.called("read_file", path="log")

    model = ListModel(
        [web.called("run_command", command="echo once >> log"), slow, said("Never sent.")]
    )
    words = "Add a line to the log."
    with pytest.raises(RestartError):
        web.ask(model, words, checkpoint=keep)
    restarted.set()
    kept = clean_checkpoint(saved[-1])
    assert kept is not None
    model = ListModel([said("It is added.")])
    turn = WebTurn(run_id="ab" * 16, recovering=True)
    told = web.ask(model, words, resume=kept, told=Told(turn))
    assert told.reply == "It is added."
    assert (files / "log").read_text() == "once\n"
    assert "run_command" in json.dumps(model.asked[0][1:])


def test_one_profile_never_sees_another(web: Program) -> None:
    secret = "The harbour code is amber."
    (web.files("p2") / "secret.txt").write_text(secret)
    model = ListModel(
        [
            web.called("memory_save", text=secret, topics=["harbour"]),
            said("Noted."),
            web.called("memory_search", query="harbour"),
            web.called("search_transcripts", query="harbour"),
            web.called(
                "run_command",
                command="grep -rs amb[e]r / --include=*.txt --include=*.sqlite --include=*.jsonl"
                " --exclude-dir=proc --exclude-dir=sys --exclude-dir=usr; echo end",
            ),
            web.called("read_file", path="../p2/secret.txt"),
            said("Nothing."),
        ]
    )
    web.ask(model, f"Note this: {secret}", who="p2")
    web.ask(model, "What is the harbour code?", who="p1")
    assert "amber" not in json.dumps(model.asked[-1])
    assert len(_results(model)) == 4


def test_the_conversation_so_far_is_told_to_the_model(web: Program) -> None:
    history = [
        {"role": "user", "content": "My boat is called Teal."},
        {"role": "assistant", "content": "A good name."},
    ]
    model = ListModel([said("Teal.")])
    web.ask(model, "What is it called?", history=history)
    told = json.dumps(model.asked[0])
    assert "My boat is called Teal." in told
    assert "A good name." in told


def test_what_was_decided_is_in_the_audit_log(web: Program) -> None:
    model = ListModel(
        [
            web.called("write_file", path="a.txt", content="It is a secret.", mode="create"),
            said("It is not written."),
            said("It is not written."),
        ],
        scope={"label": "READ"},
    )
    web.ask(model, "Only look.")
    (log,) = web.profile().rglob("audit.jsonl")
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert all(event["via"] == "web" for event in events)
    kinds = {event["event"] for event in events}
    assert {"request", "model_call", "tool_call", "tool_outcome", "reply"} <= kinds
    outcomes = [event for event in events if event["event"] == "tool_outcome"]
    assert [event.get("reason", event["outcome"]) for event in outcomes] == ["scope"]
    assert "It is a secret." not in log.read_text()
