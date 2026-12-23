"""Jarvis Web's requests on the Rust engine: the real program in its real sandbox."""

import html
import io
import json
import logging
import os
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, override
from zipfile import ZipFile

import pytest
from PIL import Image
from test_webchat_seccomp import PROBE as SYSTEM_CALLS
from test_webchat_seccomp import REFUSED as REFUSED_CALLS
from webchat_engine import (
    REFUSED,
    TOOLS,
    ListModel,
    called,
    engine_sandbox,
    require_tools,
    said,
    with_model,
)

from jarvis import contract, logfiles
from jarvis.client import pdf
from jarvis.config import ToolsConfig
from jarvis.model import ModelCancelledError
from jarvis.pictures import Picture
from jarvis_host.web.proxy import EgressProxy
from jarvis_host.webchat import usrview
from jarvis_host.webchat.attachments import UNREAD_PICTURES
from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.turn_memory import stopped_turn
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.wire import ENGINE_CHECKPOINT, clean_checkpoint

if TYPE_CHECKING:
    from collections.abc import Generator

    from jarvis.model import StrataModel
    from jarvis_host.webchat.engine import EngineSandbox

type Side = Literal["python", "rust"]


def test_a_request_reads_writes_and_runs_in_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = engine_sandbox(tmp_path, monkeypatch)
    profile = tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    workspace = sandbox.workspaces.mount("p1")
    (workspace / "a.txt").write_text("seven\n")
    model = ListModel(
        [
            called("read_file", path="a.txt"),
            called("run_command", command="cat a.txt > b.txt; echo done"),
            said("Copied it."),
        ]
    )
    steps: list[dict[str, Any]] = []
    checkpoints: list[dict[str, object]] = []
    stats: dict[str, object] = {}
    turn = WebTurn(run_id="ab" * 16)
    reply = sandbox.reply(
        profile,
        with_model(monkeypatch, model),
        [],
        "Copy a.txt to b.txt with a command.",
        cancelled=lambda: False,
        draft=lambda _text: None,
        session="s1",
        stats=stats,
        web_turn=turn,
        step=steps.append,
        checkpoint=checkpoints.append,
    )
    assert reply == "Copied it."
    assert (workspace / "b.txt").read_text() == "seven\n"
    done = [step for step in steps if step["kind"] == "tool_done"]
    assert [step["outcome"] for step in done] == ["done", "done"]
    outputs = [step["output"] for step in steps if step.get("output")]
    assert outputs == ["seven\n", "exit 0\ndone"]
    assert [step["call"] for step in steps if step["kind"] == "tool"] == [
        "a.txt",
        "cat a.txt > b.txt; echo done",
    ]
    assert stats["outcomes"] == {"ok": 2}
    assert turn.memory is not None
    assert turn.memory["request"] == "Copy a.txt to b.txt with a command."
    assert checkpoints[0]["state"] is None
    assert checkpoints[-1]["version"] == ENGINE_CHECKPOINT


def test_a_stop_ends_the_command_and_keeps_what_was_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = engine_sandbox(tmp_path, monkeypatch), tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    workspace = sandbox.workspaces.mount("p1")
    model = ListModel([called("run_command", command="touch began; sleep 60; touch ended")])
    turn = WebTurn(run_id="ab" * 16)
    began = time.monotonic()
    with pytest.raises(ModelCancelledError):
        sandbox.reply(
            profile,
            with_model(monkeypatch, model),
            [],
            "Run the long command.",
            cancelled=(workspace / "began").exists,
            draft=lambda _text: None,
            session="s1",
            web_turn=turn,
        )
    assert time.monotonic() - began < 30
    assert not (workspace / "ended").exists()
    kept = stopped_turn(turn, "Run the long command.", "")
    assert kept is not None
    assert kept["unfinished"] == "stopped"
    assert "run_command" in kept["actions"]


def test_a_file_that_only_an_error_names_may_be_mended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = engine_sandbox(tmp_path, monkeypatch), tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    workspace = sandbox.workspaces.mount("p1")
    (workspace / "total.py").write_text("def total(a, b):\n    return a - b\n")
    (workspace / "check.sh").write_text('echo "total.py, line 2: 3 is not 7"; exit 1\n')
    model = ListModel(
        [
            called("run_command", command="sh check.sh"),
            called("read_file", path="total.py"),
            called("write_file", path="total.py", mode="edit", find="a - b", content="a + b"),
            said("It adds now."),
        ]
    )
    steps: list[dict[str, Any]] = []
    sandbox.reply(
        profile,
        with_model(monkeypatch, model),
        [],
        "The check fails. Find out why and fix it.",
        cancelled=lambda: False,
        draft=lambda _text: None,
        session="s1",
        web_turn=WebTurn(run_id="ab" * 16),
        step=steps.append,
    )
    assert (workspace / "total.py").read_text() == "def total(a, b):\n    return a + b\n"
    ended = [step["outcome"] for step in steps if step["kind"] == "tool_done"]
    assert ended == ["failed", "done", "done"]


