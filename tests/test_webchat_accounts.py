"""Each account's Usage page and the owner's Accounts page (ADR 0061)."""

import hashlib
import shutil
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import httpx
import pytest

from jarvis import config
from jarvis.config import ModelConfig
from jarvis.config_testers import TierLimits
from jarvis.model import ModelStatus, StrataModel
from jarvis_host.cli.webchat_accounts import print_usage
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.browsers import browser_of
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.devices import DeviceStore, Tokens
from jarvis_host.webchat.queue import Queues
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


FIREFOX = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
PHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/19.0 Mobile/15E148 Safari/604.1"
)
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)


@pytest.mark.parametrize(
    ("agent", "named"),
    [
        (FIREFOX, ("Firefox", "Linux")),
        (PHONE, ("Safari", "iPhone")),
        (
            "Mozilla/5.0 (Windows NT 10.0) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0",
            ("Edge", "Windows"),
        ),
        (
            "Mozilla/5.0 (Linux; Android 16) Chrome/143.0.0.0 Mobile Safari/537.36",
            ("Chrome", "Android"),
        ),
        ("curl/8.0", ("", "")),
        ("", ("", "")),
    ],
)
def test_a_browser_is_named_from_its_user_agent(agent: str, named: tuple[str, str]) -> None:
    assert browser_of(agent) == named


@pytest.fixture
def ready(monkeypatch: pytest.MonkeyPatch) -> None:
    status = ModelStatus(reachable=True, latency_ms=1, state="loaded")
    monkeypatch.setattr(StrataModel, "probe", lambda _self: status)


def _second_browser(running: Running, principal: Identity) -> str:
    store = running.site.auth_store
    assert store is not None
    return store.grant(principal) or ""


@pytest.mark.usefixtures("ready")
def test_devices_lists_browsers_and_computers_with_the_asking_one_first(running: Running) -> None:
    phone = _second_browser(running, TESTER)
    with running.page(running.tester_cookie) as page, running.page(phone) as other:
        page.get("/api/me", headers={"User-Agent": FIREFOX})
        other.get("/api/me", headers={"User-Agent": PHONE})
        mine = page.get("/api/devices")
        theirs = other.get("/api/devices").json()["devices"]
    listed = mine.json()["devices"]
    assert [(d["name"], d["system"]) for d in listed if d["current"]] == [("Firefox", "Linux")]
    assert listed[0]["current"]
    assert theirs[0]["name"] == "Safari"
    assert sorted(d["kind"] for d in listed) == ["browser", "browser", "computer"]
    for cookie in (running.tester_cookie, phone):  # neither the cookie nor its hash is shown
        assert cookie not in mine.text
        assert hashlib.sha256(cookie.encode()).hexdigest() not in mine.text


def test_signing_out_another_browser_ends_only_that_session(running: Running) -> None:
    phone = _second_browser(running, TESTER)
    with running.page(running.tester_cookie) as page, running.page(phone) as other:
        assert other.get("/api/chats").status_code == 200
        chosen = next(
            d["id"]
            for d in page.get("/api/devices").json()["devices"]
            if d["kind"] == "browser" and not d["current"]
        )
        with running.page(running.owner_cookie) as owner:  # another account's id does nothing
            assert owner.post("/api/devices/revoke", json={"id": chosen}).status_code == 404
        assert other.get("/api/chats").status_code == 200
        left = page.post("/api/devices/revoke", json={"id": chosen}).json()["devices"]
        assert chosen not in [d["id"] for d in left]
        assert other.get("/api/chats").status_code == 401
        assert page.get("/api/chats").status_code == 200


