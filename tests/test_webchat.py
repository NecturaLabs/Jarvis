"""Verified Discord identities and independent browser chats."""

import json
import threading
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis.webchat.auth import AuthError, AuthStore, DiscordAuth, Identity
from jarvis.webchat.chat import ChatBusyError, ChatService
from jarvis.webchat.store import Chats

if TYPE_CHECKING:
    from pathlib import Path


def test_jarvis_sends_its_identity_and_the_actual_strata_model(tmp_path: Path) -> None:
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
    assert "local-model-actual" in prompt["content"]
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
            },
        )

    callback = "https://jarvis.example/auth/callback"
    auth = DiscordAuth("2000", "fixture", callback, store, httpx.MockTransport(discord))
    location, state = auth.begin()
    query = parse_qs(urlsplit(location).query)
    assert query["redirect_uri"] == [callback]
    assert query["scope"] == ["identify"]
    assert query["code_challenge_method"] == ["S256"]
    with pytest.raises(AuthError):
        auth.finish("code", state, "different browser")
    assert not seen
    user = auth.finish("code", state, state)
    token_request = parse_qs(seen[0].content.decode())
    assert token_request["redirect_uri"] == [callback]
    assert token_request["code_verifier"]
    assert user.name == "Tester Name"
    assert user.avatar.startswith("https://cdn.discordapp.com/avatars/1200/")
    with pytest.raises(AuthError):
        auth.finish("code", state, state)
    assert store.grant(user) is None

    store.allow(user.discord_id, permitted=True, owner=True)
    first, second = store.grant(user), store.grant(user)
    assert first
    assert second
    assert first != second
    assert store.session(first) == Identity(user.discord_id, user.name, user.avatar, True)
    store.allow(user.discord_id, permitted=False)
    assert store.session(first) is None
    assert store.session(second) is None
    assert store.grant(user) is None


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


def test_coding_uses_the_same_model_with_coding_only_shell_and_skill() -> None:
    from jarvis.webchat.worker import answer  # ruff: ignore[import-outside-top-level]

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
    answer(model, [], "Build a program.", lambda _text: None, workspace_shell=True, coding=True)
    regular, coding = payloads
    assert regular["model"] == coding["model"] == "alias"
    assert "run_command" not in str(regular["tools"])
    assert "run_command" in str(coding["tools"])
    assert "web_search" in str(coding["tools"])
    assert "coding-workspace" in str(coding["messages"])
    assert "coding-workspace" not in str(regular["messages"])
    assert "pc_power" not in str(coding["tools"])
    assert "switch_model" not in str(coding["tools"])


def test_spotify_flow_binds_to_the_signed_in_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jarvis.webchat import profile  # ruff: ignore[import-outside-top-level]

    store = AuthStore(tmp_path / "access.sqlite3")
    link = profile.SpotifyLink("fixture", store)
    first = tmp_path / "first"
    second = tmp_path / "second"
    paths: list[Path] = []
    monkeypatch.setattr(profile, "save_callback", lambda _client, path, *_args: paths.append(path))
    callback = "https://jarvis.example/spotify/callback"
    _, stolen = link.begin(callback, "session-one")
    with pytest.raises(AuthError):
        link.finish(second, callback, "session-two", browser=stolen, state=stolen, code="code")
    assert paths == []
    location, state = link.begin(callback, "session-one")
    assert parse_qs(urlsplit(location).query)["redirect_uri"] == [callback]
    link.finish(first, callback, "session-one", browser=state, state=state, code="code")
    assert paths == [profile.spotify_path(first)]
    with pytest.raises(AuthError):
        link.finish(first, callback, "session-one", browser=state, state=state, code="code")


def test_web_file_guide_names_only_the_workspace() -> None:
    from jarvis import config as cfg_mod  # ruff: ignore[import-outside-top-level]
    from jarvis.skills import values_for  # ruff: ignore[import-outside-top-level]
    from jarvis.webchat.worker import web_files  # ruff: ignore[import-outside-top-level]

    owner = cfg_mod.Config()
    web = owner.model_copy(update={"files": web_files(owner.files)})
    filled = values_for(web, part_chars=4000)
    assert filled["read_folders"] == filled["write_folders"] == "`/workspace`"
    assert filled["settings_rule"] == "Hidden files and folders are shut."
    assert "~/" not in filled["settings_rule"]
