"""A web request is a run the server owns: it outlives the page, which follows it again."""

import json
import threading
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import httpx
from front_server import Server
from web_site import TERMS_VERSION, Site

from jarvis.config import ModelConfig
from jarvis.model import ModelCancelledError, StrataModel
from jarvis_host.webchat.chat import (
    ChatService,
)
from jarvis_host.webchat.store import Chats

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from jarvis_host.webchat.web_state import WebTurn


def _model() -> StrataModel:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        piece = {"choices": [{"delta": {"content": "Ready."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )


# --- the numbered event log ----------------------------------------------------------------


# --- the service ---------------------------------------------------------------------------


class _Sandbox:
    """Stands in for the worker: reports a meter and a todo, then waits for the test."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.gate = threading.Event()
        self.resumes: list[object] = []
        self.words: list[str] = []
        self.owners: list[bool] = []  # whether each request was the owner's
        self.snapshot: dict[str, object] | None = None

    def reply(
        self,
        _profile: object,
        _model: object,
        _history: object,
        words: str,
        *,
        cancelled: Callable[[], bool],
        context: Callable[[dict[str, int | bool]], None],
        todos: Callable[[list[dict[str, str]]], None],
        checkpoint: Callable[[dict[str, object]], None],
        model_wait: Callable[[int | None], None],
        web_turn: WebTurn,
        resume: dict[str, object] | None = None,
        **_rest: object,
    ) -> str:
        self.words.append(words)
        self.owners.append(web_turn.web_owner)
        self.resumes.append(resume)
        model_wait(2)  # it waited for the model's turn behind two requests
        model_wait(None)
        context({"used": 10, "window": 100, "estimated": False})
        todos([{"content": "Plan it", "status": "in_progress"}])
        if self.snapshot is not None:
            checkpoint(self.snapshot)
        self.started.set()
        while not self.gate.wait(0.02):
            if cancelled():
                raise ModelCancelledError
        return "Finished."


def _site(tmp_path: Path, service: ChatService) -> tuple[Server, str]:
    server = Server(0, Site("", tmp_path, service))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    server.start()
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        client.post("/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin})
    return server, origin


def _chats(tmp_path: Path, profile: str = "local") -> Chats:
    return Chats(tmp_path / "profiles" / profile / "chat.sqlite3")


def _open() -> tuple[ChatService, _Sandbox]:
    sandbox = _Sandbox()
    return ChatService(_model(), sandbox=cast("Any", sandbox)), sandbox


def _follow(
    origin: str, chat: str, *, after: int
) -> tuple[threading.Thread, list[dict[str, Any]], threading.Event]:
    """Follow a chat's run from a thread: the events it reads, and when the first one came."""
    lines: list[dict[str, Any]] = []
    joined = threading.Event()

    def follow() -> None:
        with (
            httpx.Client(base_url=origin, timeout=10, trust_env=False) as client,
            client.stream(
                "POST",
                "/api/run/follow",
                json={"chat": chat, "after": after},
                headers={"Origin": origin},
            ) as response,
        ):
            for line in response.iter_lines():
                if line:
                    lines.append(json.loads(line))
                    joined.set()

    thread = threading.Thread(target=follow)
    thread.start()
    return thread, lines, joined


def _send_and_leave(origin: str, body: dict[str, object], read: int) -> list[dict[str, Any]]:
    """Send a request, read `read` events, then close the connection (the tab is gone)."""
    events: list[dict[str, Any]] = []
    with (
        httpx.Client(base_url=origin, timeout=10, trust_env=False) as client,
        client.stream("POST", "/api/send", json=body, headers={"Origin": origin}) as response,
    ):
        for line in response.iter_lines():
            if line:
                events.append(json.loads(line))
            if len(events) >= read:
                break
    return events


# --- a restart ------------------------------------------------------------------------------


# --- stop, steer and the files of runs in one chat -------------------------------------------


def _post(origin: str, path: str, body: Mapping[str, object]) -> httpx.Response:
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        return client.post(path, json=body, headers={"Origin": origin})


def test_stop_and_steer_name_the_chat_alone_from_a_page_that_did_not_start_the_run(
    tmp_path: Path,
) -> None:
    service, sandbox = _open()
    server, origin = _site(tmp_path, service)
    try:
        seen = _send_and_leave(origin, {"message": "Long.", "request": "a" * 32}, read=1)
        chat = seen[0]["id"]
        assert sandbox.started.wait(5)
        page, lines, joined = _follow(origin, chat, after=0)
        assert joined.wait(5)
        # Another tab, or the page after a reload, knows the run only by its chat.
        steered = _post(origin, "/api/steer", {"chat": chat, "message": "Also this."})
        assert steered.status_code == 200
        assert steered.json()["steered"] is True
        stopped = _post(origin, "/api/stop", {"chat": chat})
        assert stopped.status_code == 200
        assert stopped.json() == {"stopped": True}
        page.join(10)
        assert lines[-1]["type"] == "stopped"
        for body in ({}, {"chat": "x"}, {"request": 5}):
            assert _post(origin, "/api/stop", body).status_code == 400
    finally:
        sandbox.gate.set()
        server.shutdown()
        server.server_close()


def test_chat_activity_loads_in_bounded_pages_by_request(tmp_path: Path) -> None:
    service, _ = _open()
    server, origin = _site(tmp_path, service)
    chats = _chats(tmp_path)
    chat = "c" * 32
    try:
        for n in range(12):
            chats.add(
                chat,
                "title",
                str(n),
                "ok",
                n,
                request=f"{n:032x}",
                activity=json.dumps(
                    [
                        {
                            "step_id": 1,
                            "action": "search",
                            "label": "Searching the web",
                            "status": "done",
                        }
                    ]
                ),
            )
        with httpx.Client(base_url=origin, trust_env=False) as client:
            details = client.get(f"/api/chat?chat={chat}&paged=1").json()
            assert len(details["messages"]) == 24
            assert len([m for m in details["messages"] if m.get("deferred_steps")]) == 4
            result = client.get(f"/api/chat?chat={chat}&activity={0:032x}").json()
            assert result["steps"][0]["action"] == "search"
    finally:
        server.shutdown()
        server.server_close()


def test_new_chat_can_follow_before_first_step(tmp_path: Path) -> None:
    service, sandbox = _open()
    server, origin = _site(tmp_path, service)
    try:
        request = "b" * 32
        first = _send_and_leave(
            origin, {"request": request, "message": "wait", "announce": True}, 1
        )
        assert first[0]["type"] == "run"
        assert first[0]["request"] == request
        assert first[0]["chat"]
    finally:
        sandbox.gate.set()
        server.shutdown()
        server.server_close()


def test_preview_only_commits_plain_prefix_and_hides_every_split_of_controls() -> None:
    from jarvis.model import Delta  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.preview import preview_delta  # ruff: ignore[import-outside-top-level]

    raw = "<think>HIDDEN</think>End. <tool_call>ARGS</tool_call>"
    shown: list[str] = []
    for index in range(len(raw) + 1):
        shown.clear()

        def send(kind: str, **data: object) -> None:
            if kind == "text":
                shown.append(str(data["text"]))
                assert data.get("accepted") is True

        feed = preview_delta(send, None, None)
        feed(Delta(text="Start. "))
        assert shown == ["Start. "]
        feed(Delta(thinking=True, thought=8))
        feed(Delta(text=raw[:index]))
        feed(Delta(text=raw[index:]))
        assert "".join(shown) == "Start. "