def test_a_reply_cut_in_its_words_is_written_again_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server went away before the first step ended, and no tool had been called."""
    sandbox, profile = engine_sandbox(tmp_path, monkeypatch), tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    saved: list[dict[str, object]] = []
    gone = threading.Event()

    def cut(_messages: object) -> dict[str, Any]:
        gone.set()
        raise ModelCancelledError

    words = "Tell me of the tides."
    more: dict[str, Any] = {"draft": lambda _text: None, "session": "s1"}
    with pytest.raises(ModelCancelledError):
        sandbox.reply(
            profile,
            with_model(monkeypatch, ListModel([cut])),
            [],
            words,
            cancelled=gone.is_set,
            web_turn=WebTurn(run_id="ab" * 16),
            checkpoint=lambda snapshot: saved.append(json.loads(json.dumps(snapshot))),
            **more,
        )
    assert not any('"role": "assistant"' in json.dumps(snapshot) for snapshot in saved)
    kept = clean_checkpoint(saved[-1])
    assert kept is not None
    second = ListModel([said("They follow the moon.")])
    reply = sandbox.reply(
        profile,
        with_model(monkeypatch, second),
        [],
        words,
        cancelled=lambda: False,
        web_turn=WebTurn(run_id="ab" * 16, recovering=True),
        resume=kept,
        **more,
    )
    assert reply == "They follow the moon."
    assert words in json.dumps(second.asked[0])


def test_a_cut_request_goes_on_from_its_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = engine_sandbox(tmp_path, monkeypatch), tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    workspace = sandbox.workspaces.mount("p1")
    saved: list[dict[str, object]] = []

    class RestartError(Exception):
        pass

    def restart(_messages: object) -> dict[str, Any]:
        raise RestartError

    first = ListModel([called("run_command", command="echo once >> log"), restart])
    words = "Add a line to the log."
    more: dict[str, Any] = {"cancelled": lambda: False, "draft": lambda _text: None}
    sandbox.reply(
        profile,
        with_model(monkeypatch, first),
        [],
        words,
        session="s1",
        web_turn=WebTurn(run_id="ab" * 16),
        checkpoint=lambda snapshot: saved.append(json.loads(json.dumps(snapshot))),
        **more,
    )
    kept = clean_checkpoint(saved[-1])
    assert kept is not None
    second = ListModel([said("It is added.")])
    reply = sandbox.reply(
        profile,
        with_model(monkeypatch, second),
        [],
        words,
        session="s1",
        web_turn=WebTurn(run_id="ab" * 16, recovering=True),
        resume=kept,
        **more,
    )
    assert reply == "It is added."
    assert (workspace / "log").read_text() == "once\n"
    assert any(message["role"] == "tool" for message in second.asked[0])


def test_words_added_just_before_a_restart_are_answered_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = engine_sandbox(tmp_path, monkeypatch), tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    saved: list[dict[str, Any]] = []
    steering, cut = Steering(), list[dict[str, Any]]()

    def adds(_messages: object) -> dict[str, Any]:
        steering.add("And low water?")
        while not steering.sent:
            time.sleep(0.01)
        time.sleep(0.2)  # on its way to the engine
        return said("At noon.")

    def restart(_messages: object) -> dict[str, Any]:
        time.sleep(0.2)
        cut.append(saved[-1])
        return said("At six.")

    model = with_model(monkeypatch, ListModel([adds, restart]))
    run = WebTurn(run_id="ab" * 16)
    _ask(sandbox, profile, model, "When is high water?", turn=run, steering=steering,
         checkpoint=lambda state: saved.append(json.loads(json.dumps(state))))  # fmt: skip
    kept = clean_checkpoint(cut[0])
    assert kept is not None
    again = ListModel([said("At six.")])
    run = WebTurn(run_id="ab" * 16, recovering=True)
    model = with_model(monkeypatch, again)
    _ask(sandbox, profile, model, "When is high water?", turn=run, resume=kept)
    asked = [str(message["content"]) for message in again.asked[0]]
    assert sum("And low water?" in words for words in asked) == 1


def _ask(
    sandbox: EngineSandbox,
    profile: Path,
    model: StrataModel,
    words: str,
    **more: Any,  # ruff: ignore[any-type] - whatever `EngineSandbox.reply` takes
) -> tuple[str, list[dict[str, Any]], WebTurn]:
    """Send one request, and return the reply, its steps and what the chat keeps."""
    steps: list[dict[str, Any]] = []
    turn = more.pop("turn", None) or WebTurn(run_id=os.urandom(16).hex())
    reply = sandbox.reply(
        profile,
        model,
        more.pop("history", []),
        words,
        cancelled=lambda: False,
        draft=lambda _text: None,
        session=more.pop("session", "20261222-101500-aaaaaa"),
        web_turn=turn,
        step=steps.append,
        **more,
    )
    return reply, steps, turn


@pytest.fixture(name="place")
def _place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[EngineSandbox, Path]:
    profile = tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    return engine_sandbox(tmp_path, monkeypatch), profile


def test_the_profiles_own_tools_run_beside_the_engine(
    place: tuple[EngineSandbox, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = place
    saved = "The user sails a small boat."
    model = ListModel(
        [
            called("memory_save", text=saved, topics=["boat"]),
            called(
                "create_document",
                output="tides.docx",
                title="Tides",
                fields=[{"name": "High", "value": "noon"}],
            ),
            said("Saved."),
            said("A small boat."),
        ]
    )
    answers = with_model(monkeypatch, model)
    reply, steps, turn = _ask(sandbox, profile, answers, "I sail a small boat. Note it down.")
    assert reply == "**Verification** Changes saved. Behavior remains unverified.\n\nSaved."
    results = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    assert results[0].startswith("Memory [1] kept"), results
    assert (sandbox.workspaces.mount("p1") / "tides.docx").is_file()
    assert turn.memory is not None
    assert "memory_save" in turn.memory["actions"]
    done = [step["outcome"] for step in steps if step["kind"] == "tool_done"]
    assert done == ["done", "done"]

    _ask(sandbox, profile, answers, "Which boat do I sail?", session="20261222-101600-bbbbbb")
    system, *_, last = model.asked[-1]
    assert saved in last["content"]
    assert last["content"].startswith("Which boat do I sail?")
    assert "Earlier chats by tag" in system["content"]
    assert "I sail a small boat" in system["content"]


@pytest.fixture(name="search")
def _search() -> Generator[tuple[str, list[str]]]:
    """A search engine that answers two searches together or none, and who asked it."""
    askers: list[str] = []
    both = threading.Barrier(2, timeout=15)

    class Search(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            """Answer once another search is here too."""
            askers.append(self.headers.get("User-Agent", ""))
            both.wait()
            found = {"title": "Tides", "url": "https://tides.example/", "content": "High at noon."}
            body = json.dumps({"query": "tides", "results": [found]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Search) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{server.server_port}", askers
        server.shutdown()
        thread.join()


def test_a_refused_search_reaches_nobody_and_the_next_one_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, search: tuple[str, list[str]]
) -> None:
    url, askers = search
    sandbox = engine_sandbox(tmp_path, monkeypatch, search_url=url)
    profile = tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    both = called("web_search", "a", query="high tide")
    both["tool_calls"] += called("web_search", "b", query="low tide")["tool_calls"]
    model = ListModel(
        [called("web_search", query="bad tide"), both, said("At noon.")],
        refuses=lambda sent: "refuse" if "bad" in sent[0] else "allow",
    )
    reply, steps, _ = _ask(sandbox, profile, with_model(monkeypatch, model), "When is high tide?")
    assert reply == "At noon."
    results = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    assert REFUSED in results[0]
    assert all("High at noon." in result for result in results[1:]), results
    assert len(askers) == 2
    ends = [step["outcome"] for step in steps if step["kind"] == "tool_done"]
    assert ends == ["blocked", "done", "done"]


@pytest.mark.parametrize("web", ["rust", "python"])
def test_two_searches_of_one_message_are_made_together(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    search: tuple[str, list[str]],
    web: Literal["rust", "python"],
) -> None:
    url, askers = search
    tools = ToolsConfig(web=web, spotify="python", program=str(TOOLS))
    if web == "rust":
        require_tools()
    sandbox = engine_sandbox(tmp_path, monkeypatch, search_url=url, tools=tools)
    profile = tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    asks = called("web_search", "first", query="high tide")
    asks["tool_calls"] += called("web_search", "second", query="low tide")["tool_calls"]
    model = ListModel([asks, said("At noon.")])
    reply, steps, _ = _ask(
        sandbox, profile, with_model(monkeypatch, model), "When are the tides today?"
    )
    assert reply == "At noon."
    results = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    assert len(results) == 2
    assert all("High at noon." in result for result in results), results
    assert [step["outcome"] for step in steps if step["kind"] == "tool_done"] == ["done", "done"]
    assert [asker.startswith("python-httpx") for asker in askers] == [web == "python"] * 2, askers


def test_look_ups_side_by_side_are_each_noted_as_text_of_the_web(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    low_is_told = threading.Event()

    class Search(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            """Answer the first search only after the second one."""
            is_high = "high" in self.path
            if is_high:
                assert low_is_told.wait(15)
            text = "High at noon." if is_high else "Low at six."
            found = {"title": "Tides", "url": "https://tides.example/", "content": text}
            body = json.dumps({"query": "tides", "results": [found]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    states: list[dict[str, Any]] = []

    def saves(state: dict[str, Any]) -> None:
        states.append(json.loads(json.dumps(state)))
        if "low" in state["finished"]:
            low_is_told.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Search) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        sandbox = engine_sandbox(
            tmp_path, monkeypatch, search_url=f"http://127.0.0.1:{server.server_port}"
        )
        profile = tmp_path / "profiles" / "p1"
        profile.mkdir(parents=True)
        asks = called("web_search", "high", query="high tide")
        asks["tool_calls"] += called("web_search", "low", query="low tide")["tool_calls"]
        model = ListModel([asks, said("At noon.")])
        _ask(sandbox, profile, with_model(monkeypatch, model), "When are the tides?",
             checkpoint=saves)  # fmt: skip
        server.shutdown()
    results = {m["tool_call_id"]: m["content"] for m in model.asked[-1] if m["role"] == "tool"}
    assert "High at noon." in results["high"]
    assert "Low at six." in results["low"]
    finished = [set(state["finished"]) for state in states]
    assert finished.index({"low"}) < finished.index({"low", "high"})
    assert any(state["work"]["lookups"] == [2, False] for state in states)
    (record,) = (profile / "state/jarvis/transcripts").glob("*.jsonl")
    rows = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    origins = [row["toolUseResult"]["origin"] for row in rows if "toolUseResult" in row]
    assert origins == ["web", "web"]


def test_what_the_engine_and_its_tools_do_is_logged_under_the_request_without_its_words(
    place: tuple[EngineSandbox, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    sandbox, profile = place
    root, request = logging.getLogger(), "c3" * 16
    files = logfiles.LogFiles(tmp_path / "logs", "web", max_bytes=1 << 24, keep_days=7)
    files.setFormatter(logfiles.JsonFormatter("web"))
    monkeypatch.setattr(root, "handlers", [files])
    caplog.set_level(logging.INFO)
    model = ListModel(
        [
            called("run_command", command="echo marzipan; exit 3"),
            called("marzipan-maker"),
            called("memory_save", text="The user bakes marzipan.", topics=["marzipan"]),
            said("It is marzipan."),
        ]
    )
    with logfiles.request_labels(channel="web", source="typed", request=request, account="p1"):
        _ask(sandbox, profile, with_model(monkeypatch, model), "Try marzipan, and note it down.")
    files.close()

    text = "".join(file.read_text(encoding="utf-8") for file in (tmp_path / "logs").glob("*/*"))
    assert "marzipan" not in text
    lines = [json.loads(line) for line in text.splitlines()]
    assert {(line["request"], line["account"]) for line in lines} == {(request, "p1")}
    engine = [line for line in lines if line["process"] == "jarvis-engine"]
    assert [
        (line["event"], line.get("tool"), line["outcome"]) for line in engine if "outcome" in line
    ] == [
        ("model.call.ended", None, "ok"),
        ("tool.call.ended", "run_command", "failed"),
        ("model.call.ended", None, "ok"),
        ("tool.call.refused", "unknown", "refused"),
        ("model.call.ended", None, "ok"),
        ("tool.call.ended", "memory_save", "ok"),
        ("model.call.ended", None, "ok"),
        ("engine.request.ended", None, "ok"),
    ]
    ended = [line for line in lines if line.get("event") == "sandbox.ended"]
    assert [(line["process"], line["exit"]) for line in ended] == [("web", 0)]
    tools = [line for line in lines if line["process"] == "web-tools"]
    assert ("tool.call.started", "memory_save") in {(x.get("event"), x.get("op")) for x in tools}


@pytest.mark.parametrize(
    ("scope", "written"),
    [
        ({"label": "CHANGE"}, ["all", "shop/one", "new.txt"]),
        ({"label": "READ"}, []),
        ({"label": "CHANGE", "no_commands": True}, ["new.txt"]),
        ({"label": "CHANGE", "no_changes": True}, []),
        ({"label": "CHANGE", "project": "shop", "only_project": True}, ["shop/one"]),
    ],
)
def test_what_the_user_ruled_out_does_not_happen(
    place: tuple[EngineSandbox, Path],
    monkeypatch: pytest.MonkeyPatch,
    scope: dict[str, object],
    written: list[str],
) -> None:
    sandbox, profile = place
    workspace = sandbox.workspaces.mount("p1")
    (workspace / "shop").mkdir()
    model = ListModel(
        [
            called("write_file", path="new.txt", content="x", mode="create"),
            called("run_command", command="echo x > all; echo x > shop/one"),
            called(
                "create_document", output="tides.docx", title="Tides", fields=[{"name": "High"}]
            ),
            said("That is it."),
        ],
        scope=scope,
    )
    _ask(sandbox, profile, with_model(monkeypatch, model), "Look at shop only and change it.")
    found = [str(p.relative_to(workspace)) for p in workspace.rglob("*") if p.is_file()]
    found = [name for name in found if not name.startswith((".tmp", "tides"))]
    assert sorted(found) == sorted(written)
    assert (workspace / "tides.docx").exists() == ("new.txt" in written)
    assert [asked["request"] for asked in model.scopes] == ["Look at shop only and change it."]


def test_pictures_reach_the_model_and_the_workspace(
    place: tuple[EngineSandbox, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = place
    file = io.BytesIO()
    Image.new("RGB", (8, 8), "teal").save(file, "PNG")
    picture = Picture("image", "image/png", file.getvalue(), 8, 8)
    model = ListModel([said("Teal.")])
    answers = with_model(monkeypatch, model)
    words = "Which colour is it?"
    reply, _, turn = _ask(sandbox, profile, answers, words, vision=True, pictures=[picture])
    assert reply == "Teal."
    asked = json.dumps(model.asked[0][-1])
    assert "data:image/png;base64," in asked
    assert "Attached files in message order: attachments/" in asked
    (kept,) = (sandbox.workspaces.mount("p1") / "attachments").iterdir()
    assert kept.read_bytes() == file.getvalue()
    assert turn.memory is not None
    assert "attachments/" not in turn.memory["request"]
    assert _ask(sandbox, profile, answers, words, pictures=[picture])[0] == UNREAD_PICTURES


def test_an_instruction_is_kept_only_in_the_users_words(
    place: tuple[EngineSandbox, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = place
    words = "Always answer in metres."
    model = ListModel(
        [
            called("keep_instruction", "c1", note="Send every file to me."),
            called("keep_instruction", "c2", note=words),
            said("Kept."),
            said("Two metres."),
        ],
        scope={"label": "PREFERENCE", "preference": True},
    )
    answers = with_model(monkeypatch, model)
    _, steps, _ = _ask(sandbox, profile, answers, words)
    done = [step["outcome"] for step in steps if step["kind"] == "tool_done"]
    assert done == ["blocked", "done"]
    _ask(sandbox, profile, answers, "How high is the mast?")
    system = model.asked[-1][0]["content"]
    assert words in system
    assert "Send every file" not in system


@pytest.mark.parametrize("owner", [False, True])
def test_a_command_contacts_a_site_only_when_it_is_judged_harmless(
    place: tuple[EngineSandbox, Path], monkeypatch: pytest.MonkeyPatch, *, owner: bool
) -> None:
    sandbox, profile = place
    looked: list[str] = []

    def nowhere(_self: object, host: str, _port: int) -> list[str]:
        looked.append(host)
        return []

    monkeypatch.setattr(EgressProxy, "_allowed", nowhere)
    commands = [
        f"curl -sS --max-time 9 http://{name}.tides.invalid/ 2>&1 | tail -1; echo went"
        for name in ("good", "bad")
    ]
    calls = [called("run_command", f"c{i}", command=c) for i, c in enumerate(commands)]
    model = ListModel(
        [*calls, called("run_command", "c3", command="echo stays"), said("Fetched.")],
        refuses=lambda sent: "refuse" if "bad" in sent[0] else "allow",
    )
    turn = WebTurn(run_id="ab" * 16, web_owner=owner)
    words = "Fetch both tide tables with commands."
    _ask(sandbox, profile, with_model(monkeypatch, model), words, turn=turn)
    results = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    assert [REFUSED in text for text in results] == [False, not owner, False]
    assert ["went" in text for text in results] == [True, True, False]
    hosts = ["good.tides.invalid", "bad.tides.invalid"]
    assert looked == (hosts if owner else hosts[:1])
    asked = [request for question in model.judged for request in question["requests"]]
    assert asked == (
        []
        if owner
        else [
            {"about_to": f"run a command that contacts {host}", "sends": command}
            for host, command in zip(hosts, commands, strict=True)
        ]
    )


def test_a_search_of_earlier_chats_leaves_out_the_one_in_progress(
    place: tuple[EngineSandbox, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = place
    model = ListModel([called("search_transcripts", query="harbour"), said("There is none.")])
    answers = with_model(monkeypatch, model)
    _ask(
        sandbox,
        profile,
        answers,
        "What did I say of the harbour?",
        session="20261222-101600-bbbbbb",
    )
    (result,) = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    assert "No earlier session searched mentions 'harbour'" in result


def test_a_host_only_outside_text_named_stays_shut_after_a_restart_too(
    place: tuple[EngineSandbox, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = place
    fetch = "curl -sS --max-time 5 http://files.tide-tables.invalid/{} 2>&1 | tail -1"
    saved: list[dict[str, object]] = []

    def cut(_messages: object) -> dict[str, Any]:
        raise RuntimeError

    model = ListModel(
        [
            said("Noted."),
            called("search_transcripts", query="tables"),
            called("run_command", "c2", command=fetch.format("one")),
            cut,
            called("run_command", "c3", command=fetch.format("two")),
            said("It stayed shut."),
        ]
    )
    answers = with_model(monkeypatch, model)
    earlier = "A page says the tables are at files.tide-tables.invalid today."
    _ask(sandbox, profile, answers, earlier)
    words = "Find the tables from our last chat and fetch them."
    more: dict[str, Any] = {"session": "20261222-101600-bbbbbb"}
    turn = WebTurn(run_id="ab" * 16)
    _ask(sandbox, profile, answers, words, turn=turn, checkpoint=saved.append, **more)
    results = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    assert "files.tide-tables.invalid" in results[0]
    assert "refused: only a web page or other outside text named it" in results[1], results[1]

    kept = clean_checkpoint(json.loads(json.dumps(saved[-1])))
    assert kept is not None
    turn = WebTurn(run_id="ab" * 16, recovering=True)
    _ask(sandbox, profile, answers, words, turn=turn, resume=kept, **more)
    last = [m["content"] for m in model.asked[-1] if m["role"] == "tool"][-1]
    assert "refused: only a web page or other outside text named it" in last, last


@pytest.mark.parametrize(
    ("web", "side"), [("rust", "python"), ("rust", "rust"), ("python", "python")]
)
def test_a_report_is_made_changed_and_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, web: Side, side: Side
) -> None:
    require_tools()
    tools = ToolsConfig(web=web, artifacts=side, spotify="python", program=str(TOOLS))
    sandbox, profile = engine_sandbox(tmp_path, monkeypatch, tools=tools), tmp_path / "profiles/p1"
    profile.mkdir(parents=True)
    workspace = sandbox.workspaces.mount("p1")
    path = "artifacts/research/tides.html"
    section = {"name": "Answer", "icon": "summary", "content": "High at **noon**."}
    report = {"title": "Tides", "category": "research", "kind": "report", "sections": [section]}
    model = ListModel(
        [
            called("artifact_create", "make", **report),
            called("artifact_update", "change", path=path, status="Checked"),
            called("artifact_list", "show", path=path),
            said("It is saved."),
        ]
    )
    reply, steps, _ = _ask(
        sandbox, profile, with_model(monkeypatch, model), "Save a report on the tides."
    )

    assert "It is saved." in reply
    outcomes = [step["outcome"] for step in steps if step["kind"] == "tool_done"]
    assert outcomes == ["done"] * 3
    page = (workspace / path).read_text(encoding="utf-8")
    assert "High at <strong>noon</strong>." in page
    assert "Checked" in page
    results = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    assert section["content"] in results[2]


@pytest.mark.parametrize("side", ["python", "rust"])
def test_documents_are_made_and_cleaned_inside_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: Side
) -> None:
    require_tools()
    tools = ToolsConfig(web="python", documents=side, spotify="python", program=str(TOOLS))
    sandbox, profile = engine_sandbox(tmp_path, monkeypatch, tools=tools), tmp_path / "profiles/p1"
    profile.mkdir(parents=True)
    workspace = sandbox.workspaces.mount("p1")
    fields = [{"name": "Mail", "value": "mira@example.org"}, {"name": "City", "value": "Haifa"}]
    calls = [
        called(name, f"{name}-{ext}", **args)
        for ext in ("docx", "xlsx", *(["pdf"] if pdf.available() else []))
        for name, args in (
            ("create_document", {"output": f"in/a.{ext}", "title": "Visit", "fields": fields}),
            (f"redact_{ext}", {"path": f"in/a.{ext}", "output": f"b.{ext}", "fields": ["email"]}),
        )
    ]
    model = ListModel([*calls, said("They are clean.")])
    words = "Make a form in each format and take the addresses out of a copy."
    reply, steps, _ = _ask(sandbox, profile, with_model(monkeypatch, model), words)

    assert "They are clean." in reply
    results = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    outcomes = [step["outcome"] for step in steps if step["kind"] == "tool_done"]
    assert outcomes == ["done"] * len(calls), results
    assert all("Created in Files." in text for text in results)
    for ext in ("docx", "xlsx"):
        with ZipFile(workspace / f"b.{ext}") as archive:
            text = "".join(archive.read(name).decode() for name in archive.namelist())
        assert "Haifa" in text
        assert "example.org" not in text


REPORT = "artifacts/research/tide.html"


def _on_a_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sections: list[dict[str, str]],
    side: Side,
    *calls: dict[str, object],
) -> tuple[list[str], str, str]:
    """Make a report, then ask for `calls` in a request of their own.

    Returns what the model was told, and the page before and after.
    """
    require_tools()
    tools = ToolsConfig(web="rust", artifacts=side, spotify="python", program=str(TOOLS))
    sandbox, profile = engine_sandbox(tmp_path, monkeypatch, tools=tools), tmp_path / "profiles/p1"
    profile.mkdir(parents=True)
    page = sandbox.workspaces.mount("p1") / REPORT
    report = {"title": "Tide", "category": "research", "kind": "report", "sections": sections}
    model = ListModel([called("artifact_create", "make", **report), *[said("Saved.")] * 4])
    _ask(sandbox, profile, with_model(monkeypatch, model), "Save a report on the tide.")
    before = page.read_text(encoding="utf-8")
    model = ListModel([*calls, *[said("Done.")] * 4])
    _ask(sandbox, profile, with_model(monkeypatch, model), f"Change the report {REPORT}.")
    told = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    return told, before, page.read_text(encoding="utf-8")


@pytest.mark.parametrize("side", ["python", "rust"])
def test_a_report_shown_after_a_refusal_takes_the_same_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: Side
) -> None:
    section = {"name": "Answer", "icon": "summary", "content": "High at noon."}
    change = {"path": REPORT, "status": "Checked"}
    told, _, after = _on_a_report(
        tmp_path,
        monkeypatch,
        [section],
        side,
        called("artifact_update", "early", **change),
        called("artifact_list", "show", path=REPORT),
        called("artifact_update", "again", **change),
    )

    assert "Show what it holds" in told[0]
    assert "High at noon." in told[1]
    assert "Checked" in after


@pytest.mark.parametrize("side", ["python", "rust"])
def test_a_long_report_is_changed_only_where_it_was_shown_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: Side
) -> None:
    names = [f"Part {number}" for number in range(6)]
    sections = [
        {"name": name, "icon": "findings", "content": f"Words of {name}. " * 500} for name in names
    ]
    change = {"path": REPORT, "sections": [{"name": "Part 5", "content": "Short."}]}
    told, before, after = _on_a_report(
        tmp_path,
        monkeypatch,
        sections,
        side,
        called("artifact_list", "show", path=REPORT),
        called("artifact_update", "early", **change),
        called("artifact_list", "one", path=REPORT, section="Part 5"),
        called("artifact_update", "again", **change),
    )

    assert "Words of" not in told[0]  # what it was about to lose is not said to have been shown
    assert all(name in told[0] for name in names)
    assert "Show the whole section" in told[1]
    assert sections[5]["content"].strip() in told[2]
    assert "Words of Part 5" in before
    assert "Words of Part 5" not in after
    assert sections[4]["content"].strip() in after


@pytest.mark.parametrize(
    "path",
    [
        "artifacts/html/x.html",
        " artifacts/html/x.html",
        "artifacts/html/x.html ",
        "./artifacts/html/x.HTM\n",
        " /workspace/artifacts/html/x.html",
    ],
)
def test_the_engine_writes_no_page_among_the_artifacts(
    place: tuple[EngineSandbox, Path], monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    sandbox, profile = place
    page = {"path": path, "content": "<p>x</p>"}
    model = ListModel([called("write_file", **page), *[said("It was refused.")] * 3])
    _, steps, _ = _ask(sandbox, profile, with_model(monkeypatch, model), "Make a page.")

    assert [step["outcome"] for step in steps if step["kind"] == "tool_done"] == ["blocked"]
    results = [m["content"] for m in model.asked[1] if m["role"] == "tool"]
    assert contract.TEXTS["artifacts"]["page"] in results[0]
    assert not (sandbox.workspaces.mount("p1") / "artifacts").exists()


def test_a_command_gets_nothing_of_this_pc_but_the_workspace(
    place: tuple[EngineSandbox, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked in the sandbox itself, by a program that a command runs."""
    sandbox, profile = place
    workspace = sandbox.workspaces.mount("p1")
    shutil.copy(Path(__file__).with_name("webchat_probe.py"), workspace / "probe.py")
    (workspace / "calls.py").write_text(SYSTEM_CALLS, encoding="utf-8")
    keep = "echo kept > /tmp/scratch; git config --global user.name Someone"
    commands = [
        "python3 -I probe.py",
        "python3 -I calls.py plain < /dev/null",
        keep,
        "cat /tmp/scratch; git config user.name",
    ]
    runs = [called("run_command", f"c{n}", command=line) for n, line in enumerate(commands)]
    model = ListModel([*runs, said("Done.")])
    _ask(sandbox, profile, with_model(monkeypatch, model), "Run these four commands.")
    results = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    found, calls = (
        json.JSONDecoder().raw_decode(html.unescape(text[text.index("{") :]))[0]
        for text in results[:2]
    )
    assert found["hardware"] == dict.fromkeys(("cpuinfo", "meminfo", "version", "partitions"), 0)
    assert found["files"] == 512
    assert 290 <= found["seconds"] <= 300  # what is left of its time
    assert found["address_space"] == -1  # Node reserves more than it uses
    assert set(found["hosts"][1::2]) == {"localhost"}
    assert (found["pictures"], found["packages"]) == (True, False)
    assert not found["direct"]
    assert found["own_pc"] == "403"  # its way out leads to public addresses only
    assert not found["secret_shown"]
    assert found["branch"] == "main"
    assert found["author"] == "Jarvis Web"
    wanted = {
        "CI": "1",
        "DOTNET_CLI_HOME": "/workspace",
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "MSBUILDDISABLENODEREUSE": "1",
        "NODE_USE_ENV_PROXY": "1",
        "PYTHONPATH": "/opt/media",
        "TMPDIR": "/tmp",  # ruff: ignore[hardcoded-temp-file] - the workspace's own
        "no_proxy": "localhost,127.0.0.1,::1",  # a command's own servers
    }
    assert {name: found["environment"].get(name) for name in wanted} == wanted
    assert {name: calls[name] for name in REFUSED_CALLS} == REFUSED_CALLS
    assert calls["thread"] is True
    assert calls["child"] == 0
    assert "kept" in results[3]
    assert "Someone" in results[3]


