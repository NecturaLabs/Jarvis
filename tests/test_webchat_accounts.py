"""Each account's Usage page and the owner's Accounts page (ADR 0061)."""

import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import httpx
import pytest

from jarvis import config
from jarvis.config import ModelConfig
from jarvis.config_testers import TierLimits
from jarvis.model import ModelStatus, StrataModel
from jarvis_host.webchat.__main__ import print_usage
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.devices import DeviceStore, Tokens
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.usage import PAUSED, Spent, UsageStore

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

OWNER = Identity("1000", "Owner", email="owner@example.com")
TESTER = Identity("1300", "Tester", email="tester@example.com")
LIMITS = config.TestersConfig(t1=TierLimits(five_hours=1000, week=5000))


@dataclass(frozen=True)
class Running:
    origin: str
    site: Site
    owner: str  # profiles
    tester: str
    owner_cookie: str
    tester_cookie: str
    computer: str

    def page(self, cookie: str) -> httpx.Client:
        return httpx.Client(
            base_url=self.origin,
            trust_env=False,
            headers={"Cookie": f"{SESSION_COOKIE}={cookie}", "Origin": self.origin},
        )

    def usage(self) -> UsageStore:
        return self.site.usage_store()


def _computer(devices: DeviceStore, profile: str) -> str:
    device, code = devices.start("laptop", "Linux", "0.1.0")
    assert devices.decide(code, "session", profile, allow=True)
    tokens = devices.poll(device)
    assert isinstance(tokens, Tokens)
    return tokens.device


@pytest.fixture
def running(tmp_path: Path) -> Generator[Running]:
    with _running(tmp_path) as live:
        yield live


@contextmanager
def _running(tmp_path: Path) -> Generator[Running]:
    store = AuthStore(tmp_path / "access.sqlite3")
    store.allow_discord("1000", permitted=True, owner=True)
    store.allow_discord("1300", permitted=True)
    cookies = [store.grant(person) or "" for person in (OWNER, TESTER)]
    owner, tester = (store.session(cookie) for cookie in cookies)
    assert owner is not None
    assert tester is not None
    model = StrataModel(ModelConfig(base_url="http://127.0.0.1:9/v1"), "key")
    devices = DeviceStore(tmp_path / "devices.sqlite3")
    usage = UsageStore(tmp_path / "usage.sqlite3", LIMITS, store.is_owner)
    site = Site("", tmp_path, ChatService(model), devices=devices, testers=LIMITS, usage=usage)
    for person in (owner, tester):
        site.terms().accept(person.profile, TERMS_VERSION)
    computer = _computer(devices, tester.profile)
    with Server(0, site) as srv:
        origin = f"http://127.0.0.1:{srv.server_address[1]}"
        auth = DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store)
        srv.site = replace(site, origin=origin, auth=auth)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield Running(
                origin, srv.site, owner.profile, tester.profile, *cookies, computer=computer
            )
        finally:
            srv.shutdown()
            thread.join(timeout=5)


def test_an_account_sees_its_own_tier_and_bars(running: Running) -> None:
    running.usage().record(running.tester, Spent(300, 20))
    with running.page(running.tester_cookie) as page:
        mine = page.get("/api/usage").json()["usage"]
    assert mine["tier"] == "T1"
    assert mine["five_hours"]["used"] == 320
    assert mine["five_hours"]["limit"] == 1000
    assert mine["week"]["limit"] == 5000


def test_the_owner_is_on_t0_with_no_limits(running: Running) -> None:
    with running.page(running.owner_cookie) as page:
        mine = page.get("/api/usage").json()["usage"]
    assert mine["tier"] == "T0"
    assert mine["five_hours"]["limit"] is None


def test_only_the_owner_finds_the_accounts_page(running: Running) -> None:
    with running.page(running.tester_cookie) as page:
        assert page.get("/api/accounts").status_code == 404
        change = {"profile": running.tester, "tier": "T3"}
        assert page.post("/api/accounts/tier", json=change).status_code == 404
    assert running.usage().usage(running.tester).tier == "T1"
    with httpx.Client(base_url=running.origin, trust_env=False) as anon:
        assert anon.get("/api/accounts").status_code == 401


def test_the_accounts_page_lists_tiers_bars_and_computers_but_no_files(running: Running) -> None:
    with running.page(running.owner_cookie) as page:
        listed = page.get("/api/accounts").json()
    rows = {row["profile"]: row for row in listed["accounts"]}
    assert set(rows) == {running.owner, running.tester}
    tester = rows[running.tester]
    assert tester["usage"]["tier"] == "T1"
    assert [computer["id"] for computer in tester["computers"]] == [running.computer]
    assert set(tester) == {
        "profile",
        "label",
        "provider",
        "avatar",
        "owner",
        "usage",
        "last_active",
        "computers",
    }


def test_the_owner_changes_a_tier_and_it_is_recorded(running: Running) -> None:
    with running.page(running.owner_cookie) as page:
        page.post("/api/accounts/tier", json={"profile": running.tester, "tier": "T2"})
        refused = page.post("/api/accounts/tier", json={"profile": running.tester, "tier": "T9"})
    assert refused.status_code == 400
    with running.page(running.tester_cookie) as page:
        assert page.get("/api/usage").json()["usage"]["tier"] == "T2"
    (change,) = running.usage().changes()
    assert change["actor"] == "owner on Jarvis web"


