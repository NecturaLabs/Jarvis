"""Verified Discord identities and independent browser chats."""

import hashlib
import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from front_server import Server
from web_accounts import Accounts, Identity
from web_site import SESSION_COOKIE, TERMS_VERSION, DiscordAuth, Site
from webchat_answer import answer

from jarvis.config import FilesConfig, ModelConfig
from jarvis.model import StrataModel
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.store import Chats

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


NOBODY = httpx.MockTransport(lambda _: httpx.Response(200, json={"data": []}))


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


def test_reapproval_does_not_transfer_profile_to_reassigned_email(tmp_path: Path) -> None:
    store = Accounts(tmp_path / "access.sqlite3")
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
    store = Accounts(tmp_path / "access.sqlite3")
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
    store = Accounts(tmp_path / "access.sqlite3")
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
    store = Accounts(tmp_path / "access.sqlite3")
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


def test_the_prompt_and_the_tools_are_those_of_the_sandbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import web_turn  # ruff: ignore[import-outside-top-level]

    ws = tmp_path / "workspace"
    ws.mkdir(mode=0o700)
    monkeypatch.setattr(
        web_turn,
        "web_files",
        lambda: FilesConfig().model_copy(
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
    answer(model, [], "Hi")
    (normal,) = payloads
    tools_list = cast("list[dict[str, dict[str, object]]]", normal["tools"])
    normal_tools = {str(t["function"]["name"]) for t in tools_list}
    assert {"about_jarvis", "set_owner_details", "keep_instruction", "set_persona"} <= normal_tools
    assert not ({"os_skill", "read_jarvis_file", "forget_conversation"} & normal_tools)
    normal_system = cast("list[dict[str, str]]", normal["messages"])[0]["content"]
    assert "You run on the Jarvis server" in normal_system
    assert "an isolated browser chat profile" in normal_system
    assert "pc: How to answer questions about this PC" not in normal_system
    assert "os_skill" not in normal_system
    assert "read_jarvis_file" not in normal_system
    assert "Before finalizing, run the project's check" in normal_system


@dataclass
class _Whitelist:
    """The owner's page of who may use the site. The owner is not among those it lists here."""

    page: httpx.Client

    def people(self) -> list[dict[str, Any]]:
        entries = self.page.get("/api/access").json()["entries"]
        return [entry for entry in entries if entry["label"] != "The owner"]

    def revoke(self, provider: str, account: str) -> int:
        body = {"provider": provider, "id": account}
        return self.page.post("/api/access/revoke", json=body).status_code


@pytest.fixture
def owned(tmp_path: Path) -> Iterator[tuple[Accounts, _Whitelist]]:
    store = Accounts(tmp_path / "access.sqlite3")
    owner = Identity("9000", "The owner", email="owner@example.com")
    store.allow_discord(owner.principal, permitted=True, owner=True)
    cookie = f"{SESSION_COOKIE}={store.grant(owner)}"
    model = StrataModel(ModelConfig(base_url="http://127.0.0.1:9/v1"), "k", transport=NOBODY)
    auth = DiscordAuth("2000", "fixture", "http://127.0.0.1/auth/callback", store)
    site = Site("", tmp_path, ChatService(model), auth=auth)
    site.terms().accept(owner.profile, TERMS_VERSION)
    with Server(0, site) as server:
        server.site = replace(site, origin=server.origin)
        server.start()
        headers = {"Origin": server.origin, "Cookie": cookie}
        with httpx.Client(base_url=server.origin, headers=headers, trust_env=False) as page:
            yield store, _Whitelist(page)


def _linked_tester(store: Accounts) -> tuple[Identity, Identity, str, str]:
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


def test_whitelist_lists_a_person_with_linked_sign_ins_once(
    owned: tuple[Accounts, _Whitelist],
) -> None:
    store, whitelist = owned
    _linked_tester(store)
    store.approve_entry("google", "pending@example.com")
    store.allow_discord("3300", permitted=True)

    entries = whitelist.people()
    assert len(entries) == 3
    (person,) = [e for e in entries if e["active"]]
    assert person["label"] == "Google name"
    assert person["avatar"] == "https://lh3.example/g"
    assert person["linked_providers"] == ["discord", "google"]
    approvals = person["approvals"]
    assert [a["provider"] for a in approvals] == ["google", "discord"]
    assert approvals[1]["id"] == "1200"
    assert approvals[0]["id"] == hashlib.sha256(b"g@example.com").hexdigest()
    assert (person["provider"], person["id"]) == ("google", approvals[0]["id"])


def test_whitelist_merges_separate_profiles_that_share_one_email(
    owned: tuple[Accounts, _Whitelist],
) -> None:
    store, whitelist = owned
    email = "tester@example.com"
    store.allow(email, permitted=True)
    store.allow_discord("1200", permitted=True)
    assert store.grant(Identity("1200", "Discord user", email=email)) is not None
    assert store.grant(Identity("google:" + "a" * 64, "Google user", email=email)) is not None

    (person,) = whitelist.people()
    assert person["linked_providers"] == ["discord", "google"]
    assert len(person["approvals"]) == 2


@pytest.mark.parametrize("by", ["google", "discord"])
def test_revoking_a_person_removes_every_approval_and_sign_in(
    owned: tuple[Accounts, _Whitelist], by: str
) -> None:
    store, whitelist = owned
    discord, google, discord_cookie, google_cookie = _linked_tester(store)
    other = Identity("3300", "Other", email="o@example.com")
    store.allow_discord(other.principal, permitted=True)
    other_cookie = store.grant(other)
    assert other_cookie is not None

    target = "G@example.com" if by == "google" else discord.principal
    assert whitelist.revoke(by, target) == 200
    assert store.session(discord_cookie) is None
    assert store.session(google_cookie) is None
    assert store.grant(discord) is None
    assert store.grant(google) is None
    assert store.session(other_cookie) is not None
    assert [e["id"] for e in whitelist.people()] == [other.principal]


def test_revoking_a_person_keeps_owners_and_the_caller(owned: tuple[Accounts, _Whitelist]) -> None:
    store, whitelist = owned
    _, _, discord_cookie, _ = _linked_tester(store)
    assert whitelist.revoke("discord", "9000") == 400  # whoever asks is an owner
    store.allow_discord("1200", permitted=True, owner=True)
    assert whitelist.revoke("google", "g@example.com") == 400
    assert whitelist.revoke("discord", "999") == 404
    assert store.session(discord_cookie) is not None


def test_revoking_a_person_ends_a_linked_sign_in_that_was_never_approved(
    owned: tuple[Accounts, _Whitelist],
) -> None:
    store, whitelist = owned
    discord = Identity("1200", "Discord name", email="d@example.com")
    google = Identity("google:" + "a" * 64, "Google name", email="g@example.com")
    store.allow_discord(discord.principal, permitted=True)
    discord_cookie = store.grant(discord)
    assert discord_cookie is not None
    assert store.link(hashlib.sha256(discord_cookie.encode()).hexdigest(), google)
    google_cookie = store.grant(google)
    assert google_cookie is not None
    (person,) = whitelist.people()
    assert person["linked_providers"] == ["discord", "google"]

    assert whitelist.revoke("discord", discord.principal) == 200

    assert store.session(google_cookie) is None
    assert store.grant(google) is None
    assert whitelist.people() == []


def test_a_discord_email_change_onto_an_approved_email_joins_that_person(
    owned: tuple[Accounts, _Whitelist],
) -> None:
    store, whitelist = owned
    discord = Identity("1200", "Discord name", email="old@example.com")
    store.allow_discord(discord.principal, permitted=True)
    assert store.grant(discord) is not None
    store.approve_entry("google", "shared@example.com")
    google = Identity("google:" + "a" * 64, "Google name", email="shared@example.com")
    assert store.grant(google) is not None
    assert len(whitelist.people()) == 2

    assert store.grant(replace(discord, email="shared@example.com")) is not None

    (person,) = whitelist.people()
    assert len(person["approvals"]) == 2
    assert whitelist.revoke("discord", discord.principal) == 200
    assert store.grant(google) is None
    assert whitelist.people() == []


def test_saved_chat_shows_one_verification_without_changing_history(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "profile" / "chat.sqlite3")
    note = "**Verification** A command failed or stopped. See Steps for details."
    chats.add("a", "Check", note, f"{note}\n\nCheck exited 1.\n\n{note}", 1)
    shown = chats.get("a", with_steps=True)
    assert shown is not None
    assert shown[1][0]["content"] == note
    assert str(shown[1][1]["content"]).count(note) == 1
    model = chats.get("a", with_memory=True)
    assert model is not None
    assert model[1][1]["content"] == "Check exited 1."
