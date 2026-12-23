"""The gateway a signed-in computer reaches the model through (ADR 0061)."""

import contextlib
import json
import logging
import select
import socket
import threading
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from email.message import Message
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, cast, override

import httpx
import pytest
from gateway_client import CHAT, DROPPED, Computer, finish_turn, generate, run_turn, said
from waiting import wait_until
from webchat_engine import FilterProgram, require_sandbox
from wsproto import WSConnection
from wsproto.connection import ConnectionType
from wsproto.events import CloseConnection, Request, TextMessage

from jarvis import config
from jarvis.client.research import ROUTES
from jarvis.config import Config, ModelConfig, SpotifyConfig, ToolsConfig
from jarvis.config_testers import TierLimits
from jarvis.contract import CALLERS, SPOTIFY
from jarvis.efforts import Routing
from jarvis.model import StrataModel
from jarvis.operations import Result
from jarvis.policy import Origin
from jarvis.secretfile import write_private
from jarvis.web import page as webpage
from jarvis.web.page import Body, Page, PageReader
from jarvis_host.reader import lookups
from jarvis_host.spotify.api import SpotifyApi
from jarvis_host.spotify.auth import TokenStore
from jarvis_host.spotify.ops import SpotifyOps
from jarvis_host.spotify.rustspotify import spotify_ops
from jarvis_host.web.arctic import ArcticShift, Comment, Post, RedditBusyError
from jarvis_host.web.searxng import Hit, Searched, Searxng
from jarvis_host.webchat import gateway_socket, listen
from jarvis_host.webchat import gateway_spotify as music
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.chaterrors import ChatBusyError
from jarvis_host.webchat.devices import DeviceStore, Tokens
from jarvis_host.webchat.gateway import COMPLETIONS, MAX_CALL_BODY, MODELS, USAGE, Gateway
from jarvis_host.webchat.gateway_filter import LookupFilter
from jarvis_host.webchat.gateway_research import ResearchGateway
from jarvis_host.webchat.profile import SpotifyLink, spotify_path
from jarvis_host.webchat.server import Handler, Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.usage import Spent, UsageStore

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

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


def judges(body: dict[str, Any]) -> bool:
    """Whether a call is the filters' question about a look-up."""
    return [tool["function"]["name"] for tool in body.get("tools") or ()] == ["judge"]


def allowed(word: str = "allow") -> httpx.Response:
    """The answer to it."""
    message = {"role": "assistant", "content": word}
    return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}]})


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
    store: AuthStore
    site: Site
    strata: Strata
    profile: str
    access: str
    device: str

    def cli(self, token: str | None = None) -> httpx.Client:
        return Computer(self.origin, self.access if token is None else token).http()

    def computer(self) -> Computer:
        return Computer(self.origin, self.access)

    def usage(self) -> UsageStore:
        return self.site.usage_store()


def signed_in(devices: DeviceStore, profile: str) -> Tokens:
    device, code = devices.start("laptop", "Linux", "0.1.0")
    assert devices.decide(code, "session", profile, allow=True)
    tokens = devices.poll(device)
    assert isinstance(tokens, Tokens)
    return tokens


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
    lookups: LookupFilter | None = None,
) -> Generator[Served]:
    """Serve one tester's computer, with a model that calls every look-up harmless."""
    store = AuthStore(tmp_path / "access.sqlite3")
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
    devices = DeviceStore(tmp_path / "devices.sqlite3")
    site = Site(
        "",
        tmp_path,
        ChatService(model),
        devices=devices,
        testers=LIMITS,
        research=ResearchGateway(denied=denied, filter=lookups or LookupFilter(FilterProgram())),
        usage=UsageStore(tmp_path / "usage.sqlite3", LIMITS, store.is_owner),
    )
    site.terms().accept(user.profile, TERMS_VERSION)
    tokens = signed_in(devices, user.profile)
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


