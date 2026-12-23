"""Verified Discord identities and independent browser chats."""

import base64
import contextlib
import hashlib
import io
import json
import threading
import time
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis_host.media import watch
from jarvis_host.webchat import worker as worker_module
from jarvis_host.webchat.auth import AuthError, AuthStore, DiscordAuth, GoogleAuth, Identity
from jarvis_host.webchat.chat import ChatBusyError, ChatService
from jarvis_host.webchat.store import Chats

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


def test_jarvis_sends_its_identity_and_never_the_served_model(tmp_path: Path) -> None:
    messages: list[dict[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "local-model-actual"}]})
        payload = json.loads(request.content)
        messages.extend(payload["messages"])
        piece = {"choices": [{"delta": {"content": "Jarvis."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )
    chats = Chats(tmp_path / "profile" / "chat.sqlite3")
    chats.add("first", "Identity", "What is your product?", "I am the underlying model.", 1)
    ChatService(model).reply(
        chats, "first", "What is your name?", lambda: False, lambda *_a, **_k: None
    )
    prompt = messages[0]
    assert prompt["role"] == "system"
    assert prompt["content"].startswith("You are Jarvis. ")
    assert "local-model-actual" not in prompt["content"]  # Diagnostics names no model
    assert "previous replies" in prompt["content"]


def test_discord_grants_only_verified_approved_accounts(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    seen: list[httpx.Request] = []

    def discord(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "test-access"})
        assert request.headers["Authorization"] == "Bearer test-access"
        return httpx.Response(
            200,
            json={
                "id": "1200",
                "global_name": "Tester Name",
                "username": "tester",
                "avatar": "a" * 32,
                "email": "Tester@example.com",
                "verified": True,
            },
        )

    callback = "https://jarvis.example/auth/callback"
    auth = DiscordAuth("2000", "fixture", callback, store, httpx.MockTransport(discord))
    location, state = auth.begin()
    query = parse_qs(urlsplit(location).query)
    assert query["redirect_uri"] == [callback]
    assert query["scope"] == ["identify email"]
    assert query["code_challenge_method"] == ["S256"]
    with pytest.raises(AuthError):
        auth.finish("code", state, "different browser")
    assert not seen
    user, linking = auth.finish("code", state, state)
    assert not linking
    token_request = parse_qs(seen[0].content.decode())
    assert token_request["redirect_uri"] == [callback]
    assert token_request["code_verifier"]
    assert user.name == "Tester Name"
    assert user.avatar.startswith("https://cdn.discordapp.com/avatars/1200/")
    with pytest.raises(AuthError):
        auth.finish("code", state, state)
    assert store.grant(user) is None

    store.allow_discord(user.principal, permitted=True, owner=True)
    first, second = store.grant(user), store.grant(user)
    assert first
    assert second
    assert first != second
    session = store.session(first)
    assert session is not None
    assert (session.principal, session.name, session.avatar, session.owner, session.profile) == (
        user.principal,
        user.name,
        user.avatar,
        True,
        user.profile,
    )
    store.allow_discord(user.principal, permitted=False)
    assert store.session(first) is None
    assert store.session(second) is None
    assert store.grant(user) is None


def test_reapproval_does_not_transfer_profile_to_reassigned_email(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    address = "tester@example.com"
    original = Identity("1200", "First tester", email=address)
    replacement = Identity("1201", "Second tester", email=address)
    store.allow(address, permitted=True)
    assert store.grant(original) is not None
    store.allow(address, permitted=False)
    store.allow(address, permitted=True)
    assert store.grant(replacement) is None
    assert store.grant(original) is not None


def test_google_email_approval_also_admits_discord_with_matching_email(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    email = "tester@example.com"
    discord = Identity("1200", "Discord user", email=email)
    google = Identity("google:" + "a" * 64, "Google user", email=email)
    assert store.grant(discord) is None
    store.allow(email, permitted=True, owner=True)
    discord_cookie = store.grant(discord)
    google_cookie = store.grant(google)
    assert discord_cookie is not None
    assert google_cookie is not None
    verified_discord, verified_google = store.session(discord_cookie), store.session(google_cookie)
    assert verified_discord is not None
    assert verified_google is not None
    assert verified_discord.profile != verified_google.profile
    assert verified_google.owner
    assert not verified_discord.owner


def test_approved_discord_id_updates_its_cross_sign_in_email(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    old = Identity("1200", "Discord user", email="old@example.com")
    google = Identity("google:" + "a" * 64, "Google user", email=old.email)
    new = replace(old, email="new@example.com")
    store.allow_discord(old.principal, permitted=True)
    assert store.grant(old) is not None
    old_google_cookie = store.grant(google)
    assert old_google_cookie is not None

    discord_cookie = store.grant(new)
    assert discord_cookie is not None
    user = store.session(discord_cookie)
    assert user is not None
    assert user.profile == old.profile
    assert store.session(old_google_cookie) is None
    assert store.grant(google) is None
    assert store.grant(replace(google, principal="google:" + "b" * 64, email=new.email)) is not None


def test_link_cannot_take_an_account_from_another_profile(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    first = Identity("1200", "First tester", email="first@example.com")
    second = Identity("1201", "Second tester", email="second@example.com")
    google = Identity("google:" + "a" * 64, "Google user", email="google@example.com")
    store.allow_discord(first.principal, permitted=True)
    store.allow_discord(second.principal, permitted=True)
    first_cookie = store.grant(first)
    second_cookie = store.grant(second)
    assert first_cookie is not None
    assert second_cookie is not None
    assert store.link(hashlib.sha256(first_cookie.encode()).hexdigest(), google)
    assert not store.link(hashlib.sha256(second_cookie.encode()).hexdigest(), google)
    google_cookie = store.grant(google)
    assert google_cookie is not None
    user = store.session(google_cookie)
    assert user is not None
    assert user.profile == first.profile


@pytest.mark.parametrize(
    ("claim", "value"),
    [
        ("iss", "https://other.example"),
        ("aud", "different.apps.googleusercontent.com"),
        ("azp", "different.apps.googleusercontent.com"),
        ("exp", 0),
        ("nonce", "from another request"),
        ("sub", ""),
        ("hd", None),
        ("email_verified", False),
        ("email_verified", "true"),
    ],
)
def test_google_does_not_accept_mismatched_identity_claims(
    tmp_path: Path, claim: str, value: object
) -> None:
    claims: dict[str, object] = {
        "iss": "https://accounts.google.com",
        "aud": "fixture.apps.googleusercontent.com",
        "exp": int(time.time()) + 600,
        "sub": "1234",
        "email": "tester@example.com",
        "email_verified": True,
        "hd": "example.com",
    }

    def token(_: httpx.Request) -> httpx.Response:
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return httpx.Response(200, json={"id_token": f"header.{payload}.signature"})

    google = GoogleAuth(
        str(claims["aud"]),
        "fixture",
        "https://chat.example/auth/google/callback",
        AuthStore(tmp_path / "access.sqlite3"),
        httpx.MockTransport(token),
    )
    location, state = google.begin()
    claims["nonce"] = parse_qs(urlsplit(location).query)["nonce"][0]
    claims[claim] = value
    with pytest.raises(AuthError):
        google.finish("code", state, state)


def test_chat_data_and_active_requests_are_bound_to_the_profile(tmp_path: Path) -> None:
    nova, ari = Identity("1", "Nova"), Identity("2", "Ari")
    first = Chats(tmp_path / nova.profile / "chat.sqlite3")
    second = Chats(tmp_path / ari.profile / "chat.sqlite3")
    first.add("key", "Hello", "Hello", "Hi", 0)
    assert second.get("key") is None
    assert second.recent() == []
    assert first.get("key") is not None

    service = ChatService(StrataModel(ModelConfig(), "fixture"), slots=2)
    nova_stop, ari_stop = threading.Event(), threading.Event()
    with service.claim(nova.profile, "key", nova_stop):
        with service.claim(ari.profile, "key", ari_stop):
            service.stop(ari.profile, "key")
            assert ari_stop.is_set()
            assert not nova_stop.is_set()
        with (
            pytest.raises(ChatBusyError),
            service.claim(nova.profile, "another", threading.Event()),
        ):
            pytest.fail("The same profile got two simultaneous replies.")


def test_coding_uses_the_same_model_with_workspace_shell_available_in_both_modes() -> None:
    from jarvis_host.webchat.worker import answer  # ruff: ignore[import-outside-top-level]

    payloads: list[dict[str, object]] = []

    def model_reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        payloads.append(json.loads(request.content))
        piece = {"choices": [{"delta": {"content": "Ready."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(model_reply),
    )
    answer(model, [], "Explain this idea.", lambda _text: None, workspace_shell=True)
    answer(model, [], "Build a program.", lambda _text: None, workspace_shell=True, mode="coding")
    regular, coding = payloads
    assert regular["model"] == coding["model"] == "alias"
    assert "run_command" in str(regular["tools"])
    assert "run_command" in str(coding["tools"])
    assert "web_search" in str(coding["tools"])
    assert "coding-workspace" in str(coding["messages"])
    assert "coding-workspace" in str(regular["messages"])
    assert "  - read_skill rea:" in str(coding["messages"])
    assert "  - read_skill rea:" in str(regular["messages"])
    assert "pc_power" not in str(coding["tools"])
    assert regular["tools"] == coding["tools"]
    assert "switch_model" not in str(regular["tools"])


def test_spotify_flow_binds_to_the_signed_in_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jarvis_host.webchat import profile  # ruff: ignore[import-outside-top-level]

    store = AuthStore(tmp_path / "access.sqlite3")
    link = profile.SpotifyLink("fixture", store)
    first = tmp_path / "first"
    second = tmp_path / "second"
    paths: list[Path] = []
    monkeypatch.setattr(
        profile, "save_callback", lambda _tools, _client, path, **_: paths.append(path)
    )
    callback = "https://jarvis.example/spotify/callback"
    finish = partial(link.finish, may_link=lambda _profile: True)
    _, stolen = link.begin(first, callback, "session-one")
    with pytest.raises(AuthError):
        finish(second, callback, "session-two", browser=stolen, state=stolen, code="code")
    assert paths == []
    _, wrong_profile = link.begin(first, callback, "session-one")
    with pytest.raises(AuthError):
        finish(
            second, callback, "session-one", browser=wrong_profile, state=wrong_profile, code="code"
        )
    assert paths == []
    location, state = link.begin(first, callback, "session-one")
    assert parse_qs(urlsplit(location).query)["redirect_uri"] == [callback]
    finish(first, callback, "session-one", browser=state, state=state, code="code")
    assert paths == [profile.spotify_path(first)]
    with pytest.raises(AuthError):
        finish(first, callback, "session-one", browser=state, state=state, code="code")


def test_the_worker_distinguishes_the_browser_audience_without_changing_tools() -> None:
    from jarvis_host.webchat.worker import answer  # ruff: ignore[import-outside-top-level]

    payloads: list[dict[str, object]] = []

    def model_reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "fixture-model"}]})
        payloads.append(json.loads(request.content))
        piece = {"choices": [{"delta": {"content": "Hi."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(model_reply),
    )
    for owner in (False, True):
        answer(model, [], "Who am I?", lambda _text: None, web_owner=owner)
    tester, operator = payloads
    assert tester["tools"] == operator["tools"]
    assert "Do not treat the person chatting as the Jarvis operator" in str(tester["messages"])
    assert "The user types to you in a browser chat" in str(tester["messages"])
    assert "Distinguish that workspace from the computer" in str(tester["messages"])
    assert "The person chatting is the Jarvis operator" in str(operator["messages"])
    assert "The user types to you in a browser chat" in str(operator["messages"])


def test_web_file_guide_names_only_the_workspace() -> None:
    from jarvis import config as cfg_mod  # ruff: ignore[import-outside-top-level]
    from jarvis_host.skills import values_for  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.webconfig import web_files  # ruff: ignore[import-outside-top-level]

    owner = cfg_mod.Config()
    web = owner.model_copy(update={"files": web_files(owner.files)})
    filled = values_for(web, part_chars=4000)
    assert filled["read_folders"] == filled["write_folders"] == "`/workspace`"
    assert filled["settings_rule"] == "Hidden files and folders are shut."
    assert "~/" not in filled["settings_rule"]


def test_worker_offers_isolated_headless_browser_and_closes_on_turn_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from jarvis_host import app as app_mod  # ruff: ignore[import-outside-top-level]
    from jarvis_host.web.browser import Browser  # ruff: ignore[import-outside-top-level]
    from jarvis_host.web.ops import Found  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.worker import answer  # ruff: ignore[import-outside-top-level]

    fake_ab = tmp_path / "agent-browser"
    fake_ab.write_text("binary")
    monkeypatch.setattr(
        app_mod.shutil, "which", lambda name: str(fake_ab) if name == "agent-browser" else None
    )

    closed: list[bool] = []
    real_close = Browser.close

    def track_close(self: Browser) -> None:
        closed.append(True)
        real_close(self)

    monkeypatch.setattr(Browser, "close", track_close)

    seen_tools: list[str] = []

    def model_reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "fixture-model"}]})
        body = json.loads(request.content)
        seen_tools.extend(tool["function"]["name"] for tool in body.get("tools", []))
        piece = {"choices": [{"delta": {"content": "Ready."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(model_reply),
    )
    found = Found()
    found.urls.append("https://example.com/article")
    answer(model, [], "Hello", lambda _text: None, found=found)

    assert {"browser_open", "browser_screenshot"} <= set(seen_tools)
    assert "browser_act" in seen_tools
    assert "browser_preview" in seen_tools
    assert closed, "browser session must be closed deterministically at turn end"
    assert "https://example.com/article" in found.urls

    coding_tools: list[str] = []
    seen_tools.clear()
    answer(model, [], "Build a page", lambda _text: None, found=found, mode="coding")
    coding_tools.extend(seen_tools)
    assert {"browser_open", "browser_preview", "browser_act", "browser_screenshot"} <= set(
        coding_tools
    )


def test_worker_prompt_and_tool_surface_are_container_scoped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from jarvis_host.webchat import webconfig, worker  # ruff: ignore[import-outside-top-level]

    ws = tmp_path / "workspace"
    ws.mkdir(mode=0o700)
    monkeypatch.setattr(
        webconfig,
        "web_files",
        lambda owner: owner.model_copy(
            update={
                "workspace": str(ws),
                "read_roots": [str(ws)],
                "write_roots": [str(ws)],
                "hidden_allow": [],
            }
        ),
    )

    payloads: list[dict[str, object]] = []

    def model_reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "fixture-model"}]})
        payloads.append(json.loads(request.content))
        piece = {"choices": [{"delta": {"content": "Ready."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(model_reply),
    )
    worker.answer(model, [], "Hi", lambda _text: None)
    worker.answer(model, [], "Build", lambda _text: None, workspace_shell=True, mode="coding")
    normal, coding = payloads
    tools_list = cast("list[dict[str, dict[str, object]]]", normal["tools"])
    normal_tools = {str(t["function"]["name"]) for t in tools_list}
    assert {"about_jarvis", "set_owner_details", "remember", "set_persona"} <= normal_tools
    assert not ({"os_skill", "read_jarvis_file", "forget_conversation"} & normal_tools)
    normal_system = cast("list[dict[str, str]]", normal["messages"])[0]["content"]
    assert "You run on the Jarvis server" in normal_system
    assert "an isolated browser chat profile" in normal_system
    assert "pc: How to answer questions about this PC" not in normal_system
    assert "os_skill" not in normal_system
    assert "read_jarvis_file" not in normal_system
    list_dir = next(t for t in tools_list if t["function"]["name"] == "list_dir")
    assert "(never ~/)" in str(list_dir)
    coding_system = cast("list[dict[str, str]]", coding["messages"])[0]["content"]
    assert "Before finalizing, run the project's check" in coding_system


def test_the_worker_marks_no_pinned_prefix_so_idle_chats_can_be_evicted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from jarvis_host.webchat import worker  # ruff: ignore[import-outside-top-level]

    used: list[StrataModel] = []

    def fake_answer(model: StrataModel, *_args: object, **_kwargs: object) -> str:
        used.append(model)
        return "hello"

    request: dict[str, object] = {"model": ModelConfig().model_dump(mode="json"), "key": "k"}
    request |= {"history": [], "words": "hi", "shell": False}
    monkeypatch.setattr(worker, "answer", fake_answer)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(request)))

    monkeypatch.setattr(watch, "RELAY", None)  # main sets it for its process
    monkeypatch.setattr(worker, "shut_web", lambda _why: None)  # and shuts it for its commands
    worker.main()

    assert [model.pin_prefix for model in used] == [False]
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"done": "hello"}


def _linked_tester(store: AuthStore) -> tuple[Identity, Identity, str, str]:
    """A tester approved by Discord ID and Google email, the two sign-ins linked."""
    discord = Identity("1200", "Discord name", "https://cdn.example/d.png", email="d@example.com")
    google = Identity(
        "google:" + "a" * 64, "Google name", "https://lh3.example/g", email="g@example.com"
    )
    store.allow_discord(discord.principal, permitted=True)
    discord_cookie = store.grant(discord)
    assert discord_cookie is not None
    assert store.link(hashlib.sha256(discord_cookie.encode()).hexdigest(), google)
    store.approve_entry("google", google.email)
    google_cookie = store.grant(google)
    assert google_cookie is not None
    return discord, google, discord_cookie, google_cookie


def test_whitelist_lists_a_person_with_linked_sign_ins_once(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    _linked_tester(store)
    store.approve_entry("google", "pending@example.com")
    store.allow_discord("3300", permitted=True)

    entries = store.list_access()
    assert len(entries) == 3
    (person,) = [e for e in entries if e["active"]]
    assert person["label"] == "Google name"
    assert person["avatar"] == "https://lh3.example/g"
    assert person["linked_providers"] == ["discord", "google"]
    approvals = person["approvals"]
    assert isinstance(approvals, list)
    assert [a["provider"] for a in approvals] == ["google", "discord"]
    assert approvals[1]["id"] == "1200"
    assert approvals[0]["id"] == hashlib.sha256(b"g@example.com").hexdigest()
    assert (person["provider"], person["id"]) == ("google", approvals[0]["id"])


def test_whitelist_merges_separate_profiles_that_share_one_email(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    email = "tester@example.com"
    store.allow(email, permitted=True)
    store.allow_discord("1200", permitted=True)
    assert store.grant(Identity("1200", "Discord user", email=email)) is not None
    assert store.grant(Identity("google:" + "a" * 64, "Google user", email=email)) is not None

    (person,) = store.list_access()
    assert person["linked_providers"] == ["discord", "google"]
    assert len(person["approvals"]) == 2  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("by", ["google", "discord"])
def test_revoking_a_person_removes_every_approval_and_sign_in(tmp_path: Path, by: str) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    discord, google, discord_cookie, google_cookie = _linked_tester(store)
    other = Identity("3300", "Other", email="o@example.com")
    store.allow_discord(other.principal, permitted=True)
    other_cookie = store.grant(other)
    assert other_cookie is not None

    target = "G@example.com" if by == "google" else discord.principal
    stopped = store.revoke_entry(by, target)

    assert stopped == [discord.profile]
    assert store.session(discord_cookie) is None
    assert store.session(google_cookie) is None
    assert store.grant(discord) is None
    assert store.grant(google) is None
    assert store.session(other_cookie) is not None
    assert [e["id"] for e in store.list_access()] == [other.principal]


def test_revoking_a_person_keeps_owners_and_the_caller(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    discord, _google, discord_cookie, _ = _linked_tester(store)
    with pytest.raises(PermissionError):
        store.revoke_entry("google", "g@example.com", caller_profile=discord.profile)
    store.allow_discord("1200", permitted=True, owner=True)
    with pytest.raises(PermissionError):
        store.revoke_entry("google", "g@example.com")
    with pytest.raises(LookupError):
        store.revoke_entry("discord", "999")
    assert store.session(discord_cookie) is not None


def test_revoking_a_person_ends_a_linked_sign_in_that_was_never_approved(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    discord = Identity("1200", "Discord name", email="d@example.com")
    google = Identity("google:" + "a" * 64, "Google name", email="g@example.com")
    store.allow_discord(discord.principal, permitted=True)
    discord_cookie = store.grant(discord)
    assert discord_cookie is not None
    assert store.link(hashlib.sha256(discord_cookie.encode()).hexdigest(), google)
    google_cookie = store.grant(google)
    assert google_cookie is not None
    (person,) = store.list_access()
    assert person["linked_providers"] == ["discord", "google"]

    store.revoke_entry("discord", discord.principal)

    assert store.session(google_cookie) is None
    assert store.grant(google) is None
    assert store.list_access() == []


def test_a_discord_email_change_onto_an_approved_email_joins_that_person(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    discord = Identity("1200", "Discord name", email="old@example.com")
    store.allow_discord(discord.principal, permitted=True)
    assert store.grant(discord) is not None
    store.approve_entry("google", "shared@example.com")
    google = Identity("google:" + "a" * 64, "Google name", email="shared@example.com")
    assert store.grant(google) is not None
    assert len(store.list_access()) == 2

    assert store.grant(replace(discord, email="shared@example.com")) is not None

    (person,) = store.list_access()
    assert len(person["approvals"]) == 2  # ty: ignore[invalid-argument-type]
    store.revoke_entry("discord", discord.principal)
    assert store.grant(google) is None
    assert store.list_access() == []


def test_saved_chat_shows_one_verification_without_changing_history(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "profile" / "chat.sqlite3")
    note = "**Verification** A command failed or stopped. See Steps for details."
    chats.add("a", "Check", note, f"{note}\n\nCheck exited 1.\n\n{note}", 1)
    shown = chats.get("a", with_images=True)
    assert shown is not None
    assert shown[1][0]["content"] == note
    assert str(shown[1][1]["content"]).count(note) == 1
    model = chats.get("a", with_memory=True)
    assert model is not None
    assert model[1][1]["content"] == "Check exited 1."
