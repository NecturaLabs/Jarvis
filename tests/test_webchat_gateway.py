"""The gateway a signed-in computer reaches the model through (ADR 0061)."""

import json
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, override

import httpx
import pytest
from front_server import Server
from gateway_client import CHAT, Computer, finish_turn, generate, run_turn, said
from looked_up import Made, html, needs_program
from rust_relay import Handled, Relay
from web_accounts import Accounts, Identity, Use
from web_site import (
    COMPLETIONS,
    MAX_CALL_BODY,
    MODELS,
    SESSION_COOKIE,
    TERMS_VERSION,
    USAGE,
    DiscordAuth,
    Research,
    Site,
)

from jarvis import config
from jarvis.config import ModelConfig, ToolsConfig
from jarvis.config_testers import TierLimits
from jarvis.model import StrataModel
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.usage import Spent

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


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


def judges(body: dict[str, Any]) -> bool:
    """Whether a call is the filters' question about a look-up."""
    return [tool["function"]["name"] for tool in body.get("tools") or ()] == ["verdict"]


def allowed() -> httpx.Response:
    """The answer to it."""
    call = {"name": "verdict", "arguments": json.dumps({"verdict": "allow"})}
    message = {"role": "assistant", "content": None, "tool_calls": [{"function": call}]}
    return httpx.Response(200, json={"choices": [{"message": message}]})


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
        if judges(body):
            self.sent.pop()
            return allowed()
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
    store: Accounts
    site: Site
    strata: Strata
    profile: str
    access: str
    device: str

    def cli(self, token: str | None = None) -> httpx.Client:
        return Computer(self.origin, self.access if token is None else token).http()

    def computer(self) -> Computer:
        return Computer(self.origin, self.access)

    def usage(self) -> Use:
        return self.site.usage_store()


@pytest.fixture
def served(tmp_path: Path) -> Generator[Served]:
    with serving(tmp_path) as running:
        yield running


@contextmanager
def serving(
    tmp_path: Path,
    *,
    denied: frozenset[str] = frozenset(),
    strata: Strata | None = None,
    web: Made | None = None,
) -> Generator[Served]:
    """Serve one tester's computer, with a model that calls every look-up harmless.

    Look-ups reach `web`, and nothing when there is none.
    """
    store = Accounts(tmp_path / "access.sqlite3")
    store.allow_discord(ACCOUNT, permitted=True)
    token = store.grant(TESTER)
    user = store.session(token or "")
    assert user is not None
    strata = strata or Strata()
    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9/v1", model="owner-model"),
        OWNER_KEY,
        transport=httpx.MockTransport(strata),
    )
    relay = None if web is None else Relay(Handled(web.client()), tmp_path)
    tools = ToolsConfig(program=str(relay.path)) if relay else ToolsConfig()
    site = Site(
        "",
        tmp_path,
        ChatService(model),
        testers=LIMITS,
        research=Research(tools=tools, denied=denied),
        usage=Use(tmp_path / "usage.sqlite3", LIMITS, store.is_owner),
    )
    site.terms().accept(user.profile, TERMS_VERSION)
    tokens = site.computers().sign_in(user.profile)
    with Server(0, site) as srv:
        origin = f"http://127.0.0.1:{srv.server_address[1]}"
        auth = DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store)
        srv.site = replace(site, origin=origin, auth=auth)
        srv.start()
        try:
            yield Served(
                origin, store, srv.site, strata, user.profile, tokens.access, tokens.device
            )
        finally:
            srv.shutdown()
            if relay:
                relay.close()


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
    assert not served.site.computers().knows(served.access)


def test_a_call_that_is_no_chat_completion_is_refused(served: Served) -> None:
    with served.cli() as cli:
        assert cli.post(COMPLETIONS, json={"messages": []}).status_code == 400
        listed = cli.post(COMPLETIONS, content=b"[]", headers={"Content-Type": "application/json"})
        assert listed.status_code == 400
        assert cli.get(COMPLETIONS).status_code == 404
    assert not served.strata.sent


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


