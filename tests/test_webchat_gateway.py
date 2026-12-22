"""The gateway a signed-in computer reaches the model through (ADR 0061)."""

import gc
import json
import select
import socket
import threading
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from email.message import Message
from http import HTTPStatus
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, override
from urllib.parse import urlsplit

import httpx
import pytest
from wsproto import WSConnection
from wsproto.connection import ConnectionType
from wsproto.events import BytesMessage, CloseConnection, Request, TextMessage

from jarvis import config
from jarvis.client import creds
from jarvis.client.client import (
    EditorTransport,
    GatewayError,
    GatewayModel,
    TokenSession,
    format_local_reset,
    format_usage_lines,
    get_usage,
)
from jarvis.client.creds import Credentials
from jarvis.client.gateway_chat_socket import ROUTE as CHAT_SOCKET
from jarvis.client.gateway_chat_socket import SocketAttempt
from jarvis.config import ModelConfig
from jarvis.config_testers import TierLimits
from jarvis.efforts import Routing
from jarvis.model import ModelCancelledError, StrataModel
from jarvis.operations import request_scope
from jarvis.voice_client.ws import GatewayWebSocket, UpgradeRefusedError, build_ws_url
from jarvis.web.page import Page, PageReader
from jarvis_host.web.arctic import ArcticShift, Comment, Post, RedditBusyError
from jarvis_host.web.searxng import Hit, Searched, Searxng
from jarvis_host.webchat import gateway_socket, listen
from jarvis_host.webchat import gateway_spotify as music
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.devices import DeviceStore, Tokens
from jarvis_host.webchat.gateway import COMPLETIONS, MAX_CALL_BODY, MODELS, USAGE, Gateway
from jarvis_host.webchat.gateway_research import ResearchGateway
from jarvis_host.webchat.profile import SpotifyLink, spotify_path
from jarvis_host.webchat.server import Handler, Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.usage import Spent, UsageStore

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from jarvis_host.webchat.workspace_api import Answer

ACCOUNT = "1300"
TESTER = Identity(ACCOUNT, "Tester", email="tester@example.com")
OWNER_KEY = "owner-strata-key"
LIMITS = config.TestersConfig(t1=TierLimits(five_hours=1000, week=5000), reply_tokens=512)
SECRET_MODEL = "example4-teacher-v3-30B-Q4_K_M"  # what the owner's server calls its model
SSE = (
    b'data: {"model":"example4-teacher-v3-30B-Q4_K_M","choices":[{"delta":{"content":"Hi"}}]}\n\n'
    b'data: {"model":"example4-teacher-v3-30B-Q4_K_M",'
    b'"choices":[{"delta":{"content":" there"}}]}\n\n'
    b'data: {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":2,'
    b'"prompt_tokens_details":{"cached_tokens":90}}}\n\n'
    b"data: [DONE]\n\n"
)


@dataclass
class Strata:
    """A model server that keeps what it was sent and answers as Strata does."""

    sent: list[httpx.Request] = field(default_factory=list[httpx.Request])
    fail: int = 0  # answer every call with this status
    modalities: list[str] = field(default_factory=list[str])  # what its model reads, when told

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        if self.fail:
            return httpx.Response(self.fail, json={"error": {"message": "prompt too long"}})
        if request.url.path.endswith("/models"):
            listed = {"id": "x", "path": "/home/owner/model.gguf", "status": {"value": "loaded"}}
            if self.modalities:
                listed["architecture"] = {"input_modalities": self.modalities}
            return httpx.Response(200, json={"data": [{**listed, "context_length": 65536}]})
        body = json.loads(request.content)
        if body.get("stream"):
            return httpx.Response(200, content=SSE, headers={"Content-Type": "text/event-stream"})
        said = {"message": {"role": "assistant", "content": "Hello"}}
        answer = {"model": SECRET_MODEL, "choices": [said]}
        return httpx.Response(
            200, json={**answer, "usage": {"prompt_tokens": 40, "completion_tokens": 5}}
        )

    def body(self) -> dict[str, Any]:
        return json.loads(self.sent[-1].content)


@dataclass(frozen=True)
class Served:
    origin: str
    store: AuthStore
    site: Site
    strata: Strata
    profile: str
    access: str
    device: str

    def cli(self, token: str | None = None) -> httpx.Client:
        bearer = self.access if token is None else token
        headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        return httpx.Client(base_url=self.origin, trust_env=False, headers=headers)

    def usage(self) -> UsageStore:
        return self.site.usage_store()


def _signed_in(devices: DeviceStore, profile: str) -> Tokens:
    device, code = devices.start("laptop", "Linux", "0.1.0")
    assert devices.decide(code, "session", profile, allow=True)
    tokens = devices.poll(device)
    assert isinstance(tokens, Tokens)
    return tokens


@pytest.fixture
def served(tmp_path: Path) -> Generator[Served]:
    with _served(tmp_path) as running:
        yield running


@contextmanager
def _served(tmp_path: Path, *, denied: frozenset[str] = frozenset()) -> Generator[Served]:
    store = AuthStore(tmp_path / "access.sqlite3")
    store.allow_discord(ACCOUNT, permitted=True)
    token = store.grant(TESTER)
    user = store.session(token or "")
    assert user is not None
    strata = Strata()
    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9/v1", model="owner-model"),
        OWNER_KEY,
        transport=httpx.MockTransport(strata),
    )
    devices = DeviceStore(tmp_path / "devices.sqlite3")
    site = Site(
        "",
        tmp_path,
        ChatService(model),
        devices=devices,
        testers=LIMITS,
        research=ResearchGateway(denied=denied),
        usage=UsageStore(tmp_path / "usage.sqlite3", LIMITS, store.is_owner),
    )
    site.terms().accept(user.profile, TERMS_VERSION)
    tokens = _signed_in(devices, user.profile)
    with Server(0, site) as srv:
        origin = f"http://127.0.0.1:{srv.server_address[1]}"
        auth = DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store)
        srv.site = replace(site, origin=origin, auth=auth)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield Served(
                origin, store, srv.site, strata, user.profile, tokens.access, tokens.device
            )
        finally:
            srv.shutdown()
            thread.join(timeout=5)


def test_a_call_needs_an_access_token_and_never_takes_a_cookie(served: Served) -> None:
    cookie = served.store.grant(TESTER)
    with served.cli("") as anon:
        refused = anon.get(MODELS, headers={"Cookie": f"{SESSION_COOKIE}={cookie}"})
    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
    assert refused.json()["error"]["type"] == "invalid_token"
    with served.cli("not-a-token") as wrong:
        assert wrong.post(COMPLETIONS, json={"messages": [{"role": "user"}]}).status_code == 401
    assert not served.strata.sent