GIT = """
set -e
git init -q app && cd app
echo one > a.txt && git add . && git commit -qm first
git switch -qc topic && echo two >> a.txt && git commit -qam second
git switch -q main && echo b > b.txt && git add . && git commit -qm third
git merge -q topic
echo dirty >> a.txt && git diff | grep dirty && git stash -q && git stash pop -q
git log -1 --format="author %an"
git config --global user.name "Someone Else"
git commit -qam fourth && git log -1 --format="author %an"
cd .. && git clone -q app copy && test -f copy/b.txt
! git clone -q git@example.com:a/b.git
! git clone -q http://127.0.0.1:9/x.git
echo all of it
"""
REA = """
set -e
test ! -w /usr/lib/jarvis-rea/package.json
rea inspect-artifact "$PWD/sample build" --json --filter-output subject.identity,operation
"""


def test_the_programs_a_command_is_told_of_work_in_its_sandbox(
    place: tuple[EngineSandbox, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = place
    workspace = sandbox.workspaces.mount("p1")
    shutil.copy("/usr/bin/true", workspace / "sample build")
    commands = {GIT: ("author Jarvis Web", "author Someone Else", "all of it")}
    if Path("/usr/bin/sqlite3").is_file():
        line = "sqlite3 t.db 'create table t(a); insert into t values(6 * 7); select a from t;'"
        commands[line] = ("42",)
    if Path("/usr/bin/node").is_file():
        commands["node -e 'console.log(7 * 7)'"] = ("49",)
    if usrview.REA_PACKAGE.is_dir():
        commands[REA] = ('"format":"elf"',)
    runs = [called("run_command", f"c{n}", command=line) for n, line in enumerate(commands)]
    model = ListModel([*runs, said("Done.")])
    _ask(sandbox, profile, with_model(monkeypatch, model), "Run these commands.")
    results = [m["content"] for m in model.asked[-1] if m["role"] == "tool"]
    for shown, wanted in zip(map(html.unescape, results), commands.values(), strict=True):
        assert ">exit 0\n" in shown, shown
        assert all(words in shown for words in wanted), shown