@pytest.mark.parametrize("web", ["python", "rust"])
def test_testers_research_goes_the_way_the_owners_settings_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, web: Literal["python", "rust"]
) -> None:
    asked: list[ToolsConfig] = []

    class _AskedError(Exception):
        """Ends the request once the settings were seen."""

    def web_ops(config: Config, **_more: object) -> None:
        asked.append(config.tools)
        raise _AskedError

    monkeypatch.setattr(lookups, "web_ops", web_ops)
    tools = ToolsConfig(web=web, program=str(tmp_path / "jarvis-tools"))
    exchange = SimpleNamespace(path=next(iter(ROUTES)))

    with pytest.raises(_AskedError):
        ResearchGateway.of(Config(tools=tools)).serve(cast("Any", exchange), cast("Any", None))

    assert asked == [tools]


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
    with served.cli() as cli:
        assert cli.get(MODELS).status_code == 200  # whoever answers is there to be asked
    with served.site.chat.claim(f"{served.profile}:cli", "first", stop), served.cli() as cli:
        busy = cli.post(COMPLETIONS, json={"messages": [{"role": "user", "content": "hi"}]})
    assert busy.status_code == 409
    assert busy.json()["error"]["type"] == "busy"
    assert busy.headers["Jarvis-Dispatch"] == "not-started"
    assert gateway.prepared({"messages": "nope"}) is None