def test_the_model_list_names_neither_the_model_nor_the_server(served: Served) -> None:
    with served.cli() as cli:
        listed = cli.get(MODELS)
    assert listed.status_code == 200
    (entry,) = listed.json()["data"]
    assert entry == {
        "id": "jarvis",
        "object": "model",
        "display_name": "Jarvis",
        "status": {"value": "loaded"},
        "context_length": 65536,
        "vision": False,
    }


def test_the_model_list_says_whether_the_model_sees_pictures(served: Served) -> None:
    served.strata.modalities = ["text", "image"]
    with served.cli() as cli:
        (entry,) = cli.get(MODELS).json()["data"]
    assert entry["vision"] is True


def test_a_call_goes_to_strata_with_the_owners_key_capped_and_unpinned(served: Served) -> None:
    asked = {
        "model": "anything",
        "messages": [{"role": "system", "content": "x"}, {"role": "user", "content": "hi"}],
        "max_tokens": 100_000,
        "strata_prefix": {"messages": 1},
        "n": 3,
    }
    with served.cli() as cli:
        answer = cli.post(COMPLETIONS, json=asked)
    assert answer.status_code == 200
    assert answer.json()["choices"][0]["message"]["content"] == "Hello"
    sent = served.strata.sent[-1]
    assert sent.headers["Authorization"] == f"Bearer {OWNER_KEY}"
    body = served.strata.body()
    assert body["model"] == "owner-model"
    assert body["max_tokens"] == LIMITS.reply_tokens
    assert "strata_prefix" not in body
    assert "n" not in body
    (call,) = served.usage().calls(served.profile)
    assert (call["device"], call["channel"], call["counted"]) == (served.device, "cli", 45)
    assert set(call) == {
        "at",
        "profile",
        "device",
        "channel",
        "prompt",
        "completion",
        "cached",
        "counted",
    }


def test_a_streamed_call_is_passed_on_and_counted_with_its_cache(served: Served) -> None:
    asked = {"messages": [{"role": "user", "content": "hi"}], "stream": True, "max_tokens": 64}
    with served.cli() as cli, cli.stream("POST", COMPLETIONS, json=asked) as answer:
        assert answer.status_code == 200
        assert answer.headers["Content-Type"] == "text/event-stream"
        text = answer.read().decode()
    assert '"content":" there"' in text
    assert text.rstrip().endswith("data: [DONE]")
    body = served.strata.body()
    assert body["stream_options"] == {"include_usage": True}
    assert body["max_tokens"] == 64  # under the cap: as asked
    assert served.usage().usage(served.profile).five.used == 10 + 9 + 2


def test_over_its_limit_an_account_gets_429_with_the_reset(served: Served) -> None:
    served.usage().record(served.profile, Spent(prompt=1000))
    with served.cli() as cli:
        refused = cli.post(COMPLETIONS, json={"messages": [{"role": "user", "content": "hi"}]})
        usage = cli.get(USAGE).json()
    assert refused.status_code == 429
    assert 0 < int(refused.headers["Retry-After"]) <= 5 * 3600
    error = refused.json()["error"]
    assert error["type"] == "usage_limit"
    assert error["window"] == "five"
    assert error["message"].startswith("You've reached your 5-hour limit. It resets in ")
    assert not served.strata.sent
    assert usage["tier"] == "T1"
    assert usage["five_hours"]["used"] == 1000
    assert usage["warn_at"] == LIMITS.warn_at


def test_near_a_limit_the_answer_carries_a_warning(served: Served) -> None:
    served.usage().record(served.profile, Spent(prompt=850))
    with served.cli() as cli:
        answer = cli.post(COMPLETIONS, json={"messages": [{"role": "user", "content": "hi"}]})
    assert answer.headers["X-Jarvis-Usage-Warning"] == "You've used 85% of your 5-hour limit."


def test_a_paused_account_is_refused_and_a_revoked_one_signed_out(served: Served) -> None:
    served.usage().pause(served.profile, paused=True, actor="owner")
    with served.cli() as cli:
        paused = cli.get(MODELS)
        assert paused.status_code == 403
        assert paused.json()["error"]["type"] == "paused"
        served.usage().pause(served.profile, paused=False, actor="owner")
        served.store.allow_discord(ACCOUNT, permitted=False)
        assert cli.get(MODELS).status_code == 401
    assert served.site.computers().check(served.access) is None


def test_a_call_that_is_no_chat_completion_is_refused(served: Served) -> None:
    with served.cli() as cli:
        assert cli.post(COMPLETIONS, json={"messages": []}).status_code == 400
        listed = cli.post(COMPLETIONS, content=b"[]", headers={"Content-Type": "application/json"})
        assert listed.status_code == 400
        assert cli.get(COMPLETIONS).status_code == 404
    assert not served.strata.sent


def test_a_second_call_from_the_same_account_waits_its_turn(served: Served) -> None:
    gateway = Gateway(served.site.computers(), served.usage(), served.site.chat, LIMITS)
    stop = threading.Event()
    with served.site.chat.claim(f"{served.profile}:cli", "first", stop), served.cli() as cli:
        busy = cli.post(COMPLETIONS, json={"messages": [{"role": "user", "content": "hi"}]})
    assert busy.status_code == 409
    assert busy.json()["error"]["type"] == "busy"
    assert busy.headers["Jarvis-Dispatch"] == "not-started"
    assert gateway.prepared({"messages": "nope"}) is None


def test_upstream_errors_say_nothing_of_the_owners_server(served: Served) -> None:
    served.strata.fail = 401  # say the owner's key is wrong: no computer must hear that
    with served.cli() as cli:
        broken = cli.post(COMPLETIONS, json={"messages": [{"role": "user", "content": "hi"}]})
        served.strata.fail = 400
        refused = cli.post(COMPLETIONS, json={"messages": [{"role": "user", "content": "hi"}]})
    assert broken.status_code == 502
    assert OWNER_KEY not in broken.text
    assert broken.json()["error"]["type"] == "upstream"
    assert refused.status_code == 400  # a prompt Strata refused is the computer's to hear
    assert refused.json()["error"]["message"] == "prompt too long"
    assert not served.usage().calls(served.profile)


def test_cli_renders_server_usage_resets_and_rate_limit_code(served: Served) -> None:
    served.usage().record(served.profile, Spent(prompt=1000))
    session = TokenSession(Credentials(served.origin, served.access, "unused", 9e9))
    data = get_usage(session)
    reset = served.usage().usage(served.profile).five.resets
    assert reset is not None
    assert format_local_reset(reset) in format_usage_lines(data)[1]
    model = GatewayModel(session)
    try:
        with pytest.raises(GatewayError) as exc:
            model.chat([{"role": "user", "content": "hello"}], [])
    finally:
        model.close()
    assert exc.value.code == "usage_limit"
    assert not served.strata.sent