def test_the_owner_resets_pauses_and_unlinks(running: Running) -> None:
    running.usage().record(running.tester, Spent(900, 200))
    with running.page(running.owner_cookie) as page:
        page.post("/api/accounts/reset", json={"profile": running.tester, "window": "five"})
        page.post("/api/accounts/pause", json={"profile": running.tester, "paused": True})
        unlinked = page.post(
            "/api/accounts/unlink", json={"profile": running.tester, "computer": running.computer}
        )
    assert unlinked.status_code == 200
    now = running.usage().usage(running.tester)
    assert now.five.used == 0
    assert now.week.used == 1100
    assert now.refusal(0) == PAUSED
    assert not running.site.computers().computers(running.tester)


def test_a_change_names_an_account_the_owner_has(running: Running) -> None:
    with running.page(running.owner_cookie) as page:
        unknown = page.post("/api/accounts/pause", json={"profile": "profile-x", "paused": True})
    assert unknown.status_code == 400


def test_the_server_command_prints_each_accounts_use_and_the_cache_hits(
    running: Running, capsys: pytest.CaptureFixture[str]
) -> None:
    running.usage().record(running.tester, Spent(1000, 10, cached=600))
    store = running.site.auth_store
    assert store is not None
    print_usage(store, running.usage())
    printed = capsys.readouterr().out
    assert "Tester (T1): 5 h 470/1,000, week 470/5,000" in printed
    assert "(T0): 5 h 0, week 0" in printed
    assert "Strata cache hits in the last 24 h: 60% of prompt tokens." in printed


def test_reset_all_windows_preserves_history_and_account_settings(running: Running) -> None:
    store = running.usage()
    store.record(running.owner, Spent(100))
    store.record(running.tester, Spent(1100))
    store.record_transfer(running.tester, "upload", 120)
    store.record_transfer(running.tester, "download", 345)
    store.pause(running.tester, paused=True, actor="owner")
    before = store.usage(running.tester)
    calls, transfers = store.calls(), store.transfers()
    with running.page(running.owner_cookie) as page:
        reply = page.post("/api/accounts/reset", json={"profile": running.tester, "window": "all"})
    assert reply.status_code == 200
    after = store.usage(running.tester)
    assert after.five.used == after.week.used == after.upload.used == after.download.used == 0
    assert after.five.resets is after.upload.resets is after.download.resets is None
    assert after.week.resets == before.week.resets
    assert after.tier == before.tier
    assert after.paused
    assert store.usage(running.owner).week.used == 100
    assert store.calls() == calls
    assert store.transfers() == transfers
    assert running.site.computers().computers(running.tester)
    assert store.changes()[0]["detail"] == "all"


def test_bulk_reset_needs_an_owner_explicit_scope_and_confirmation(running: Running) -> None:
    store = running.usage()
    for profile in (running.tester, running.owner, "unknown"):
        store.record(profile, Spent(1100))
    url = "/api/accounts/reset-all"
    confirmed = {"confirm": True, "window": "all"}
    with running.page(running.tester_cookie) as page:
        assert page.post(url, json=confirmed).status_code == 404
    with running.page(running.owner_cookie) as page:
        for invalid in (
            {},
            {"window": "all"},
            {"window": "all", "confirm": 1},
            {"window": "daily", "confirm": True},
            {**confirmed, "profile": running.tester},
        ):
            assert page.post(url, json=invalid).status_code == 400
        assert page.post("/api/accounts/reset", json={"window": "all"}).status_code == 400
        assert store.changes() == []
        assert page.post(url, json={"confirm": True, "window": "week"}).status_code == 200
        assert store.usage(running.tester).five.used == 1100
        assert store.usage(running.owner).week.used == 0
        assert store.usage(running.tester).week.used == 0
        reply = page.post(url, json=confirmed)
    assert reply.status_code == 200
    assert all(row["usage"]["five_hours"]["used"] == 0 for row in reply.json()["accounts"])
    assert store.usage(running.tester).blocking() is None
    assert store.usage("unknown").week.used == 1100
    assert {row["profile"] for row in store.changes() if row["detail"] == "all"} == {
        running.tester,
        running.owner,
    }


def test_status_and_limits_share_one_signed_in_snapshot(
    running: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = ModelStatus(reachable=True, latency_ms=1, state="loaded")
    monkeypatch.setattr(StrataModel, "probe", lambda _self: status)
    running.usage().record(running.tester, Spent(300, 20))
    with running.page(running.tester_cookie) as page:
        initial = page.get("/api/me?init=1").json()
        assert initial["usage"]["five_hours"]["used"] == 320
        running.usage().record(running.tester, Spent(10, 5))
        current = page.get("/api/usage?status=1").json()
        assert current["usage"]["five_hours"]["used"] == 335
        assert current["status"]["line"] == initial["status"]["line"]
        assert current["subject"] == initial["subject"]
        assert "usage" not in page.get("/api/status").json()
    with running.page("") as page:
        assert "usage" not in page.get("/api/me?init=1").json()
        assert page.get("/api/usage?status=1").status_code == 401