def test_a_call_the_line_has_no_room_for_is_logged_as_refused(
    served: Served, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(*_args: object) -> None:
        raise ChatBusyError

    monkeypatch.setattr(type(served.site.chat), "claim", full)
    with caplog.at_level(logging.INFO), served.cli() as cli:
        body = {"messages": [{"role": "user", "content": "hi"}]}
        assert cli.post(COMPLETIONS, json=body).status_code == 503
        assert wait_until(lambda: any(r.msg == "A web request ended" for r in caplog.records))
    fields = [r.__dict__.get("fields") for r in caplog.records if r.msg.startswith("A computer's")]
    assert [found and found["outcome"] for found in fields] == ["refused"]
    routes = [
        found["route"]
        for r in caplog.records
        if (found := r.__dict__.get("fields")) and "route" in found
    ]
    assert routes == [COMPLETIONS]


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

    def save(_tools: ToolsConfig, _client: str, path: Path, **_: object) -> None:
        saved.append(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")

    monkeypatch.setattr("jarvis_host.webchat.profile.save_callback", save)

    def finish(browser: str) -> bool:
        return music.finish_cli_oauth(
            link,
            served.site.root,
            callback=callback,
            browser_state=browser,
            state=state,
            code="example",
            may_link=lambda name: name == served.profile,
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


@pytest.mark.parametrize("side", ["python", "rust"])
def test_testers_spotify_goes_the_way_the_owners_settings_say(
    served: Served, monkeypatch: pytest.MonkeyPatch, side: Literal["python", "rust"]
) -> None:
    tools = ToolsConfig(spotify=side, program=str(served.site.root / "missing"))
    link = SpotifyLink("client", served.store, tools)
    gateway = music.SpotifyGateway(served.site.computers(), served.site.root, link, served.origin)
    file = spotify_path(served.site.root / "profiles" / served.profile)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("fixture", encoding="utf-8")
    asked: list[tuple[Path, ToolsConfig]] = []

    def ops(client: str, path: Path, settings: SpotifyConfig, tools: ToolsConfig) -> SpotifyOps:
        asked.append((path, tools))
        return spotify_ops(client, path, settings, tools)

    monkeypatch.setattr(music, "spotify_ops", ops)
    headers = Message()
    headers["Authorization"] = f"Bearer {served.access}"
    body = b'{"op":"unknown"}'

    said = gateway.serve_post(headers, music.ACTION_ROUTE, lambda _: body, lambda _: "ok")

    assert said.status == 400
    assert asked == [(file, tools)]


def test_the_later_of_two_limits_holds_a_testers_spotify(tmp_path: Path, served: Served) -> None:
    link = SpotifyLink("client", served.store)

    assert link.held(tmp_path) is None
    link.hold(tmp_path, 3600, quota=True)
    link.hold(tmp_path, 2, quota=False)  # a request that was on its way when the first was told

    held = link.held(tmp_path)
    assert held is not None
    assert 3590 < held[0] <= 3600
    assert held[1]
    assert link.held(tmp_path / "another") is None


def test_callers_get_only_the_music_that_is_theirs(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = SpotifyLink("client", served.store)
    gateway = music.SpotifyGateway(served.site.computers(), served.site.root, link, served.origin)
    file = spotify_path(served.site.root / "profiles" / served.profile)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("fixture", encoding="utf-8")
    ran: list[tuple[str, object]] = []

    def run(_link: object, _root: object, op: str, args: object) -> Result:
        ran.append((op, args))
        return Result("Done.", Origin.SPOTIFY)

    monkeypatch.setattr(music, "_perform", run)
    headers = Message()
    headers["Authorization"] = f"Bearer {served.access}"

    def runs(op: str, args: object = None, **who: object) -> bool:
        ran.clear()
        body = json.dumps({"op": op, "args": args, **who}).encode()
        said = gateway.serve_post(headers, music.ACTION_ROUTE, lambda _: body, lambda _: "ok")
        assert said.body is not None
        assert said.body["ok"] is bool(ran)
        return bool(ran)

    listed = set(CALLERS["tools"])
    api = SpotifyApi(TokenStore("client", served.site.root / "token.json"))
    names = [op.name for op in SpotifyOps(api, SpotifyConfig()).operations()]
    assert listed.intersection(names)
    for name in [*names, *CALLERS["refused"], "no_such_tool", "Spotify_play", ""]:
        assert runs(name, callers=True) is (name in listed), name
        assert runs(name), name  # the account's own requests are as before
        assert runs(name, callers=False), name
    # What is unclear counts as callers.
    for unclear in (1, 0, None, "false", [], {}):
        assert not runs("spotify_like", callers=unclear), unclear
    assert runs("spotify_play", {"kind": "playlist", "query": "focus"}, callers=True)
    assert not runs("spotify_play", {"kind": "liked"}, callers=True)
    for more in (True, False, 1, 0, "false", None):
        assert not runs("spotify_now_playing", {"more": more}, callers=True), more
    # The refusal of a device that is unknown would name the others.
    for device in ("Kitchen", "", None):
        assert not runs("spotify_resume", {"device": device}, callers=True), device
    assert runs("spotify_resume", {"device": "Kitchen"})
    assert not runs("spotify_play", {"kind": "track", "query": "x", "Kind": "liked"}, callers=True)
    assert not runs("spotify_play", {"kind": ["liked"]}, callers=True)
    assert not runs("spotify_pause", ["more"], callers=True)


class CallersMusic:
    """Asks the gateway for music, with Spotify's answers scripted."""

    def __init__(self, served: Served, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.queue: Sequence[object] = ()
        self.refused: httpx.Response | None = None
        self.goes_through = 0  # commands, before Spotify refuses
        self.song = {"uri": "spotify:track:q", "name": "Next Song", "artists": [{"name": "A"}]}
        self.file = spotify_path(served.site.root / "profiles" / served.profile)
        link = SpotifyLink("client", served.store)
        self._gateway = music.SpotifyGateway(
            served.site.computers(), served.site.root, link, served.origin
        )
        self._headers = Message()
        self._headers["Authorization"] = f"Bearer {served.access}"

        def ops(*_: object) -> SpotifyOps:
            client = httpx.Client(
                base_url="https://spotify.example", transport=httpx.MockTransport(self._spotify)
            )
            tokens = TokenStore("client", tmp_path / "token.json")
            return SpotifyOps(SpotifyApi(tokens, client), SpotifyConfig())

        monkeypatch.setattr(music, "spotify_ops", ops)
        monkeypatch.setattr(TokenStore, "access_token", lambda *_, **__: "a")
        # Each request is looked at by itself: no limit is kept from the one before.
        monkeypatch.setattr(SpotifyLink, "held", lambda *_: None)

    def sign_in(self) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text("fixture", encoding="utf-8")

    def _spotify(self, request: httpx.Request) -> httpx.Response:
        if self.refused is not None:
            if self.goes_through == 0:
                return self.refused
            self.goes_through -= request.method != "GET"
        if request.url.path.endswith("/queue") and request.method == "GET":
            return httpx.Response(200, json={"currently_playing": None, "queue": list(self.queue)})
        if request.url.path.endswith("/search"):
            other = {**self.song, "uri": "spotify:track:r", "name": "Another Song"}
            songs = {"tracks": {"items": [self.song, other]}, "artists": {"items": []}}
            return httpx.Response(200, json=songs)
        return httpx.Response(204)

    def ask(self, op: str, args: object, *, callers: bool) -> tuple[object, object]:
        body = json.dumps({"op": op, "args": args, "callers": callers}).encode()
        said = self._gateway.serve_post(
            self._headers, music.ACTION_ROUTE, lambda _: body, lambda _: "ok"
        )
        assert said.body is not None
        return said.body.get("ok"), said.body.get("text")


def test_callers_do_not_learn_what_was_in_the_users_queue(
    served: Served, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spotify = CallersMusic(served, monkeypatch, tmp_path)
    spotify.sign_in()
    wanted = {"query": "Next Song"}

    def told(*, callers: bool) -> list[tuple[object, object]]:
        answers = []
        for waiting in ([], [spotify.song]):
            spotify.queue = waiting
            answers.append(spotify.ask("spotify_queue", wanted, callers=callers))
        return answers

    added, already = told(callers=False)
    assert added != already
    assert told(callers=True) == [(True, CALLERS["done"]["spotify_queue"])] * 2


def test_callers_do_not_learn_how_the_users_spotify_stands(
    served: Served, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spotify = CallersMusic(served, monkeypatch, tmp_path)
    failed = (False, CALLERS["failed"])
    wanted = {"query": "Next Song"}
    # Nobody signed in to Spotify.
    assert spotify.ask("spotify_queue", wanted, callers=True) == failed
    assert spotify.ask("spotify_queue", wanted, callers=False) != failed
    spotify.sign_in()
    for refused in (
        httpx.Response(403, json={"error": {"status": 403, "message": "Premium required"}}),
        httpx.Response(404, json={"error": {"status": 404, "reason": "NO_ACTIVE_DEVICE"}}),
        httpx.Response(429, headers={"Retry-After": "600"}),
        httpx.Response(504),
    ):
        spotify.refused = refused
        assert spotify.ask("spotify_queue", wanted, callers=True) == failed, refused
        assert spotify.ask("spotify_queue", wanted, callers=False) != failed, refused


def test_what_stops_a_request_of_callers_half_way_is_not_named(
    served: Served, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spotify = CallersMusic(served, monkeypatch, tmp_path)
    spotify.sign_in()

    def told(op: str, args: object, *, callers: bool) -> set[tuple[object, object]]:
        answers = set()
        for spotify.refused in (
            httpx.Response(429, headers={"Retry-After": "600"}),
            httpx.Response(429, json={"error": {"status": 429, "reason": "QUOTA_EXCEEDED"}}),
            httpx.Response(401),
            httpx.Response(403, json={"error": {"status": 403, "message": "Premium required"}}),
        ):
            spotify.goes_through = 1
            answers.add(spotify.ask(op, args, callers=callers))
            assert spotify.goes_through == 0
        return answers

    # The first one did go through, so this is no plain failure.
    ((ok, text),) = told("spotify_next", {"count": 3}, callers=True)
    assert ok is False
    assert f"skipped 1 of 3 tracks, then {SPOTIFY['said']['skip']['failed']}." in str(text)
    several = {"query": "A", "count": 2}
    ((_, text),) = told("spotify_queue", several, callers=False)
    assert "Queued 1 of 2" in str(text)
    assert told("spotify_queue", several, callers=True) == {
        (True, CALLERS["done"]["spotify_queue"])
    }


def test_a_testers_spotify_waits_as_spotify_asked_and_its_words_are_marked(
    served: Served, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    link = SpotifyLink("client", served.store)
    gateway = music.SpotifyGateway(served.site.computers(), served.site.root, link, served.origin)
    file = spotify_path(served.site.root / "profiles" / served.profile)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("fixture", encoding="utf-8")
    write_private(
        tmp_path / "token.json",
        json.dumps({"access_token": "a", "refresh_token": "r", "expires_at": 1e11}),
    )
    answers = [
        httpx.Response(403, json={"error": {"status": 403, "message": "Premium required"}}),
        httpx.Response(429, headers={"Retry-After": "600"}),
    ]

    def ops(*_: object) -> SpotifyOps:
        # A new one for each request, as the gateway makes them.
        client = httpx.Client(
            base_url="https://spotify.example",
            transport=httpx.MockTransport(lambda _: answers.pop(0)),
        )
        tokens = TokenStore("client", tmp_path / "token.json")
        return SpotifyOps(SpotifyApi(tokens, client), SpotifyConfig())

    monkeypatch.setattr(music, "spotify_ops", ops)
    headers = Message()
    headers["Authorization"] = f"Bearer {served.access}"

    def ask() -> dict[str, Any]:
        body = b'{"op":"spotify_now_playing","args":{}}'
        said = gateway.serve_post(headers, music.ACTION_ROUTE, lambda _: body, lambda _: "ok")
        assert said.body is not None
        return said.body

    refused, limited, held = ask(), ask(), ask()

    assert (refused["ok"], refused["origin"]) == (False, "spotify")
    assert "Premium required" in refused["text"]
    assert limited["origin"] == held["origin"] == "tool_status"
    assert "again in 10 minutes" in limited["text"]
    assert "again in 10 minutes" in held["text"]
    assert not answers  # nothing was sent while Spotify allowed nothing


def test_cli_backend_research(served: Served, monkeypatch: pytest.MonkeyPatch) -> None:
    searches: list[str] = []

    def find(_self: Searxng, query: str, *, limit: int, site: str = "") -> Searched:
        searches.append(query)
        assert (limit, site) == (3, "")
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
        serving(tmp_path, denied=frozenset({"reddit_search", "reddit_read"})) as server,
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


CASES = Path(__file__).parents[1] / "contracts/cases/model_calls.json"


def test_a_call_goes_on_as_the_shared_cases_say(served: Served) -> None:
    limits = LIMITS.model_copy(update={"reply_tokens": 1000})
    gateway = Gateway(served.site.computers(), served.usage(), served.site.chat, limits)
    for case in json.loads(CASES.read_text("utf-8")):
        sent = gateway.prepared(case["call"])
        if sent is not None:
            assert sent.pop("model") == "owner-model"
        if sent is not None and "reasoning_effort" in sent:
            sent["reasoning_effort"] = case["sent"]["reasoning_effort"]  # the model's word for it
        assert sent == case["sent"], case["why"]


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


def test_model_steps_reuse_one_chat_socket(served: Served, monkeypatch: pytest.MonkeyPatch) -> None:
    upgrades = 0
    actual = Handler.do_GET

    def count(handler: Handler) -> None:
        nonlocal upgrades
        if handler.path == CHAT:
            upgrades += 1
        actual(handler)

    monkeypatch.setattr(Handler, "do_GET", count)
    with served.computer().chat() as ws:
        assert ws.receive() == {"type": "ready", "version": 1}
        assert said(run_turn(ws, 1)) == "Hello"
        assert said(run_turn(ws, 2, stream=True)) == "Hi there"
        assert said(run_turn(ws, 3, stream=True)) == "Hi there"
        assert upgrades == 1
        assert len(served.strata.sent) == 3
        assert served.usage().usage(served.profile).five.used == 45 + 2 * (10 + 9 + 2)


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


def test_a_reply_that_could_not_start_is_counted(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = listen.Link.send

    def interrupted(link: listen.Link, kind: str, **values: object) -> None:
        if kind == "start":
            raise listen.GoneError
        send(link, kind, **values)

    monkeypatch.setattr(listen.Link, "send", interrupted)
    with served.computer().chat() as ws:
        ws.receive()
        assert run_turn(ws, 1, stream=True) == [{"type": "interrupted", "id": 1}]
    assert len(served.strata.sent) == 1
    assert served.usage().usage(served.profile).five.used > 0
    assert len(served.usage().calls(served.profile)) == 1


class _Stalled(httpx.SyncByteStream):
    """A reply that says `first`, then nothing until the server gives up on it."""

    def __init__(self, first: bytes = b"") -> None:
        self.first = first
        self.started = threading.Event()
        self.aborted = threading.Event()

    @override
    def __iter__(self) -> Generator[bytes]:
        if self.first:
            yield self.first
        self.started.set()
        if self.aborted.wait(5.0):
            raise httpx.ReadError("cancelled")

    @override
    def close(self) -> None:
        self.aborted.set()


def test_a_computer_lost_during_a_reply_ends_it_and_is_counted_once(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = _Stalled(SSE.split(b"\n\n", maxsplit=1)[0] + b"\n\n")
    monkeypatch.setattr(
        Strata,
        "__call__",
        lambda *_: httpx.Response(200, stream=reply, headers={"Content-Type": "text/event-stream"}),
    )
    ws = served.computer().chat("cancel")
    ws.receive()
    ws.send_json(generate(1, stream=True))
    assert [ws.receive()["type"] for _ in range(2)] == ["start", "delta"]
    ws.abort()
    assert reply.aborted.wait(2.0), "the model kept writing for nobody"
    assert wait_until(lambda: not served.site.chat.holds(f"{served.profile}:cli"))
    (call,) = served.usage().calls(served.profile)
    assert call["completion"] == 1  # the one piece that was said
    assert served.usage().usage(served.profile).five.used > 1  # and a guess at the question


def test_an_upgrade_given_up_dispatches_nothing_and_frees_its_place(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway_socket, "_MAX_PER_PROFILE", 1)
    asked, release, done = threading.Event(), threading.Event(), threading.Event()
    actual = Handler.do_GET

    def late(handler: Handler) -> None:
        asked.set()
        assert release.wait(timeout=3)
        try:
            actual(handler)
        finally:
            done.set()

    with monkeypatch.context() as slow:
        slow.setattr(Handler, "do_GET", late)
        with pytest.raises(TimeoutError):
            served.computer().chat(timeout_s=0.1)
        assert asked.wait(timeout=3)
        release.set()
        assert done.wait(timeout=3)
    assert not served.strata.sent
    assert not served.usage().calls(served.profile)
    with served.computer().chat() as ws:
        assert ws.receive() == {"type": "ready", "version": 1}


def test_a_socket_lost_between_turns_dispatches_nothing_and_frees_its_place(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway_socket, "_MAX_PER_PROFILE", 1)
    first = served.computer().chat()
    first.receive()
    assert said(run_turn(first, 1)) == "Hello"
    with served.computer().chat() as second:
        assert second.status == 503
    first.abort()

    def answered() -> bool:
        with served.computer().chat() as ws:
            if ws.status != 101:
                return False
            ws.receive()
            return said(run_turn(ws, 1)) == "Hello"

    assert wait_until(answered)
    assert len(served.strata.sent) == 2
    assert served.usage().usage(served.profile).five.used == 2 * 45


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


def test_chat_socket_cancels_upstream_immediately_during_prefill(tmp_path: Path) -> None:
    """In-band cancel aborts a stalled upstream stream before the first token arrives."""
    stalled = _Stalled()
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path.endswith("/models"):
            listed = {"id": "x", "status": {"value": "loaded"}}
            return httpx.Response(200, json={"data": [{**listed, "context_length": 65536}]})
        calls += 1
        if calls == 1:
            return httpx.Response(
                200, stream=stalled, headers={"Content-Type": "text/event-stream"}
            )
        return httpx.Response(200, content=SSE, headers={"Content-Type": "text/event-stream"})

    with serving(tmp_path) as s:
        s.site.chat.model = StrataModel(
            ModelConfig(base_url="http://127.0.0.1:9/v1", model="owner-model"),
            OWNER_KEY,
            transport=httpx.MockTransport(respond),
        )
        with s.computer().chat("cancel,zlib") as ws:
            assert ws.receive()["capabilities"] == ["cancel", "zlib"]
            ws.send_json(generate(1, "slow prefill", stream=True))
            assert ws.receive()["type"] == "start"
            assert stalled.started.wait(2.0)

            # Cancel while upstream has emitted ZERO tokens.
            ws.send_json({"type": "cancel", "id": 1})
            assert stalled.aborted.wait(1.0), "upstream stream was not closed on in-band cancel"
            assert ws.receive() == {"type": "interrupted", "id": 1}

            # Same socket immediately serves the next turn with zero reconnect.
            frames = run_turn(ws, 2, "next", stream=True)
            assert frames[0]["type"] == "start"
            assert frames[-1] == {"type": "done", "id": 2}


def test_the_next_call_may_come_as_soon_as_one_is_done(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = listen.Link.send

    def slowly(link: listen.Link, kind: str, **values: object) -> None:
        send(link, kind, **values)
        if kind in {"done", "result"}:  # the computer is faster than what is left to do here
            assert not threading.Event().wait(0.1)

    monkeypatch.setattr(listen.Link, "send", slowly)
    with served.computer().chat("cancel,zlib") as ws:
        ws.receive()
        for key in (1, 2, 3):
            ws.send_bytes(zlib.compress(json.dumps(generate(key, stream=True)).encode()))
            assert said(finish_turn(ws, key)) == "Hi there"
        served.strata.fail = 500
        for key in (4, 5):
            ws.send_json(generate(key, stream=True))
            assert finish_turn(ws, key)[0]["status"] == 502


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

    with contextlib.ExitStack() as opened:
        for _ in range(8):
            ws = opened.enter_context(served.computer().chat())
            assert ws.receive() == {"type": "ready", "version": 1}
        with served.computer().chat() as refused:
            assert refused.status == 503


@pytest.mark.parametrize(("send_ping", "expected"), [(False, "idle"), (True, "expired")])
def test_chat_socket_serve_timeouts(
    served: Served, monkeypatch: pytest.MonkeyPatch, *, send_ping: bool, expected: str
) -> None:
    gw = Gateway(served.site.computers(), served.usage(), served.site.chat, LIMITS)
    server_sock, client_sock = socket.socketpair()
    try:
        client = WSConnection(ConnectionType.CLIENT)
        req_lines = client.send(Request(host="127.0.0.1", target=CHAT)).decode().splitlines()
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
    with served.computer().chat() as ws:
        ws.receive()
        ws.send_bytes(zlib.compress(json.dumps(generate(1)).encode()))
        assert ws.closed().code == DROPPED
    assert not served.strata.sent

    # Zlib socket accepts a fragmented binary frame and rejects an oversized binary frame.
    with served.computer().chat("zlib") as ws:
        ws.receive()
        payload = zlib.compress(json.dumps(generate(1, "frag")).encode())
        mid = len(payload) // 2
        ws.send_bytes(payload[:mid], last=False)
        ws.send_bytes(payload[mid:])
        assert said(finish_turn(ws, 1)) == "Hello"

        ws.send_bytes(b"\x00" * (MAX_CALL_BODY + 256))
        assert ws.closed().code == DROPPED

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
        with served.computer().chat() as ws:
            ws.receive()
            assert run_turn(ws, 1, "err", stream=True)[-1] == {"type": "interrupted", "id": 1}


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


def test_no_page_is_read_in_the_server_itself(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_sandbox(engine=False)
    data = b"<html><body><article><p>High water is at noon today.</p></article></body></html>"
    monkeypatch.setattr(
        PageReader, "fetch", lambda _self, url, **_: Body(url, data, "text/html", "utf-8")
    )

    def here(*_: object) -> None:
        pytest.fail("a page was read in the server")

    monkeypatch.setattr(webpage, "_extract", here)
    with served.cli() as client:
        reply = client.post("/gateway/v1/web/read", json={"url": "https://example.org/"}).json()
    assert reply["ok"], reply
    assert "High water" in reply["text"]


def test_a_signed_link_the_client_names_is_read(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(PageReader, "read", lambda _self, url, **_: Page(url, "Report", "Herons."))
    link = (
        "https://example.org/report?sig=" + "a8f5f167f44f4964e6c998de" + "e827110c3e57b5b4f1f2a9d0"
    )
    with served.cli() as client:
        reply = client.post("/gateway/v1/web/read", json={"url": link}).json()
    assert reply["ok"], reply