def test_over_its_limit_a_chat_socket_is_refused_with_the_reset(served: Served) -> None:
    served.usage().record(served.profile, Spent(prompt=1000))
    with served.cli() as cli:
        usage = cli.get(USAGE).json()
    reset = served.usage().usage(served.profile).five.resets
    assert reset is not None
    assert usage["five_hours"]["resets"] == reset
    with served.computer().chat() as ws:
        assert ws.receive() == {"type": "ready", "version": 1}
        (refused,) = run_turn(ws, 1)
    assert (refused["type"], refused["status"]) == ("result", 429)
    assert 0 < int(refused["headers"]["Retry-After"]) <= 5 * 3600
    assert refused["body"]["error"]["type"] == "usage_limit"
    assert refused["body"]["error"]["resets_at"] == reset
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


@needs_program
def test_cli_backend_research(tmp_path: Path) -> None:
    guide = {"title": "Guide", "url": "https://example.org/page", "content": "sample"}
    web = Made([guide, *({**guide, "url": f"{guide['url']}/{n}"} for n in range(5))])
    route = "/gateway/v1/web/search"
    with serving(tmp_path, web=web) as served:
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
            assert not web.asked
            result = client.post(route, json={"query": "news", "count": 3})
            assert result.status_code == 200
            assert "https://example.org/page\n" in result.json()["text"]
            assert "4. Guide" not in result.json()["text"]
            assert web.searched() == ["news"]
            denied = client.post("/gateway/v1/web/read", json={"url": "http://127.0.0.1/"})
            assert not denied.json()["ok"]
            served.usage().pause(served.profile, paused=True, actor="test")
            assert client.post(route, json={"query": "news"}).status_code == 403
            assert web.searched() == ["news"]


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


@needs_program
def test_research_gateway_distinguishes_missing_threads_and_read_failures(tmp_path: Path) -> None:
    web = Made()
    with serving(tmp_path, web=web) as served, served.cli() as client:
        route = "/gateway/v1/web/read"
        data = {"url": "https://old.reddit.com/r/Coffee/comments/abc123/test/"}
        reply = client.post(route, json=data).json()
        assert not reply["ok"]
        assert "archived" in reply["text"]
        web.busy = 40
        reply = client.post(route, json=data).json()
        assert not reply["ok"]
        assert "busy" in reply["text"]
        assert "40" in reply["text"]


@needs_program
def test_gateway_reddit_search_and_read(tmp_path: Path) -> None:
    beans = {"title": "Roasting", "url": "https://www.reddit.com/r/Coffee/comments/abc123/beans/"}
    post = {"id": "abc123", "subreddit": "Coffee", "title": "Roasting", "selftext": "Light roast"}
    web = Made([beans], posts={"abc123": post}, comments=[{"score": 4, "body": "Good beans"}])
    route = "/gateway/v1/reddit/search"
    read = "/gateway/v1/reddit/read"
    with serving(tmp_path, web=web) as served:
        with served.cli("") as visitor:
            assert visitor.post(route, json={"query": "beans"}).status_code == 401
        with served.cli() as client:
            for args in (
                {},
                {"query": "beans", "count": 9},
                {"query": "beans", "subreddit": "../bad"},
            ):
                assert client.post(route, json=args).status_code == 400
            for args in ({}, {"result": 1}, {"post_id": "../abc"}, {"post_id": "abc", "result": 1}):
                assert client.post(read, json=args).status_code == 400
            assert not web.asked
            data = client.post(
                route, json={"query": "beans", "subreddit": "Coffee", "count": 2}
            ).json()
            assert data["ok"]
            assert "post_id abc123" in data["text"]
            assert web.searched() == ["site:reddit.com/r/Coffee beans"]
            details = client.post(read, json={"post_id": "abc123"}).json()
            assert details["ok"]
            assert "Light roast" in details["text"]
            assert "Good beans" in details["text"]
            served.usage().pause(served.profile, paused=True, actor="test")
            assert client.post(read, json={"post_id": "abc123"}).status_code == 403


@needs_program
def test_gateway_can_disable_reddit_tools(tmp_path: Path) -> None:
    web = Made()
    with (
        serving(tmp_path, denied=frozenset({"reddit_search", "reddit_read"}), web=web) as server,
        server.cli() as client,
    ):
        assert client.post("/gateway/v1/reddit/search", json={"query": "coffee"}).status_code == 403
        assert client.post("/gateway/v1/reddit/read", json={"post_id": "abc"}).status_code == 403
        post = {"url": "https://old.reddit.com/r/Coffee/comments/abc123/post/"}
        assert client.post("/gateway/v1/web/read", json=post).status_code == 403
    assert not web.asked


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