def test_voice_and_music_require_a_device_and_handle_unconfigured_services(served: Served) -> None:
    with served.cli("") as anon, served.cli() as client:
        for route in ("wake", "vad/model", "listen", "wake-listen", "spotify/status"):
            path = f"/gateway/v1/{route}"
            assert anon.get(path).status_code == 401
            response = client.get(path)
            if route == "spotify/status":
                assert response.json() == {"configured": False, "linked": False}
            else:
                assert response.status_code == 404
        for route in ("speech", "spotify/action", "spotify/connect", "spotify/disconnect"):
            path = f"/gateway/v1/{route}"
            assert anon.post(path, json={}).status_code == 401
            assert client.post(path, json={}).status_code == (404 if route == "speech" else 503)
    assert not served.strata.sent


def test_device_spotify_consent_is_single_use_and_bound_to_its_profile(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = SpotifyLink("demo", served.store)
    gateway = music.SpotifyGateway(served.site.computers(), served.site.root, link, served.origin)
    headers = Message()
    headers["Authorization"] = f"Bearer {served.access}"

    def post(route: str, body: bytes = b"{}") -> Answer:
        return gateway.serve_post(headers, route, lambda _: body, lambda _: "ok")

    def status() -> dict[str, object] | None:
        return gateway.serve_get(headers, music.STATUS_ROUTE, lambda _: "ok").body

    assert status() == {"configured": True, "linked": False}
    for invalid in (b"{", b"[]", b"{}"):
        assert post(music.ACTION_ROUTE, invalid).status == 400
    assert post(music.ACTION_ROUTE, b'{"op":"spotify_pause"}').status == 428
    result = post(music.CONNECT_ROUTE)
    assert result.body
    ticket = str(result.body["url"]).split("?ticket=")[1]
    callback = f"{served.origin}/spotify/callback"
    started = music.start_cli_oauth(link, ticket, callback)
    assert started
    url, state = started
    assert state in url
    assert music.start_cli_oauth(link, ticket, callback) is None
    saved: list[Path] = []

    def save(_client: str, path: Path, _callback: str, _code: str, _verifier: str) -> None:
        saved.append(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")

    monkeypatch.setattr(music, "save_callback", save)

    def finish(browser: str) -> bool:
        return music.finish_cli_oauth(
            link,
            served.site.root,
            callback=callback,
            browser_state=browser,
            state=state,
            code="example",
        )

    assert not finish("wrong")
    assert not saved
    assert finish(state)
    assert not finish(state)
    assert saved == [spotify_path(served.site.root / "profiles" / served.profile)]
    assert status() == {"configured": True, "linked": True}
    assert post(music.ACTION_ROUTE, b'{"op":"unknown"}').status == 400
    assert post(music.ACTION_ROUTE, b'{"op":"spotify_pause","args":{"bad":1}}').status == 400
    assert post(music.DISCONNECT_ROUTE).status == 200
    assert not saved[0].exists()
    assert status() == {"configured": True, "linked": False}


def test_cli_backend_research(served: Served, monkeypatch: pytest.MonkeyPatch) -> None:
    searches: list[str] = []

    def find(_self: Searxng, query: str, *, limit: int) -> Searched:
        searches.append(query)
        assert limit == 3
        return Searched([Hit("Guide", "https://example.org/page", "sample")], [])

    monkeypatch.setattr(Searxng, "find", find)
    route = "/gateway/v1/web/search"
    with served.cli("") as visitor:
        assert visitor.post(route, json={"query": "news"}).status_code == 401
    with served.cli() as client:
        for invalid in (
            {},
            {"query": "x", "url": "https://example.org"},
            {"query": "x", "count": 99},
            {"query": "x" * 201},
        ):
            assert client.post(route, json=invalid).status_code == 400
        assert not searches
        result = client.post(route, json={"query": "news", "count": 3})
        assert result.status_code == 200
        assert "https://example.org/page" in result.json()["text"]
        assert searches == ["news"]
        denied = client.post("/gateway/v1/web/read", json={"url": "http://127.0.0.1/"})
        assert not denied.json()["ok"]
        served.usage().pause(served.profile, paused=True, actor="test")
        assert client.post(route, json={"query": "news"}).status_code == 403
        assert searches == ["news"]


def test_research_rejects_oversized_or_implicit_reads_and_exhausted_accounts(
    served: Served,
) -> None:
    with served.cli() as client:
        search = "/gateway/v1/web/search"
        assert client.post(search, json={"query": "x" * 17000}).status_code == 400
        assert client.post(search, json={"query": "x", "read": 1}).status_code == 400
        assert client.post("/gateway/v1/web/read", json={"result": 1}).status_code == 400
        served.usage().record(served.profile, Spent(prompt=1000))
        assert client.post(search, json={"query": "x"}).status_code == 429


def test_gateway_routes_cli_effort_like_host_chat(served: Served) -> None:
    chat = served.site.chat
    chat.model = replace(chat.model, efforts=Routing(("low", "high", "xhigh")))
    gateway = Gateway(served.site.computers(), served.usage(), chat, LIMITS)
    for effort, expected in (
        ("none", "none"),
        ("low", "low"),
        ("medium", "high"),
        ("high", "xhigh"),
    ):
        body = {"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": effort}
        sent = gateway.prepared(body)
        assert sent
        assert sent["reasoning_effort"] == expected
        assert body["reasoning_effort"] == effort


def test_research_gateway_distinguishes_missing_threads_and_read_failures(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(_self: ArcticShift, _ids: list[str]) -> dict[str, object]:
        return {}

    def comments(_self: ArcticShift, _id: str, _limit: int) -> list[object]:
        return []

    def busy(_self: ArcticShift, _ids: list[str]) -> dict[str, object]:
        raise RedditBusyError(40)

    monkeypatch.setattr(ArcticShift, "posts", missing)
    monkeypatch.setattr(ArcticShift, "top_comments", comments)
    with served.cli() as client:
        route = "/gateway/v1/web/read"
        data = {"url": "https://old.reddit.com/r/Coffee/comments/abc123/test/"}
        reply = client.post(route, json=data).json()
        assert not reply["ok"]
        assert "archived" in reply["text"]
        monkeypatch.setattr(ArcticShift, "posts", busy)
        reply = client.post(route, json=data).json()
        assert not reply["ok"]
        assert "busy" in reply["text"]
        assert "40" in reply["text"]


def test_gateway_reddit_search_and_read(served: Served, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def search(_self: Searxng, query: str, *, limit: int, site: str) -> list[Hit]:
        calls.append((query, limit, site))
        return [Hit("Roasting", "https://www.reddit.com/r/Coffee/comments/abc123/beans/", "")]

    post = Post("abc123", "Coffee", "Roasting", 7, 1, "Light roast")
    monkeypatch.setattr(Searxng, "search", search)
    monkeypatch.setattr(
        ArcticShift, "posts", lambda _self, ids: {post.id: post} if ids == [post.id] else {}
    )
    monkeypatch.setattr(ArcticShift, "top_comments", lambda *_: [Comment(4, "Good beans")])
    route = "/gateway/v1/reddit/search"
    read = "/gateway/v1/reddit/read"
    with served.cli("") as visitor:
        assert visitor.post(route, json={"query": "beans"}).status_code == 401
    with served.cli() as client:
        for args in ({}, {"query": "beans", "count": 9}, {"query": "beans", "subreddit": "../bad"}):
            assert client.post(route, json=args).status_code == 400
        for args in ({}, {"result": 1}, {"post_id": "../abc"}, {"post_id": "abc", "result": 1}):
            assert client.post(read, json=args).status_code == 400
        assert not calls
        data = client.post(route, json={"query": "beans", "subreddit": "Coffee", "count": 2}).json()
        assert data["ok"]
        assert "post_id abc123" in data["text"]
        assert calls == [("beans", 4, "reddit.com/r/Coffee")]
        details = client.post(read, json={"post_id": "abc123"}).json()
        assert details["ok"]
        assert "Light roast" in details["text"]
        assert "Good beans" in details["text"]
        served.usage().pause(served.profile, paused=True, actor="test")
        assert client.post(read, json={"post_id": "abc123"}).status_code == 403


def test_gateway_can_disable_reddit_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ArcticShift, "posts", lambda *_: pytest.fail("Disabled archive read"))
    with (
        _served(tmp_path, denied=frozenset({"reddit_search", "reddit_read"})) as server,
        server.cli() as client,
    ):
        assert client.post("/gateway/v1/reddit/search", json={"query": "coffee"}).status_code == 403
        assert client.post("/gateway/v1/reddit/read", json={"post_id": "abc"}).status_code == 403
        post = {"url": "https://old.reddit.com/r/Coffee/comments/abc123/post/"}
        assert client.post("/gateway/v1/web/read", json=post).status_code == 403


def test_half_an_emoji_does_not_break_a_streamed_reply(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    half = rb'data: {"choices":[{"delta":{"content":"\ud83d"}}]}' + b"\n\n" + SSE

    def streamed(_self: Strata, _request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=half, headers={"Content-Type": "text/event-stream"})

    monkeypatch.setattr(Strata, "__call__", streamed)
    with served.cli() as cli:
        asked = {"messages": [{"role": "user", "content": "hi"}], "stream": True}
        answer = cli.post(COMPLETIONS, json=asked)
    assert r'"content":"\ud83d"' in answer.text
    assert answer.text.rstrip().endswith("data: [DONE]")


def test_a_computer_never_hears_which_model_answers(served: Served) -> None:
    asked: dict[str, Any] = {"messages": [{"role": "user", "content": "hi"}]}
    with served.cli() as cli:
        whole = cli.post(COMPLETIONS, json=asked)
        streamed = cli.post(COMPLETIONS, json={**asked, "stream": True})
        listed = cli.get(MODELS)
    assert whole.json()["choices"][0]["message"]["content"] == "Hello"
    assert '"content":" there"' in streamed.text
    for answer in (whole, streamed):
        assert '"model":"jarvis"' in answer.text
    for answer in (whole, streamed, listed):
        assert "example4" not in answer.text
        assert "owner-model" not in answer.text


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout])
def test_gateway_distinguishes_a_failed_connection_from_a_lost_reply(
    served: Served, monkeypatch: pytest.MonkeyPatch, failure: type[httpx.HTTPError]
) -> None:
    def unavailable(_self: Strata, _request: httpx.Request) -> httpx.Response:
        raise failure("private transport details")

    monkeypatch.setattr(Strata, "__call__", unavailable)
    with served.cli() as cli:
        answer = cli.post(COMPLETIONS, json={"messages": [{"role": "user", "content": "Example"}]})
    assert "private transport details" not in answer.text
    if failure is httpx.ReadTimeout:
        assert answer.status_code == 502
        assert "Jarvis-Dispatch" not in answer.headers
    else:
        assert answer.status_code == 503
        assert answer.headers["Jarvis-Dispatch"] == "not-started"
        assert int(answer.headers["Retry-After"]) > 0
        assert answer.json()["error"]["type"] == "upstream"


def test_nonstreaming_reply_lost_after_headers_is_not_a_connect_failure(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    class LateFailure(httpx.SyncByteStream):
        @override
        def __iter__(self) -> Generator[bytes]:
            yield b'{"choices":['
            raise httpx.ConnectError("already connected")

    monkeypatch.setattr(Strata, "__call__", lambda *_: httpx.Response(200, stream=LateFailure()))
    with served.cli() as cli:
        answer = cli.post(COMPLETIONS, json={"messages": [{"role": "user", "content": "Example"}]})
    assert answer.status_code == 502
    assert "Jarvis-Dispatch" not in answer.headers


@pytest.mark.parametrize("editor", [False, True], ids=["terminal", "acp"])
def test_native_model_steps_reuse_one_gateway_websocket(
    served: Served, monkeypatch: pytest.MonkeyPatch, *, editor: bool
) -> None:
    upgrades = 0
    actual = Handler.do_GET

    def count(handler: Handler) -> None:
        nonlocal upgrades
        if handler.path == CHAT_SOCKET:
            upgrades += 1
        actual(handler)

    monkeypatch.setattr(Handler, "do_GET", count)
    saved = Credentials(served.origin, served.access, "fixture-refresh", 9e9)
    creds.save(saved)
    session = TokenSession(saved, transport=EditorTransport(None) if editor else None)
    model = GatewayModel(session)
    messages = [{"role": "user", "content": "Hello"}]
    try:
        assert model.chat(messages, [])["content"] == "Hello"
        assert model.chat(messages, [], on_delta=lambda _delta: None)["content"] == "Hi there"
        assert model.chat(messages, [], on_delta=lambda _delta: None)["content"] == "Hi there"
        assert upgrades == 1
        assert len(served.strata.sent) == 3
        assert served.usage().usage(served.profile).five.used == 45 + 2 * (10 + 9 + 2)
    finally:
        model.close()


def _socket_frame(ws: GatewayWebSocket) -> dict[str, Any]:
    for _ in range(20):
        data = ws.receive(timeout_s=0.2)
        if data:
            (frame,) = data
            return frame
    pytest.fail("No WebSocket response.")


def test_gateway_websocket_requires_bearer_and_revalidates_each_turn(served: Served) -> None:
    url = build_ws_url(served.origin, CHAT_SOCKET)
    with pytest.raises(UpgradeRefusedError) as missing:
        GatewayWebSocket(url, "")
    assert missing.value.status == 401
    with GatewayWebSocket(url, served.access) as ws:
        assert _socket_frame(ws) == {"type": "ready", "version": 1}
        served.usage().pause(served.profile, paused=True, actor="fixture")
        ws.send_json({"type": "generate", "id": 1, "body": {"messages": [{"role": "user"}]}})
        paused = _socket_frame(ws)
        assert paused["status"] == 403
        assert paused["body"]["error"]["type"] == "paused"
        served.usage().pause(served.profile, paused=False, actor="fixture")
        assert served.site.computers().revoke(served.device)
        ws.send_json({"type": "generate", "id": 2, "body": {"messages": [{"role": "user"}]}})
        assert _socket_frame(ws)["status"] == 401
    assert not served.strata.sent


def test_old_gateway_can_use_http_before_any_generation(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    upgrades = 0

    actual = Handler.do_GET

    def missing(handler: Handler) -> None:
        nonlocal upgrades
        if handler.path == CHAT_SOCKET:
            upgrades += 1
            handler.send_error(404, "No such route")
        else:
            actual(handler)

    monkeypatch.setattr(Handler, "do_GET", missing)
    model = GatewayModel(TokenSession(Credentials(served.origin, served.access, "fixture", 9e9)))
    messages = [{"role": "user", "content": "Hello"}]
    try:
        assert model.chat(messages, [])["content"] == "Hello"
        assert model.chat(messages, [])["content"] == "Hello"
        assert upgrades == 1
        assert len(served.strata.sent) == 2
    finally:
        model.close()


def test_broken_websocket_generation_is_not_replayed(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(globals(), "SSE", SSE.removesuffix(b"data: [DONE]\n\n"))
    model = GatewayModel(TokenSession(Credentials(served.origin, served.access, "fixture", 9e9)))
    messages = [{"role": "user", "content": "Hello"}]
    try:
        with pytest.raises(GatewayError, match="may have started"):
            model.chat(messages, [], on_delta=lambda _delta: None)
        assert len(served.strata.sent) == 1
        assert served.usage().usage(served.profile).five.used == 10 + 9 + 2
        assert model.chat(messages, [])["content"] == "Hello"
        assert len(served.strata.sent) == 2
    finally:
        model.close()


def test_gateway_accounts_for_disconnect_before_start_frame(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = listen.Link.send

    def interrupted(link: listen.Link, kind: str, **values: object) -> None:
        if kind == "start":
            raise listen.GoneError
        send(link, kind, **values)

    monkeypatch.setattr(listen.Link, "send", interrupted)
    model = GatewayModel(TokenSession(Credentials(served.origin, served.access, "fixture", 9e9)))
    try:
        with pytest.raises(GatewayError):
            model.chat([{"role": "user", "content": "Hello"}], [], on_delta=lambda _delta: None)
        assert len(served.strata.sent) == 1
        assert served.usage().usage(served.profile).five.used > 0
    finally:
        model.close()


def test_cancelled_upgrade_cannot_dispatch_a_legacy_post(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped, release, done = threading.Event(), threading.Event(), threading.Event()
    actual = Handler.do_GET
    check = SocketAttempt.check

    def late_missing(handler: Handler) -> None:
        if handler.path != CHAT_SOCKET:
            actual(handler)
            return
        stopped.set()
        if release.wait(timeout=3):
            handler.send_error(404, "No such route")

    def checked(attempt: SocketAttempt) -> None:
        try:
            check(attempt)
        except InterruptedError:
            done.set()
            raise

    monkeypatch.setattr(Handler, "do_GET", late_missing)
    monkeypatch.setattr(SocketAttempt, "check", checked)
    model = GatewayModel(TokenSession(Credentials(served.origin, served.access, "fixture", 9e9)))
    with request_scope(foreign=False, cancelled=stopped.is_set):
        try:
            with pytest.raises(ModelCancelledError):
                model.chat([{"role": "user", "content": "Hello"}], [])
        finally:
            release.set()
            model.close()
    assert done.wait(timeout=3)
    assert not served.strata.sent


def test_cancelled_next_attempt_retires_its_borrowed_idle_socket(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = []
    abort, check = GatewayWebSocket.abort, SocketAttempt.check

    def track(socket: GatewayWebSocket) -> None:
        closed.append(socket)
        abort(socket)

    def stopped(attempt: SocketAttempt) -> None:
        attempt.abort()
        check(attempt)

    model = GatewayModel(TokenSession(Credentials(served.origin, served.access, "fixture", 9e9)))
    messages = [{"role": "user", "content": "Hello"}]
    gc.collect()
    monkeypatch.setattr(GatewayWebSocket, "abort", track)
    try:
        assert model.chat(messages, [])["content"] == "Hello"
        with monkeypatch.context() as cancel:
            cancel.setattr(SocketAttempt, "check", stopped)
            with pytest.raises(GatewayError, match="Lost connection"):
                model.chat(messages, [])
        assert len(closed) == 1
        assert closed[0].closed
        assert len(served.strata.sent) == 1
        assert model.chat(messages, [])["content"] == "Hello"
        assert len(served.strata.sent) == 2
    finally:
        model.close()


def _open_cap_ws(origin: str, access: str, caps: str) -> tuple[socket.socket, WSConnection]:
    """Open a raw wsproto client socket with an explicit X-Jarvis-Capabilities header."""
    parsed = urlsplit(origin)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    sock = socket.create_connection((host, port), timeout=5.0)
    try:
        conn = WSConnection(ConnectionType.CLIENT)
        headers: list[tuple[bytes, bytes]] = [(b"Authorization", f"Bearer {access}".encode())]
        if caps:
            headers.append((b"X-Jarvis-Capabilities", caps.encode()))
        sock.sendall(
            conn.send(
                Request(
                    host=f"{host}:{port}",
                    target=CHAT_SOCKET,
                    extra_headers=headers,
                )
            )
        )
    except Exception:
        sock.close()
        raise
    return sock, conn


def _ws_read_json(
    sock: socket.socket, conn: WSConnection, pending: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    if pending:
        return pending.pop(0)
    buf: list[str] = []
    found: list[dict[str, Any]] = []
    while not found:
        chunk = sock.recv(65536)
        assert chunk, "socket closed unexpectedly"
        conn.receive_data(chunk)
        for ev in conn.events():
            if isinstance(ev, TextMessage):
                buf.append(ev.data)
                if ev.message_finished:
                    found.append(json.loads("".join(buf)))
                    buf.clear()
    first = found.pop(0)
    if pending is not None and found:
        pending.extend(found)
    return first


def test_chat_socket_negotiates_zlib_and_in_band_cancel(served: Served) -> None:
    sock, conn = _open_cap_ws(served.origin, served.access, "cancel,zlib")
    try:
        ready = _ws_read_json(sock, conn)
        assert ready == {"type": "ready", "version": 1, "capabilities": ["cancel", "zlib"]}

        # Send a zlib-compressed generate request as a binary frame.
        payload = json.dumps(
            {
                "type": "generate",
                "id": 1,
                "body": {"messages": [{"role": "user", "content": "hi " * 600}], "stream": False},
            }
        ).encode()
        compressed = zlib.compress(payload, level=1)
        assert len(compressed) < len(payload) // 4
        sock.sendall(conn.send(BytesMessage(data=compressed)))
        res1 = _ws_read_json(sock, conn)
        assert res1["type"] == "result"
        assert res1["id"] == 1
        assert res1["status"] == 200

        # A late cancel for an already-completed turn is ignored and leaves the socket open.
        sock.sendall(conn.send(TextMessage(data=json.dumps({"type": "cancel", "id": 1}))))
        sock.sendall(
            conn.send(
                TextMessage(
                    data=json.dumps(
                        {
                            "type": "generate",
                            "id": 2,
                            "body": {
                                "messages": [{"role": "user", "content": "again"}],
                                "stream": False,
                            },
                        }
                    )
                )
            )
        )
        res2 = _ws_read_json(sock, conn)
        assert res2["type"] == "result"
        assert res2["id"] == 2
        assert res2["status"] == 200
    finally:
        sock.close()


def test_chat_socket_rejects_oversized_zlib_payload(served: Served) -> None:
    sock, conn = _open_cap_ws(served.origin, served.access, "zlib")
    try:
        ready = _ws_read_json(sock, conn)
        assert ready["capabilities"] == ["zlib"]
        # Small compressed payload that expands well past MAX_CALL_BODY (zip-bomb defense).
        bomb = zlib.compress(b"a" * (MAX_CALL_BODY + 4096), level=9)
        sock.sendall(conn.send(BytesMessage(data=bomb)))
        closed = False
        for _ in range(10):
            data = sock.recv(65536)
            if not data:
                closed = True
                break
            conn.receive_data(data)
            if any(isinstance(ev, CloseConnection) for ev in conn.events()):
                closed = True
                break
        assert closed
    finally:
        sock.close()


def test_chat_socket_cancels_upstream_immediately_during_prefill(tmp_path: Path) -> None:
    """In-band cancel aborts a stalled upstream stream before the first token arrives."""
    started = threading.Event()
    aborted = threading.Event()
    calls = 0

    class StalledStream(httpx.SyncByteStream):
        @override
        def __iter__(self) -> Generator[bytes]:
            started.set()
            aborted.wait(5.0)
            if aborted.is_set():
                raise httpx.ReadError("cancelled")
            yield from ()

        @override
        def close(self) -> None:
            aborted.set()

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path.endswith("/models"):
            listed = {"id": "x", "status": {"value": "loaded"}}
            return httpx.Response(200, json={"data": [{**listed, "context_length": 65536}]})
        calls += 1
        if calls == 1:
            return httpx.Response(
                200, stream=StalledStream(), headers={"Content-Type": "text/event-stream"}
            )
        return httpx.Response(200, content=SSE, headers={"Content-Type": "text/event-stream"})

    with _served(tmp_path) as s:
        s.site.chat.model = StrataModel(
            ModelConfig(base_url="http://127.0.0.1:9/v1", model="owner-model"),
            OWNER_KEY,
            transport=httpx.MockTransport(respond),
        )
        sock, conn = _open_cap_ws(s.origin, s.access, "cancel,zlib")
        try:
            ready = _ws_read_json(sock, conn)
            assert ready["capabilities"] == ["cancel", "zlib"]
            sock.sendall(
                conn.send(
                    TextMessage(
                        data=json.dumps(
                            {
                                "type": "generate",
                                "id": 1,
                                "body": {
                                    "messages": [{"role": "user", "content": "slow prefill"}],
                                    "stream": True,
                                },
                            }
                        )
                    )
                )
            )
            start_frame = _ws_read_json(sock, conn)
            assert start_frame["type"] == "start"
            assert started.wait(2.0)

            # Cancel while upstream has emitted ZERO tokens.
            sock.sendall(conn.send(TextMessage(data=json.dumps({"type": "cancel", "id": 1}))))
            assert aborted.wait(1.0), "upstream Strata stream was not closed on in-band cancel"
            end_frame = _ws_read_json(sock, conn)
            assert end_frame == {"type": "interrupted", "id": 1}

            # Same socket immediately serves the next turn with zero reconnect.
            sock.sendall(
                conn.send(
                    TextMessage(
                        data=json.dumps(
                            {
                                "type": "generate",
                                "id": 2,
                                "body": {
                                    "messages": [{"role": "user", "content": "next"}],
                                    "stream": True,
                                },
                            }
                        )
                    )
                )
            )
            frames = []
            pending: list[dict[str, Any]] = []
            while True:
                fr = _ws_read_json(sock, conn, pending)
                frames.append(fr)
                if fr["type"] in {"done", "interrupted", "result"}:
                    break
            assert frames[0]["type"] == "start"
            assert frames[-1] == {"type": "done", "id": 2}
        finally:
            sock.close()


def _ws_expect_close(sock: socket.socket, conn: WSConnection) -> str | None:
    """Read until the peer sends a WebSocket close frame or closes the socket."""
    for _ in range(10):
        data = sock.recv(65536)
        if not data:
            return ""
        conn.receive_data(data)
        for ev in conn.events():
            if isinstance(ev, CloseConnection):
                return ev.reason
    return None


@dataclass
class _StubLink:
    sent: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    raw_sent: list[str] = field(default_factory=list)
    incoming: list[list[bytes | str]] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    fail_send: bool = False
    fail_receive: bool = False

    def send(self, kind: str, /, **values: object) -> None:
        if self.fail_send:
            raise listen.GoneError
        self.sent.append((kind, dict(values)))

    def send_raw_text(self, text: str) -> None:
        if self.fail_send:
            raise listen.GoneError
        self.raw_sent.append(text)

    def receive(self) -> list[bytes | str]:
        return self.incoming.pop(0) if self.incoming else []

    def receive_nowait(self) -> list[bytes | str]:
        if self.fail_receive:
            raise listen.GoneError
        return self.incoming.pop(0) if self.incoming else []

    def close(self, why: str = "") -> None:
        self.closed.append(why)


@dataclass(frozen=True)
class _FailingRecvSock:
    fd: int

    def fileno(self) -> int:
        return self.fd

    @staticmethod
    def recv(*_args: object, **_kwargs: object) -> bytes:
        raise OSError("reset")


def test_socket_turn_write_chunk_and_delta() -> None:
    server_sock, client_sock = socket.socketpair()
    try:
        link = _StubLink()
        turn = gateway_socket.SocketTurn(cast("listen.Link", link), server_sock, 1, {})

        turn.write(b"{bad")
        assert link.sent[-1] == ("interrupted", {"id": 1})
        assert turn.finished

        turn.finished = False
        turn.write(b'{"ok":true}')
        assert link.sent[-1][0] == "result"
        assert link.sent[-1][1]["body"] == {"ok": True}

        turn.chunk(b": keepalive\n")
        assert not link.raw_sent
        turn.chunk(b'data: {"choices":[]}\n')
        assert link.raw_sent == ['{"type":"delta","id":1,"event":{"choices":[]}}']
        for bad_chunk in (b"data: \xff\n", b"data: {\n", b"data: []\n"):
            with pytest.raises(OSError, match="Invalid model event"):
                turn.chunk(bad_chunk)

        turn.chunk(b"data: [DONE]\n")
        assert turn.saw_end
        turn.chunk(b'data: {"choices":[]}\n')
        turn.send_delta_raw('{"ignored":true}')
        assert len(link.raw_sent) == 1

        turn.saw_end = False
        link.fail_send = True
        with pytest.raises(OSError, match="Chat socket closed"):
            turn.send_delta_raw('{"a":1}')
    finally:
        server_sock.close()
        client_sock.close()


def test_socket_turn_gone_and_poll_cancel() -> None:
    server_sock, client_sock = socket.socketpair()
    try:
        link = _StubLink()
        turn = gateway_socket.SocketTurn(cast("listen.Link", link), server_sock, 1, {})

        assert not turn.gone()
        client_sock.sendall(b"x")
        assert not turn.gone()
        assert not turn.disconnected

        bad_recv_turn = gateway_socket.SocketTurn(
            cast("listen.Link", link),
            cast("socket.socket", _FailingRecvSock(server_sock.fileno())),
            2,
            {},
        )
        assert bad_recv_turn.gone()
        assert bad_recv_turn.disconnected
        assert server_sock.recv(1) == b"x"

        cancel_turn = gateway_socket.SocketTurn(
            cast("listen.Link", link), server_sock, 7, {}, allow_cancel=True
        )
        client_sock.sendall(b"p")
        link.incoming.append(['{"type":"ping"}', '{"type":"cancel","id":99}'])
        assert not cancel_turn.gone()
        assert not cancel_turn.cancelled

        link.incoming.append(['{"type":"cancel","id":7}'])
        assert cancel_turn.gone()
        assert cancel_turn.cancelled
        assert cancel_turn.gone()
        with pytest.raises(OSError, match="cancelled"):
            cancel_turn.send_delta_raw('{"a":1}')
        with pytest.raises(OSError, match="cancelled"):
            cancel_turn.chunk(b'data: {"a":1}\n')

        bad_frame_turn = gateway_socket.SocketTurn(
            cast("listen.Link", link), server_sock, 8, {}, allow_cancel=True
        )
        link.incoming.append(["{bad"])
        assert bad_frame_turn.gone()
        assert bad_frame_turn.disconnected

        gone_read_turn = gateway_socket.SocketTurn(
            cast("listen.Link", link), server_sock, 9, {}, allow_cancel=True
        )
        link.fail_receive = True
        assert gone_read_turn.gone()
        assert gone_read_turn.disconnected
        link.fail_receive = False

        assert server_sock.recv(1) == b"p"
        client_sock.close()
        eof_turn = gateway_socket.SocketTurn(cast("listen.Link", link), server_sock, 10, {})
        assert eof_turn.gone()
        assert eof_turn.disconnected

        server_sock.close()
        closed_turn = gateway_socket.SocketTurn(cast("listen.Link", link), server_sock, 11, {})
        assert closed_turn.gone()
        assert closed_turn.disconnected
    finally:
        server_sock.close()
        client_sock.close()


def test_socket_turn_watch_cancel_fallback_and_edges(monkeypatch: pytest.MonkeyPatch) -> None:
    server_sock, client_sock = socket.socketpair()
    try:
        link = _StubLink()
        no_cancel = gateway_socket.SocketTurn(
            cast("listen.Link", link), server_sock, 1, {}, allow_cancel=False
        )
        with no_cancel.watch_cancel(lambda: pytest.fail("should not cancel")):
            assert not no_cancel.cancelled

        turn = gateway_socket.SocketTurn(
            cast("listen.Link", link), server_sock, 1, {}, allow_cancel=True
        )
        with monkeypatch.context() as mp:

            def fail_pair(*_args: object, **_kwargs: object) -> tuple[socket.socket, socket.socket]:
                raise OSError("emfile")

            mp.setattr(socket, "socketpair", fail_pair)
            with turn.watch_cancel(lambda: pytest.fail("should not cancel")):
                assert not turn.gone()

        with monkeypatch.context() as mp:
            select_called = threading.Event()

            def fail_select(*_args: object, **_kwargs: object) -> object:
                select_called.set()
                raise OSError("ebadf")

            mp.setattr(select, "select", fail_select)
            with turn.watch_cancel(lambda: pytest.fail("should not cancel")):
                assert select_called.wait(1.0)
                assert not turn.gone()

        # Non-cancel frame loops back in watch thread, then matching cancel invokes on_cancel.
        cancelled = threading.Event()
        link.incoming.extend([['{"type":"ping"}'], ['{"type":"cancel","id":1}']])
        with turn.watch_cancel(cancelled.set):
            assert not turn.gone()
            client_sock.sendall(b"1")
            assert cancelled.wait(1.0)
        assert turn.cancelled
    finally:
        server_sock.close()
        client_sock.close()


def test_chat_socket_capabilities_ping_and_frame_errors(served: Served) -> None:
    # Oversized X-Jarvis-Capabilities header negotiates no capabilities.
    sock, conn = _open_cap_ws(served.origin, served.access, "a" * 129)
    try:
        assert _ws_read_json(sock, conn) == {"type": "ready", "version": 1}
        sock.sendall(conn.send(TextMessage(data='{"type":"ping"}')))
        assert _ws_read_json(sock, conn) == {"type": "pong"}
    finally:
        sock.close()

    # Mixed case + unknown capability tokens normalize to sorted known caps.
    sock, conn = _open_cap_ws(served.origin, served.access, "ZLIB , unknown , , Cancel")
    try:
        assert _ws_read_json(sock, conn) == {
            "type": "ready",
            "version": 1,
            "capabilities": ["cancel", "zlib"],
        }
        # Revoking the device causes ping to close the socket cleanly.
        assert served.site.computers().revoke(served.device)
        sock.sendall(conn.send(TextMessage(data='{"type":"ping"}')))
        assert _ws_expect_close(sock, conn) == "sign-in changed"
    finally:
        sock.close()


def test_chat_socket_rejects_malformed_and_invalid_frames(served: Served) -> None:
    bad_frames: list[tuple[str, bytes | str, str]] = [
        ("zlib", b"not-zlib", ""),
        ("zlib", zlib.compress(b"\xff\xfe"), ""),
        ("", "{bad", ""),
        ("", "[]", ""),
        ("", '{"type":"generate","id":0,"body":{}}', "invalid request"),
        ("", '{"type":"generate","id":true,"body":{}}', "invalid request"),
        ("", '{"type":"generate","id":1,"body":[]}', "invalid request"),
        ("", '{"type":"cancel","id":1}', "invalid request"),
    ]
    for caps, payload, expected_reason in bad_frames:
        sock, conn = _open_cap_ws(served.origin, served.access, caps)
        try:
            _ = _ws_read_json(sock, conn)
            event = (
                BytesMessage(data=payload)
                if isinstance(payload, bytes)
                else TextMessage(data=payload)
            )
            sock.sendall(conn.send(event))
            reason = _ws_expect_close(sock, conn)
            assert reason == expected_reason
        finally:
            sock.close()


def test_chat_socket_admission_cap(served: Served) -> None:
    s_sock, c_sock = socket.socketpair()
    try:
        gw = Gateway(served.site.computers(), served.usage(), served.site.chat, LIMITS)
        bad = gateway_socket.serve(s_sock, Message(), "a=1", gw, lambda _p: "ok")
        assert bad is not None
        assert bad[0] == HTTPStatus.BAD_REQUEST
    finally:
        s_sock.close()
        c_sock.close()

    opened: list[socket.socket] = []
    try:
        for _ in range(8):
            sock, conn = _open_cap_ws(served.origin, served.access, "")
            opened.append(sock)
            assert _ws_read_json(sock, conn) == {"type": "ready", "version": 1}
        url = build_ws_url(served.origin, CHAT_SOCKET)
        with pytest.raises(UpgradeRefusedError) as refused:
            GatewayWebSocket(url, served.access)
        assert refused.value.status == 503
    finally:
        for sock in opened:
            sock.close()


@pytest.mark.parametrize(("send_ping", "expected"), [(False, "idle"), (True, "expired")])
def test_chat_socket_serve_timeouts(
    served: Served, monkeypatch: pytest.MonkeyPatch, *, send_ping: bool, expected: str
) -> None:
    gw = Gateway(served.site.computers(), served.usage(), served.site.chat, LIMITS)
    server_sock, client_sock = socket.socketpair()
    try:
        client = WSConnection(ConnectionType.CLIENT)
        req_lines = client.send(Request(host="127.0.0.1", target=CHAT_SOCKET)).decode().splitlines()
        ws_key = next(
            line.split(":", 1)[1].strip()
            for line in req_lines
            if line.lower().startswith("sec-websocket-key:")
        )
        headers = Message()
        headers["Upgrade"] = "websocket"
        headers["Connection"] = "Upgrade"
        headers["Sec-WebSocket-Version"] = "13"
        headers["Sec-WebSocket-Key"] = ws_key
        headers["Authorization"] = f"Bearer {served.access}"

        ticks = [0.0, 0.0, 100.0] if send_ping else [0.0, 100.0]

        def fake_monotonic() -> float:
            return ticks.pop(0) if ticks else 100.0

        done = threading.Event()

        def run() -> None:
            try:
                gateway_socket.serve(server_sock, headers, "", gw, lambda _p: "ok")
            finally:
                done.set()

        monkeypatch.setattr(listen, "POLL_S", 2.0)
        monkeypatch.setattr(gateway_socket, "time", SimpleNamespace(monotonic=fake_monotonic))
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        client_sock.settimeout(2.0)
        ready_seen = False
        close_reason: str | None = None
        while close_reason is None:
            chunk = client_sock.recv(65536)
            assert chunk
            client.receive_data(chunk)
            for ev in client.events():
                if isinstance(ev, TextMessage):
                    assert json.loads(ev.data) == {"type": "ready", "version": 1}
                    ready_seen = True
                    if send_ping:
                        client_sock.sendall(client.send(TextMessage(data='{"type":"ping"}')))
                elif isinstance(ev, CloseConnection):
                    close_reason = ev.reason
        assert ready_seen
        assert close_reason == expected
        assert done.wait(2.0)
    finally:
        server_sock.close()
        client_sock.close()


def test_chat_socket_binary_and_upstream_error_paths(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Non-zlib socket rejects a binary frame (listen.Link binary refusal).
    sock, conn = _open_cap_ws(served.origin, served.access, "")
    try:
        _ = _ws_read_json(sock, conn)
        sock.sendall(conn.send(BytesMessage(data=b"abc")))
        assert not sock.recv(65536)
    finally:
        sock.close()

    # Zlib socket accepts a fragmented binary frame and rejects an oversized binary frame.
    sock, conn = _open_cap_ws(served.origin, served.access, "zlib")
    try:
        _ = _ws_read_json(sock, conn)
        payload = zlib.compress(
            json.dumps(
                {
                    "type": "generate",
                    "id": 1,
                    "body": {"messages": [{"role": "user", "content": "frag"}], "stream": False},
                }
            ).encode()
        )
        mid = len(payload) // 2
        sock.sendall(conn.send(BytesMessage(data=payload[:mid], message_finished=False)))
        sock.sendall(conn.send(BytesMessage(data=payload[mid:], message_finished=True)))
        res = _ws_read_json(sock, conn)
        assert res["type"] == "result"
        assert res["status"] == 200

        oversized = b"\x00" * (MAX_CALL_BODY + 256)
        sock.sendall(conn.send(BytesMessage(data=oversized)))
        assert not sock.recv(65536)
    finally:
        sock.close()

    # Malformed upstream SSE JSON, non-dict JSON, and mid-stream ReadError all send interrupted.
    class _BrokenStream(httpx.SyncByteStream):
        @override
        def __iter__(self) -> Generator[bytes]:
            yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
            raise httpx.ReadError("upstream dropped")

    for response in (
        httpx.Response(
            200, content=b"data: {not-json\n\n", headers={"Content-Type": "text/event-stream"}
        ),
        httpx.Response(200, content=b"data: []\n\n", headers={"Content-Type": "text/event-stream"}),
        httpx.Response(200, stream=_BrokenStream(), headers={"Content-Type": "text/event-stream"}),
    ):
        monkeypatch.setattr(Strata, "__call__", lambda _self, _req, r=response: r)
        sock, conn = _open_cap_ws(served.origin, served.access, "")
        try:
            _ = _ws_read_json(sock, conn)
            sock.sendall(
                conn.send(
                    TextMessage(
                        data=json.dumps(
                            {
                                "type": "generate",
                                "id": 1,
                                "body": {
                                    "messages": [{"role": "user", "content": "err"}],
                                    "stream": True,
                                },
                            }
                        )
                    )
                )
            )
            frames = []
            pending: list[dict[str, Any]] = []
            while True:
                fr = _ws_read_json(sock, conn, pending)
                frames.append(fr)
                if fr["type"] in {"done", "interrupted", "result"}:
                    break
            assert frames[-1] == {"type": "interrupted", "id": 1}
        finally:
            sock.close()


def test_gateway_reports_challenge_without_page_text_or_site_diagnostics(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    def challenge(_self: PageReader, url: str, **_kwargs: object) -> Page:
        return Page(
            url,
            "Client Challenge",
            "A required part couldn't load. Disable any ad blockers. Private details.",
        )

    monkeypatch.setattr(PageReader, "read", challenge)
    with served.cli() as client:
        reply = client.post("/gateway/v1/web/read", json={"url": "https://example.org/news"}).json()
        assert not reply["ok"]
        assert reply["reason"] == "challenge"
        assert "Private details" not in str(reply)
        assert "ad blockers" not in str(reply)
