"""Jarvis Web closed for maintenance: everyone but its owners is turned away in words."""

import stat
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import httpx
import pytest

from jarvis import config
from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis_host.cli import main
from jarvis_host.webchat import (
    gateway,
    gateway_spotify,
    gateway_voice,
    gateway_workspace,
    maintenance,
)
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.devices import DeviceStore, Tokens
from jarvis_host.webchat.run_control import queue_refusal
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.usage import UsageStore

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

WORDS = "Jarvis is temporarily under maintenance. Please try again later."


def _model() -> StrataModel:
    """Return a model whose server answers, but lists nothing."""
    empty = httpx.MockTransport(lambda _request: httpx.Response(200, json={"data": []}))
    return StrataModel(ModelConfig(base_url="http://127.0.0.1:9/v1"), "key", transport=empty)


@dataclass(frozen=True)
class Person:
    profile: str
    cookie: str
    computer: Tokens


@dataclass(frozen=True)
class Running:
    root: Path
    site: Site
    owner: Person
    tester: Person

    def page(self, person: Person | None = None) -> httpx.Client:
        cookie = {"Cookie": f"{SESSION_COOKIE}={person.cookie}"} if person else {}
        return self._client({"Origin": self.site.origin, **cookie})

    def computer(self, person: Person) -> httpx.Client:
        return self._client({"Authorization": f"Bearer {person.computer.access}"})

    def _client(self, headers: dict[str, str]) -> httpx.Client:
        return httpx.Client(base_url=self.site.origin, trust_env=False, headers=headers)


def _person(site: Site, store: AuthStore, identity: Identity) -> Person:
    cookie = store.grant(identity) or ""
    user = store.session(cookie)
    assert user is not None
    site.terms().accept(user.profile, TERMS_VERSION)
    devices = site.computers()
    device, code = devices.start("laptop", "Linux", "0.1.0")
    assert devices.decide(code, "session", user.profile, allow=True)
    tokens = devices.poll(device)
    assert isinstance(tokens, Tokens)
    return Person(user.profile, cookie, tokens)


@pytest.fixture
def running(tmp_path: Path) -> Generator[Running]:
    with _running(tmp_path) as site:
        yield site


@contextmanager
def _running(root: Path) -> Generator[Running]:
    store = AuthStore(root / "access.sqlite3")
    store.allow_discord("1000", permitted=True, owner=True)
    store.allow_discord("1300", permitted=True)
    limits = config.TestersConfig()
    site = Site(
        "",
        root,
        ChatService(_model()),
        devices=DeviceStore(root / "devices.sqlite3"),
        testers=limits,
        usage=UsageStore(root / "usage.sqlite3", limits, store.is_owner),
    )
    people = [
        _person(site, store, Identity(account, name, email=f"{name}@example.com"))
        for account, name in (("1000", "owner"), ("1300", "tester"))
    ]
    with Server(0, site) as srv:
        origin = f"http://127.0.0.1:{srv.server_address[1]}"
        auth = DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store)
        srv.site = replace(site, origin=origin, auth=auth)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield Running(root, srv.site, *people)
        finally:
            srv.shutdown()
            thread.join(timeout=5)


def test_everyone_but_the_owner_is_turned_away_until_it_ends(running: Running) -> None:
    with running.page(running.tester) as tester, running.page(running.owner) as owner:
        assert tester.get("/api/me?init=1").json()["status"]["maintenance"] is False
        assert maintenance.switch(running.root, closed=True)
        for asked in (
            tester.get("/api/me?init=1"),
            tester.get("/api/usage?status=1"),
            tester.get("/api/chats"),
            tester.post("/api/send", json={"message": "hi"}),
            tester.post("/api/transcribe", content=b"RIFF"),
            tester.get("/api/listen"),
        ):
            assert (asked.status_code, asked.json()) == (503, {"error": WORDS})
        mine = owner.get("/api/me?init=1").json()
        assert (mine["owner"], mine["status"]["maintenance"]) == (True, True)
        assert owner.get("/api/chats").status_code == 200

        assert maintenance.switch(running.root, closed=False)
        assert tester.get("/api/me").status_code == 200
        assert tester.get("/api/chats").status_code == 200