def test_a_call_that_the_model_server_never_answers_is_not_told_as_not_started(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(_self: Strata, _request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("private transport details")

    monkeypatch.setattr(Strata, "__call__", unavailable)
    with served.cli() as cli:
        answer = cli.post(COMPLETIONS, json={"messages": [{"role": "user", "content": "Example"}]})
    assert "private transport details" not in answer.text
    assert answer.status_code == 502
    assert "Jarvis-Dispatch" not in answer.headers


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


def _shows(url: object, **more: object) -> list[dict[str, object]]:
    return [{"type": "text", "text": "Look"}, {"type": "image_url", "image_url": url, **more}]


@pytest.mark.parametrize(
    "content",
    [
        _shows({"url": "/home/me/private.png"}),
        _shows({"url": "file:///home/me/private.png"}),
        _shows({"url": "http://127.0.0.1:9/x"}),
        _shows({"url": "https://example.com/x.png"}),
        _shows({"url": "data:text/plain;base64,eA=="}),
        _shows({"url": ["data:image/png;base64,eA=="]}),
        _shows("data:image/png;base64,eA=="),
        _shows(None),
        [{"type": "text", "text": "Look", "image_url": {"url": "/home/me/private.png"}}],
        [{"type": "input_audio", "input_audio": {"data": "/home/me/private.wav"}}],
        [{"type": "video_url", "video_url": {"url": "/home/me/private.mp4"}}],
        [{"type": ["image_url"], "image_url": {"url": "/home/me/private.png"}}],
        {"type": "image_url", "image_url": {"url": "/home/me/private.png"}},
        ["/home/me/private.png"],
        5,
    ],
)
def test_a_call_shows_the_model_only_pictures_it_holds(served: Served, content: object) -> None:
    """The model server opens a path or an address by itself, on the owner's PC."""
    said_before = {"role": "user", "content": _shows({"url": "data:image/png;base64,eA=="})}
    for role in ("user", "tool"):
        messages = [said_before, {"role": role, "content": content}]
        with served.computer().http() as cli:
            answer = cli.post(COMPLETIONS, json={"messages": messages})
        assert answer.status_code == 400
        assert answer.json()["error"]["type"] == "invalid_request"
    assert not served.strata.sent
    with served.computer().http() as cli:
        messages = [said_before, {"role": "assistant", "content": None}]
        assert cli.post(COMPLETIONS, json={"messages": messages}).status_code == 200
    assert served.strata.body()["messages"] == messages


def test_a_call_that_nests_too_deep_is_told_so(served: Served) -> None:
    deep = "[" * 200_000 + "]" * 200_000
    with served.computer().http() as cli:
        answer = cli.post(
            COMPLETIONS,
            content=f'{{"messages": {deep}}}',
            headers={"Content-Type": "application/json"},
        )
    assert answer.status_code == 400
    assert answer.json()["error"]["message"] == "Send a chat completion."


def test_a_call_sets_nothing_of_the_model_server_itself(served: Served) -> None:
    own = {"strata_prefix": {"messages": 1}, "strata_mcp": True, "strata_tune": {"a": 1}}
    with served.computer().http() as cli:
        cli.post(COMPLETIONS, json=generate(1)["body"] | own | {"seed": 7})
    sent = served.strata.body()
    assert sent["seed"] == 7
    assert not [name for name in sent if name.startswith("strata_")]


def test_a_chat_socket_needs_a_token_and_checks_it_again_for_each_turn(served: Served) -> None:
    with Computer(served.origin, "").chat() as visitor:
        assert visitor.status == 401
    with Computer(served.origin, "not-a-token").chat() as wrong:
        assert wrong.status == 401
    with served.computer().socket(f"{CHAT}/none") as unknown:
        assert unknown.status == 404
    with served.computer().chat() as ws:
        assert ws.receive() == {"type": "ready", "version": 1}
        served.usage().pause(served.profile, paused=True, actor="fixture")
        (paused,) = run_turn(ws, 1)
        assert paused["status"] == 403
        assert paused["body"]["error"]["type"] == "paused"
        served.usage().pause(served.profile, paused=False, actor="fixture")
        assert served.site.computers().revoke(served.device)
        (revoked,) = run_turn(ws, 2)
        assert revoked["status"] == 401
    assert not served.strata.sent


def test_a_generation_cut_short_is_told_and_counted_once(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(globals(), "SSE", SSE.removesuffix(b"data: [DONE]\n\n"))
    with served.computer().chat() as ws:
        ws.receive()
        frames = run_turn(ws, 1, stream=True)
        assert [frame["type"] for frame in frames] == ["start", *["delta"] * 3, "interrupted"]
        assert len(served.strata.sent) == 1
        assert served.usage().usage(served.profile).five.used == 10 + 9 + 2
        assert said(run_turn(ws, 2)) == "Hello"
        assert len(served.strata.sent) == 2


def test_chat_socket_negotiates_zlib_and_in_band_cancel(served: Served) -> None:
    with served.computer().chat("cancel,zlib") as ws:
        assert ws.receive() == {
            "type": "ready",
            "version": 1,
            "capabilities": ["cancel", "zlib"],
        }

        # Send a zlib-compressed generate request as a binary frame.
        payload = json.dumps(generate(1, "hi " * 600)).encode()
        compressed = zlib.compress(payload, level=1)
        assert len(compressed) < len(payload) // 4
        ws.send_bytes(compressed)
        assert said(finish_turn(ws, 1)) == "Hello"
        assert served.strata.body()["messages"][0]["content"] == "hi " * 600

        # A late cancel for an already-completed turn is ignored and leaves the socket open.
        ws.send_json({"type": "cancel", "id": 1})
        assert said(run_turn(ws, 2, "again")) == "Hello"


def test_chat_socket_rejects_oversized_zlib_payload(served: Served) -> None:
    with served.computer().chat("zlib") as ws:
        assert ws.receive()["capabilities"] == ["zlib"]
        # Small compressed call that expands well past MAX_CALL_BODY (zip-bomb defense).
        bomb = json.dumps(generate(1, "a" * (MAX_CALL_BODY + 4096))).encode()
        ws.send_bytes(zlib.compress(bomb, level=9))
        ws.closed()
    assert not served.strata.sent


def test_chat_socket_capabilities_ping_and_frame_errors(served: Served) -> None:
    # Oversized X-Jarvis-Capabilities header negotiates no capabilities.
    with served.computer().chat("a" * 129) as ws:
        assert ws.receive() == {"type": "ready", "version": 1}
        ws.send_json({"type": "ping"})
        assert ws.receive() == {"type": "pong"}

    # Mixed case + unknown capability tokens normalize to sorted known caps.
    with served.computer().chat("ZLIB , unknown , , Cancel") as ws:
        assert ws.receive() == {
            "type": "ready",
            "version": 1,
            "capabilities": ["cancel", "zlib"],
        }
        # Revoking the device causes ping to close the socket cleanly.
        assert served.site.computers().revoke(served.device)
        ws.send_json({"type": "ping"})
        assert ws.closed().reason == "sign-in changed"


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
        with served.computer().chat(caps) as ws:
            ws.receive()
            if isinstance(payload, bytes):
                ws.send_bytes(payload)
            else:
                ws.send_text(payload)
            assert (ws.closed().reason or "") == expected_reason
    assert not served.strata.sent


@needs_program
def test_gateway_reports_challenge_without_page_text_or_site_diagnostics(tmp_path: Path) -> None:
    screen = "A required part couldn't load. Disable any ad blockers. Private details."
    news = "https://example.org/news"
    web = Made(pages={news: html("Client Challenge", screen)})
    with serving(tmp_path, web=web) as served, served.cli() as client:
        reply = client.post("/gateway/v1/web/read", json={"url": "https://example.org/news"}).json()
        assert not reply["ok"]
        assert reply["reason"] == "challenge"
        assert "Private details" not in str(reply)
        assert "ad blockers" not in str(reply)


@needs_program
def test_a_signed_link_the_client_names_is_read(tmp_path: Path) -> None:
    link = (
        "https://example.org/report?sig=" + "a8f5f167f44f4964e6c998de" + "e827110c3e57b5b4f1f2a9d0"
    )
    web = Made(pages={link: html("Report", "Herons wade.")})
    with serving(tmp_path, web=web) as served, served.cli() as client:
        reply = client.post("/gateway/v1/web/read", json={"url": link}).json()
        assert reply["ok"], reply