def test_a_browser_is_signed_out_before_its_messages_are_dropped(
    running: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closed last, it could queue a message after the drop, and that would still be sent."""
    phone = _second_browser(running, TESTER)
    still_in: list[int] = []

    def drop(*_args: object) -> None:
        with running.page(phone) as other:
            still_in.append(other.get("/api/chats").status_code)

    monkeypatch.setattr(Queues, "drop_session", drop)
    with running.page(running.tester_cookie) as page:
        devices = page.get("/api/devices").json()["devices"]
        chosen = next(d["id"] for d in devices if d["kind"] == "browser" and not d["current"])
        assert page.post("/api/devices/revoke", json={"id": chosen}).status_code == 200
    assert still_in == [401]


@pytest.mark.usefixtures("ready")
def test_web_settings_follow_the_account_and_no_one_else(running: Running) -> None:
    second = _second_browser(running, TESTER)
    with running.page(running.tester_cookie) as page:
        me = page.get("/api/me").json()
        assert me["preferences"] == {}
        for change in ({"theme": "dark"}, {"timeFormat": "24h"}):
            sent = {"subject": me["subject"], "preferences": change}
            assert page.post("/api/preferences", json=sent).status_code == 200
    chosen = {"theme": "dark", "timeFormat": "24h"}
    with running.page(second) as page:
        assert page.get("/api/me").json()["preferences"] == chosen
        assert page.get("/api/usage?status=1").json()["preferences"] == chosen
    with running.page(running.owner_cookie) as page:
        assert page.get("/api/me").json()["preferences"] == {}


@pytest.mark.usefixtures("ready")
@pytest.mark.parametrize(
    "wrong",
    [
        None,
        [],
        {"theme": "pink"},
        {"reduceMotion": 1},
        {"handsFree": True},  # one browser never opens the microphone in another
        {"theme": "dark", "unknown": "x"},
    ],
)
def test_web_settings_refuse_what_is_not_a_setting(running: Running, wrong: object) -> None:
    with running.page(running.tester_cookie) as page:
        subject = page.get("/api/me").json()["subject"]
        refused = page.post("/api/preferences", json={"subject": subject, "preferences": wrong})
        assert refused.status_code == 400
        assert page.get("/api/me").json()["preferences"] == {}


@pytest.mark.usefixtures("ready")
def test_a_page_left_open_cannot_save_into_the_account_signed_in_since(running: Running) -> None:
    with running.page(running.tester_cookie) as page:
        shown = page.get("/api/me").json()["subject"]
    with running.page(running.owner_cookie) as page:
        stale = {"subject": shown, "preferences": {"theme": "dark"}}
        assert page.post("/api/preferences", json=stale).status_code == 409
        assert page.get("/api/me").json()["preferences"] == {}


def test_a_session_from_before_browsers_were_named_is_listed(running: Running) -> None:
    with running.page(running.tester_cookie) as page:
        (browser, _computer) = page.get("/api/devices").json()["devices"]
    assert (browser["name"], browser["current"]) == ("", True)
    assert abs(browser["seen"] - time.time()) < 60


def test_a_session_that_ran_out_is_forgotten_while_others_go_on(
    running: Running, tmp_path: Path
) -> None:
    phone = _second_browser(running, TESTER)
    key = hashlib.sha256(phone.encode()).hexdigest()
    with closing(sqlite3.connect(tmp_path / "access.sqlite3")) as db, db:
        db.execute("UPDATE email_session SET expires = 1 WHERE token = ?", (key,))
        db.execute("UPDATE session_browser SET seen = 0")
    with running.page(running.tester_cookie) as page:
        assert page.get("/api/chats").status_code == 200
    with closing(sqlite3.connect(tmp_path / "access.sqlite3")) as db, db:
        left = db.execute("SELECT COUNT(*) FROM email_session WHERE token = ?", (key,)).fetchone()
    assert left == (0,)


def test_the_sign_in_least_used_makes_room_for_one_too_many(
    running: Running, tmp_path: Path
) -> None:
    store = running.site.auth_store
    assert store is not None
    phone = _second_browser(running, TESTER)
    others = [_second_browser(running, TESTER) for _ in range(10)]
    with closing(sqlite3.connect(tmp_path / "access.sqlite3")) as db, db:
        db.execute("UPDATE email_session SET expires = expires - 1000")
        db.execute("DELETE FROM session_browser")
    for used in (running.tester_cookie, phone):  # the two oldest, and the only ones in use
        assert store.session(used) is not None
    _second_browser(running, TESTER)
    assert store.session(running.tester_cookie) is not None
    assert store.session(phone) is not None
    assert [store.session(other) is None for other in others].count(True) == 1


def _signed_in_before(file: Path, days_left: int) -> None:
    """Leave every sign-in as an earlier version did: only its end is known, not its browser."""
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("DROP TABLE IF EXISTS session_cookie")
        db.execute("DELETE FROM session_browser")
        now = int(time.time())
        db.execute("UPDATE email_session SET expires = ?", (now + days_left * 86_400,))
    # A new file, as a server that starts finds it. The one before stays: with its inode free, the
    # new one could get that and pass for it.
    kept = file.with_name(f"before-{time.monotonic_ns()}")
    file.rename(kept)
    shutil.copy(kept, file)


@pytest.mark.usefixtures("ready")
@pytest.mark.parametrize("agent", [PHONE, PHONE.replace("Version/19.0", "FxiOS/140.0"), ""])
def test_a_sign_in_from_before_goes_on_from_its_last_use(
    running: Running, tmp_path: Path, agent: str
) -> None:
    """Its cookie ends when it always would have: a week before, it is given again.

    Sooner would shorten it: these browsers keep the new one for a week only.
    """
    file, asks = tmp_path / "access.sqlite3", {"User-Agent": agent}
    key = hashlib.sha256(running.tester_cookie.encode()).hexdigest()
    for left, again in ((8, False), (5, True)):
        _signed_in_before(file, left)
        with running.page(running.tester_cookie) as page:
            assert ("set-cookie" in page.get("/api/me", headers=asks).headers) is again
            assert "set-cookie" not in page.get("/api/me", headers=asks).headers
        with closing(sqlite3.connect(file)) as db, db:
            row = db.execute("SELECT expires FROM email_session WHERE token = ?", (key,)).fetchone()
        assert row[0] - int(time.time()) >= 14 * 86_400 - 5


@pytest.mark.usefixtures("ready")
@pytest.mark.parametrize("agent", [FIREFOX, CHROME])
def test_a_sign_in_from_before_gets_the_long_cookie_where_the_browser_keeps_it(
    running: Running, tmp_path: Path, agent: str
) -> None:
    """Else it would end 14 days after the sign-in, however lately the browser was used."""
    _signed_in_before(tmp_path / "access.sqlite3", 10)
    with running.page(running.tester_cookie) as page:
        given = page.get("/api/me", headers={"User-Agent": agent}).headers["set-cookie"]
        assert f"={running.tester_cookie}; " in given
        assert "; Max-Age=34560000; " in given
        assert "set-cookie" not in page.get("/api/me", headers={"User-Agent": agent}).headers


@pytest.mark.usefixtures("ready")
def test_a_page_that_stays_open_gets_its_cookie_again_too(running: Running, tmp_path: Path) -> None:
    """It asks who is signed in only when it loads, but how much is used all the time."""
    _signed_in_before(tmp_path / "access.sqlite3", 5)
    with running.page(running.tester_cookie) as page:
        first = page.get("/api/usage?status=1").headers
        assert f"={running.tester_cookie}; " in first["set-cookie"]
        assert "set-cookie" not in page.get("/api/usage?status=1").headers


def test_a_sign_out_while_a_request_is_checked_is_no_error(
    running: Running, tmp_path: Path
) -> None:
    store = running.site.auth_store
    assert store is not None
    with closing(sqlite3.connect(tmp_path / "access.sqlite3")) as db, db:
        db.execute("UPDATE email_account SET last_seen_at = 0")
        db.execute("DELETE FROM session_browser")
        db.execute(  # the sign-out lands between the check and the note of its last use
            "CREATE TRIGGER signed_out AFTER UPDATE OF last_seen_at ON email_account "
            "BEGIN DELETE FROM email_session; END"
        )
    store.session(running.tester_cookie)
    assert store.session(running.tester_cookie) is None