def test_a_visitor_still_reaches_the_sign_in_page_and_reads_why(running: Running) -> None:
    maintenance.switch(running.root, closed=True)
    with running.page() as visitor:
        assert visitor.get("/").status_code == 200
        assert visitor.get("/api/status").json()["maintenance"] is True
        me = visitor.get("/api/me?init=1").json()
        assert (me["subject"], me["status"]["maintenance"]) == (None, True)


def test_a_testers_terminal_client_is_told_and_stays_signed_in(running: Running) -> None:
    maintenance.switch(running.root, closed=True)
    with running.computer(running.tester) as client:
        gets = {gateway.MODELS, gateway.USAGE} | gateway_workspace.GET_ROUTES
        gets |= gateway_spotify.GET_ROUTES | gateway_voice.GET_ROUTES
        posts = {gateway.COMPLETIONS} | gateway_spotify.POST_ROUTES
        for asked in (
            *(client.get(route) for route in sorted(gets)),
            *(client.post(route, json={}) for route in sorted(posts)),
        ):
            assert asked.status_code == 503
            assert asked.json()["error"] == {"message": WORDS, "type": "maintenance"}
        renewal = {"grant_type": "refresh_token", "refresh_token": running.tester.computer.refresh}
        refused = client.post("/device/token", json=renewal)
        assert refused.json() == {"error": "access_denied", "error_description": WORDS}
        maintenance.switch(running.root, closed=False)
        assert client.post("/device/token", json=renewal).json()["access_token"]
    maintenance.switch(running.root, closed=True)
    with running.computer(running.owner) as client:
        assert client.get("/gateway/v1/models").status_code == 200


def test_a_message_waiting_in_line_is_not_started(running: Running) -> None:
    def refusal(person: Person, *, owner: bool = False) -> str:
        store = running.site.auth_store
        assert store is not None
        (session,) = (browser.key for browser in store.browsers(person.profile))
        return queue_refusal(running.site, person.profile, session, owner)

    assert not refusal(running.tester)
    maintenance.switch(running.root, closed=True)
    assert refusal(running.tester) == WORDS
    assert not refusal(running.owner, owner=True)


def test_the_local_preview_has_no_one_to_turn_away(tmp_path: Path) -> None:
    site = Site("", tmp_path, ChatService(_model()))
    maintenance.switch(tmp_path, closed=True)
    assert not maintenance.turns_away(site, "local")


def test_the_command_switches_it_and_says_which_it_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def said(*words: str) -> str:
        assert main(["webchat", "maintenance", "--state-dir", str(tmp_path), *words]) == 0
        return capsys.readouterr().out.strip()

    AuthStore(tmp_path / "access.sqlite3").allow_discord("1000", permitted=True, owner=True)
    closed, opened = "Jarvis Web is under maintenance: only owners get in.", "Jarvis Web is open."
    assert said() == opened
    assert said("on") == said("on") == said() == closed
    assert stat.S_IMODE((tmp_path / maintenance.FILE).stat().st_mode) == 0o600
    assert said("off") == said("off") == opened


def test_the_command_refuses_a_folder_that_is_not_the_sites(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["webchat", "maintenance", "--state-dir", str(tmp_path), "on"]) == 2
    assert "is not Jarvis Web's state" in capsys.readouterr().err
    assert not any(tmp_path.iterdir())


def test_a_site_is_open_only_where_there_is_no_mark(tmp_path: Path) -> None:
    mark = tmp_path / maintenance.FILE
    assert not maintenance.on(tmp_path)
    for target in ("gone/else", maintenance.FILE):
        mark.symlink_to(target)  # it leads nowhere, or to itself
        assert maintenance.on(tmp_path)
        assert maintenance.switch(tmp_path, closed=False)
        assert not mark.is_symlink()
    (tmp_path / "file").touch()
    assert maintenance.on(tmp_path / "file")  # it cannot be looked for
