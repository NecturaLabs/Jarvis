# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Only the computer the model runs on is told that it is turned off, and how to turn it on.

Somebody at Jarvis Web, or at the terminal client on a computer of their own, can do nothing about
it. They read the general words, also with a model that knows that its server was turned off.
"""

import contextlib
import json
import threading
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from gateway_client import Computer, run_turn

from jarvis import config
from jarvis.agent.constants import MAINTENANCE, MODEL_OFF
from jarvis.config import Config, ModelConfig
from jarvis.model import ModelOffError, StrataModel
from jarvis_host import enginelink
from jarvis_host.app import strata_model
from jarvis_host.webchat import chat, gateway
from jarvis_host.webchat import worker as worker_module
from jarvis_host.webchat.auth import AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.devices import DeviceStore, Tokens
from jarvis_host.webchat.engine_turn import without_reply
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.usage import UsageStore

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

REQUEST = "d" * 32
HI = {"messages": [{"role": "user", "content": "Hello"}]}


def _assert_general(sent: str) -> None:
    """Nothing of what was sent says that somebody turned the model off, or how to undo it."""
    assert sent
    for words in ("turned off", "jarvisctl", "ModelOff", "model_off", "systemctl"):
        assert words not in sent


def _model(*, lists: bool) -> StrataModel:
    """Return a model whose server is off, or goes off right after it listed its model."""

    def answer(request: httpx.Request) -> httpx.Response:
        if lists and request.url.path.endswith("/models"):
            listed = {"id": "fixture", "status": {"value": "loaded"}}
            return httpx.Response(200, json={"data": [listed]})
        raise httpx.ConnectError("refused", request=request)

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9/v1"),
        "key",
        transport=httpx.MockTransport(answer),
        sleep=lambda _seconds: None,
        server_off=lambda: True,
    )


@contextlib.contextmanager
def _serving(site: Site, store: AuthStore | None = None) -> Generator[str]:
    with Server(0, site) as server:
        origin = f"http://127.0.0.1:{server.server_address[1]}"
        auth = DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store) if store else None
        server.site = replace(site, origin=origin, auth=auth, loopback="" if auth else origin)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield origin
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def turns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Grant each model call its turn at once, as the server does with nobody else waiting."""

    @contextlib.contextmanager
    def granted(_turns: object) -> Generator[None]:
        yield

    monkeypatch.setattr(worker_module.ModelTurns, "__call__", granted)


@pytest.mark.parametrize("lists", [False, True], ids=["off", "goes off"])
def test_jarvis_web_says_only_that_it_is_under_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, lists: bool
) -> None:
    monkeypatch.setattr(chat, "MODEL_WAIT_S", 0.1)
    service = ChatService(_model(lists=lists))
    service.model_poll_s = 0.1

    with (
        _serving(Site("", tmp_path, service)) as origin,
        httpx.Client(base_url=origin, headers={"Origin": origin}, trust_env=False) as page,
    ):
        page.post("/api/consent", json={"version": TERMS_VERSION})
        reply = page.post("/api/send", json={"message": "Hello", "request": REQUEST})
        events: list[dict[str, Any]] = [json.loads(line) for line in reply.text.splitlines()]
        started = next(event["id"] for event in events if event["type"] == "started")
        later = [page.get(path) for path in ("/api/me?init=1", "/api/status", "/api/chats")]
        later.append(page.get(f"/api/chats/{started}"))

    assert MAINTENANCE in json.dumps(events[-1])
    for answer in (reply, *later):
        _assert_general(f"{answer.headers}{answer.text}")


@pytest.fixture
def computer(tmp_path: Path) -> Generator[Computer]:
    """Yield a tester's computer, signed in to a Jarvis whose model is off."""
    store = AuthStore(tmp_path / "access.sqlite3")
    store.allow_discord("1300", permitted=True)
    user = store.session(store.grant(Identity("1300", "Tester", email="t@example.com")) or "")
    assert user is not None
    devices, limits = DeviceStore(tmp_path / "devices.sqlite3"), config.TestersConfig()
    site = Site(
        "",
        tmp_path,
        ChatService(_model(lists=False)),
        devices=devices,
        testers=limits,
        usage=UsageStore(tmp_path / "usage.sqlite3", limits, store.is_owner),
    )
    site.terms().accept(user.profile, TERMS_VERSION)
    device, code = devices.start("laptop", "Linux", "0.1.0")
    assert devices.decide(code, "session", user.profile, allow=True)
    tokens = devices.poll(device)
    assert isinstance(tokens, Tokens)
    with _serving(site, store) as origin:
        yield Computer(origin, tokens.access)


@pytest.mark.parametrize("stream", [True, False])
def test_the_gateway_tells_a_computer_only_that_the_server_did_not_answer(
    computer: Computer, *, stream: bool
) -> None:
    with computer.http() as client:
        answers = [
            client.post(gateway.COMPLETIONS, json={**HI, "stream": stream}),
            client.get(gateway.MODELS),
            client.get(gateway.USAGE),
        ]
    with computer.chat() as socket:
        socket.receive()
        frames = run_turn(socket, 1, stream=stream)

    assert answers[0].status_code == httpx.codes.SERVICE_UNAVAILABLE
    for answer in answers:
        _assert_general(f"{answer.headers}{answer.text}")
    _assert_general(json.dumps(frames))


@pytest.mark.usefixtures("turns")
def test_the_worker_of_an_account_says_only_that_it_is_under_maintenance() -> None:
    shown: list[str] = []

    reply = worker_module.answer(_model(lists=True), [], "Hello", shown.append)

    assert MAINTENANCE in reply
    _assert_general(f"{reply}{shown}")


def test_a_request_worked_on_by_the_engine_says_so_too() -> None:
    told = enginelink.failure(ModelOffError("the model server is turned off"))

    _assert_general(json.dumps(told))
    assert without_reply(str(told["code"]), str(told["text"])) == MAINTENANCE


def test_jarvis_web_and_the_gateway_do_not_ask_whether_the_server_was_turned_off() -> None:
    assert strata_model(Config(), "key").server_off is None
    assert "jarvisctl" in MODEL_OFF  # what this computer's own user reads, and nobody else
