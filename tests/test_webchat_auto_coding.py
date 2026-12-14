"""The web chat has no Coding switch: Jarvis moves each chat into coding mode and back by itself."""

import contextlib
import io
import json
import sys
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from jarvis import config
from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis_host.media import watch
from jarvis_host.webchat import sandbox, worker
from jarvis_host.webchat import worker as worker_module
from jarvis_host.webchat.steps import OperationSteps
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.web_state import WebTurn

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


pytestmark = pytest.mark.usefixtures("model_turns_granted")


@pytest.fixture
def model_turns_granted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Grant each model call its turn at once, as the server does with nobody else waiting."""

    @contextlib.contextmanager
    def granted(_turns: object) -> Generator[None]:
        yield

    monkeypatch.setattr(worker_module.ModelTurns, "__call__", granted)


def _model(payloads: list[dict[str, Any]], *actions: tuple[str, dict[str, object]]) -> StrataModel:
    """Return a model that makes `actions` one per reply, then answers "Here is the plan."."""
    calls = list(actions)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture", "status": {"value": "loaded"}}]}
            )
        payload = json.loads(request.content)
        payloads.append(payload)
        if calls:
            name, args = calls.pop(0)
            call = {
                "index": 0,
                "id": f"call_{len(payloads)}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
            delta: dict[str, object] = {"tool_calls": [call]}
            reason = "tool_calls"
        else:
            delta, reason = {"content": "Here is the plan."}, "stop"
        if not payload.get("stream"):
            return httpx.Response(
                200, json={"choices": [{"message": delta, "finish_reason": reason}]}
            )
        chunk = {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        return httpx.Response(200, content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )


def _tools(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(tool["function"]["name"]): tool["function"]
        for tool in cast("list[dict[str, dict[str, Any]]]", payload.get("tools") or [])
    }


def _system(payload: dict[str, Any]) -> str:
    return str(cast("list[dict[str, str]]", payload["messages"])[0]["content"])


def test_a_new_chat_starts_normal_and_may_switch_itself_into_coding_mode() -> None:
    payloads: list[dict[str, Any]] = []
    model = _model(payloads, ("switch_model", {"mode": "coding"}))
    modes: list[str] = []
    reply = worker.answer(
        model,
        [],
        "Build me a small game.",
        lambda _t: None,
        workspace_shell=True,
        on_mode=modes.append,
    )
    assert reply == "Here is the plan."
    first, again = payloads
    assert "switch_model" in _tools(first)
    assert "run_command" not in _tools(first)
    assert "coding-workspace" not in _system(first)
    # The request is answered again in coding mode, with its prompt and the workspace shell.
    assert "run_command" in _tools(again)
    assert "coding-workspace" in _system(again)
    assert modes == ["coding"]


def test_a_chat_in_coding_mode_starts_there_and_can_go_back() -> None:
    payloads: list[dict[str, Any]] = []
    model = _model(payloads, ("switch_model", {"mode": "normal"}))
    modes: list[str] = []
    worker.answer(
        model,
        [],
        "Thanks, that's all for the code. What's a good film tonight?",
        lambda _t: None,
        workspace_shell=True,
        mode="coding",
        on_mode=modes.append,
    )
    coding, normal = payloads
    assert "run_command" in _tools(coding)
    switch = _tools(coding)["switch_model"]
    assert switch["parameters"]["properties"]["mode"]["enum"] == ["normal"]
    assert "run_command" not in _tools(normal)
    assert modes == ["normal"]


def test_switching_back_is_by_context_where_no_model_loads() -> None:
    payloads: list[dict[str, Any]] = []
    worker.answer(_model(payloads), [], "Go on.", lambda _t: None, mode="coding")
    about = str(_tools(payloads[0])["switch_model"]["description"])
    assert "moved off" in about
    assert "side question" in about


def test_only_coding_mode_has_the_workspace_shell() -> None:
    payloads: list[dict[str, Any]] = []
    model = _model(payloads)
    worker.answer(model, [], "Hello.", lambda _t: None, workspace_shell=True)
    worker.answer(model, [], "Go on.", lambda _t: None, workspace_shell=True, mode="coding")
    normal, coding = payloads
    assert "run_command" not in _tools(normal)
    assert "run_command" in _tools(coding)


def test_no_switch_when_the_owner_turned_the_automatic_switch_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = config.Config()
    off = saved.model_copy(
        update={
            "coding": saved.coding.model_copy(
                update={"chat": saved.coding.chat.model_copy(update={"auto": False})}
            )
        }
    )
    monkeypatch.setattr(config, "load", lambda *_a, **_k: off)
    payloads: list[dict[str, Any]] = []
    worker.answer(_model(payloads), [], "Build a page.", lambda _t: None, workspace_shell=True)
    assert "switch_model" not in _tools(payloads[0])


def test_spotify_stays_offered_in_coding_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker.TokenStore, "has_login", lambda _self: True)
    payloads: list[dict[str, Any]] = []
    worker.answer(
        _model(payloads), [], "Play something.", lambda _t: None, spotify="client", mode="coding"
    )
    assert "spotify_play" in _tools(payloads[0])


def test_the_worker_reports_the_mode_the_chat_ends_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payloads: list[dict[str, Any]] = []
    model = _model(payloads, ("switch_model", {"mode": "coding"}))
    request = {
        "model": model.config.model_dump(mode="json"),
        "key": "fixture",
        "words": "Write a script that renames my photos.",
        "history": [],
        "shell": True,
        "mode": "normal",
    }
    monkeypatch.setattr(worker, "StrataModel", lambda *_a, **_k: model)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request) + "\n"))
    monkeypatch.setattr(watch, "RELAY", None)
    worker.main()
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {"mode": "coding"} in lines
    assert lines.index({"mode": "coding"}) < next(
        n for n, line in enumerate(lines) if "done" in line
    )


def test_an_old_coding_field_in_the_request_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payloads: list[dict[str, Any]] = []
    model = _model(payloads)
    request = {
        "model": model.config.model_dump(mode="json"),
        "key": "fixture",
        "words": "Hello.",
        "history": [],
        "shell": True,
        "coding": True,
    }
    monkeypatch.setattr(worker, "StrataModel", lambda *_a, **_k: model)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request) + "\n"))
    monkeypatch.setattr(watch, "RELAY", None)
    worker.main()
    capsys.readouterr()
    assert "run_command" not in _tools(payloads[0])


def test_the_server_keeps_the_mode_a_worker_reports_and_ignores_anything_else() -> None:
    seen: list[str] = []
    turn = WebTurn(mode="normal")
    events = sandbox.WorkerEvents(lambda _t: None, None, turn, mode=seen.append)
    assert events.accept(b'{"mode": "coding"}') is None
    assert events.accept(b'{"mode": "admin"}') is None
    assert events.accept(b'{"mode": 3}') is None
    assert turn.mode == "coding"
    assert seen == ["coding"]


def test_a_chat_keeps_its_mode_and_a_new_chat_starts_normal(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "chat.sqlite3")
    assert chats.mode("missing") == "normal"
    chats.add("one", "Game", "Build a game.", "Built.", 1, mode="coding")
    chats.add("two", "Film", "A film?", "This one.", 2)
    assert chats.mode("one") == "coding"
    assert chats.mode("two") == "normal"
    chats.add("one", "Game", "Thanks, done.", "Glad to help.", 3, mode="normal")
    assert chats.mode("one") == "normal"


def test_the_switch_shows_in_the_step_log_by_name() -> None:
    raw = OperationSteps().event(
        {"event": "tool_call", "op": "switch_model", "args": {"mode": "coding"}}
    )
    assert raw is not None
    assert (raw["label"], raw["name"]) == ("Switching mode", "Mode")
