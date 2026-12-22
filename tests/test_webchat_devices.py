"""Device sign-in for the tester CLI (ADR 0061): the store and the web chat's routes."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

import httpx
import pytest

from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis_host.webchat import devices
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.devices import (
    DEVICE_GRANT,
    IDLE_SECONDS,
    MAX_PENDING,
    REFRESH_GRANT,
    USER_ALPHABET,
    WRONG_CODES,
    DevicesBusyError,
    DeviceStore,
    Tokens,
    WrongCodesError,
    clean_field,
    user_code,
)
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


class Clock:
    """A clock the store reads instead of the real one."""

    def __init__(self) -> None:
        self.now = 1_800_000_000

    def __call__(self) -> int:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _signed_in(store: DeviceStore, clock: Clock, profile: str = "profile-a") -> Tokens:
    device, code = store.start("laptop", "Linux", "0.1.0")
    assert store.decide(code, "session", profile, allow=True)
    tokens = store.poll(device)
    assert isinstance(tokens, Tokens)
    clock.now += 10
    return tokens


def test_codes_are_eight_consonants_and_typing_is_forgiving() -> None:
    assert user_code("kxrt-bpqm") == "KXRTBPQM"
    assert user_code(" KXRT BPQM ") == "KXRTBPQM"
    assert not user_code("KXRT-BPQ")  # seven letters
    assert not user_code("KXRT-BPQA")  # a vowel is never in a code
    assert not user_code("K" * 40)
    assert not user_code(12345678)
    assert set(USER_ALPHABET).isdisjoint("AEIOUY0123456789")


def test_a_computer_name_is_cut_and_keeps_no_control_characters() -> None:
    assert clean_field("my\x1b[31m laptop\n") == "my[31m laptop"
    assert clean_field("x" * 200) == "x" * 64
    assert not clean_field(None)


def test_the_device_grant_runs_from_code_to_tokens(tmp_path: Path, clock: Clock) -> None:
    store = DeviceStore(tmp_path / "devices.sqlite3", clock)
    device, code = store.start("laptop", "Linux", "0.1.0")
    assert len(code) == 9
    assert code[4] == "-"
    assert store.poll(device) == "authorization_pending"
    assert store.poll(device) == "slow_down"  # asked again within the interval
    clock.now += 9
    assert store.poll(device) == "slow_down"  # the interval grew by five seconds
    clock.now += 11
    waiting = store.waiting(code.lower(), "session")
    assert waiting is not None
    assert (waiting.name, waiting.system, waiting.version) == ("laptop", "Linux", "0.1.0")
    assert store.decide(code, "session", "profile-a", allow=True)
    clock.now += 20
    tokens = store.poll(device)
    assert isinstance(tokens, Tokens)
    assert store.poll(device) == "invalid_grant"  # a device code works once
    computer = store.check(tokens.access)
    assert computer is not None
    assert computer.profile == "profile-a"
    assert computer.name == "laptop"
    assert [c.id for c in store.computers("profile-a")] == [tokens.device]
    assert not store.computers("profile-b")


def _raw(store: DeviceStore) -> bytes:
    files = [store.file, store.file.with_name(store.file.name + "-wal")]
    return b"".join(f.read_bytes() for f in files if f.exists())


def test_nothing_secret_is_kept_in_the_clear(tmp_path: Path, clock: Clock) -> None:
    store = DeviceStore(tmp_path / "devices.sqlite3", clock)
    device, code = store.start("laptop", "Linux", "0.1.0")
    raw = _raw(store)
    assert device.encode() not in raw
    assert code.replace("-", "").encode() not in raw
    store.decide(code, "session", "profile-a", allow=True)
    tokens = store.poll(device)
    assert isinstance(tokens, Tokens)
    raw = _raw(store)
    assert tokens.access.encode() not in raw
    assert tokens.refresh.encode() not in raw
    del clock


def test_a_denied_or_expired_code_gives_no_tokens(tmp_path: Path, clock: Clock) -> None:
    store = DeviceStore(tmp_path / "devices.sqlite3", clock)
    device, code = store.start("laptop", "Linux", "0.1.0")
    assert store.decide(code, "session", "profile-a", allow=False)
    assert store.poll(device) == "access_denied"
    assert store.poll(device) == "invalid_grant"
    late, _ = store.start("laptop", "Linux", "0.1.0")
    clock.now += devices.CODE_SECONDS
    assert store.poll(late) in {"expired_token", "invalid_grant"}


def test_too_many_wrong_codes_stop_a_browser_session(tmp_path: Path, clock: Clock) -> None:
    store = DeviceStore(tmp_path / "devices.sqlite3", clock)
    _, code = store.start("laptop", "Linux", "0.1.0")
    for _ in range(WRONG_CODES):
        assert store.waiting("BBBB-BBBB", "guesser") is None
    with pytest.raises(WrongCodesError):
        store.waiting(code, "guesser")
    with pytest.raises(WrongCodesError):
        store.decide(code, "guesser", "profile-a", allow=True)
    assert store.waiting(code, "another") is not None  # only that session
    clock.now += devices.WRONG_WINDOW + 1
    _, fresh = store.start("laptop", "Linux", "0.1.0")
    assert store.waiting(fresh, "guesser") is not None


def test_waiting_sign_ins_are_capped(tmp_path: Path, clock: Clock) -> None:
    store = DeviceStore(tmp_path / "devices.sqlite3", clock)
    for _ in range(MAX_PENDING):
        store.start("laptop", "Linux", "0.1.0")
    with pytest.raises(DevicesBusyError):
        store.start("laptop", "Linux", "0.1.0")
    clock.now += devices.CODE_SECONDS + 1
    store.start("laptop", "Linux", "0.1.0")


def test_an_account_has_at_most_so_many_computers(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(devices, "MAX_COMPUTERS", 2)
    store = DeviceStore(tmp_path / "devices.sqlite3", clock)
    _signed_in(store, clock)
    _signed_in(store, clock)
    _, code = store.start("third", "Linux", "0.1.0")
    with pytest.raises(DevicesBusyError):
        store.decide(code, "session", "profile-a", allow=True)


def test_refresh_replaces_both_tokens_and_a_reused_one_ends_the_computer(
    tmp_path: Path, clock: Clock
) -> None:
    store = DeviceStore(tmp_path / "devices.sqlite3", clock)
    first = _signed_in(store, clock)
    assert store.holder(first.refresh) == (first.device, "profile-a")
    second = store.refresh(first.refresh)
    assert isinstance(second, Tokens)
    assert second.device == first.device
    assert store.check(first.access) is None  # the old access token ends with the refresh
    assert store.check(second.access) is not None
    assert store.refresh(first.refresh) == "invalid_grant"  # used twice: a copy
    assert store.check(second.access) is None
    assert store.refresh(second.refresh) == "invalid_grant"
    assert not store.computers()


def test_tokens_expire_and_an_idle_computer_is_dropped(tmp_path: Path, clock: Clock) -> None:
    store = DeviceStore(tmp_path / "devices.sqlite3", clock)
    tokens = _signed_in(store, clock)
    clock.now += devices.ACCESS_SECONDS
    assert store.check(tokens.access) is None
    fresh = store.refresh(tokens.refresh)
    assert isinstance(fresh, Tokens)
    clock.now += IDLE_SECONDS
    assert store.refresh(fresh.refresh) == "invalid_grant"
    assert not store.computers()


def test_sign_out_and_revocation(tmp_path: Path, clock: Clock) -> None:
    store = DeviceStore(tmp_path / "devices.sqlite3", clock)
    one = _signed_in(store, clock)
    two = _signed_in(store, clock)
    other = _signed_in(store, clock, "profile-b")
    assert not store.revoke(one.device, "profile-b")  # not that account's
    assert store.revoke(one.device, "profile-a")
    assert store.check(one.access) is None
    assert store.sign_out(two.refresh)
    assert not store.sign_out(two.refresh)
    assert store.revoke_profile("profile-b") == 1
    assert store.check(other.access) is None
    assert not store.sign_out(None)


# The routes, through a real server.


class Later:
    """The real clock, moved on by `shift` seconds."""

    shift = 0

    def __call__(self) -> int:
        return devices.now() + self.shift


LATER = Later()
ACCOUNT = "1200"
TESTER = Identity(ACCOUNT, "Tester", email="tester@example.com")


def _model() -> StrataModel:
    def respond(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json={"data": [{"id": "m", "status": {"value": "loaded"}}]})

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9/v1", model="m"),
        "k",
        transport=httpx.MockTransport(respond),
    )


@contextmanager
def _served(tmp_path: Path) -> Generator[tuple[str, AuthStore, Site]]:
    store = AuthStore(tmp_path / "access.sqlite3")
    store.allow_discord(ACCOUNT, permitted=True)
    site = Site(
        "",
        tmp_path,
        ChatService(_model()),
        devices=DeviceStore(tmp_path / "devices.sqlite3", LATER),
    )
    with Server(0, site) as srv:
        origin = f"http://127.0.0.1:{srv.server_address[1]}"
        auth = DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store)
        srv.site = replace(site, origin=origin, auth=auth)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield origin, store, srv.site
        finally:
            srv.shutdown()
            thread.join(timeout=5)


def _browser(origin: str, store: AuthStore) -> httpx.Client:
    token = store.grant(TESTER)
    assert token
    client = httpx.Client(
        base_url=origin,
        trust_env=False,
        headers={"Origin": origin, "Cookie": f"{SESSION_COOKIE}={token}"},
    )
    assert client.post("/api/consent", json={"version": TERMS_VERSION}).status_code == 200
    return client


def test_login_through_the_routes(tmp_path: Path) -> None:
    with (
        _served(tmp_path) as (origin, store, _site),
        httpx.Client(base_url=origin, trust_env=False) as cli,
    ):
        start = cli.post("/device/start", json={"name": "laptop", "system": "macOS"})
        assert start.status_code == 200
        grant = start.json()
        assert grant["verification_uri"] == f"{origin}/device"
        assert grant["verification_uri_complete"].endswith(grant["user_code"])
        assert grant["device_code"] not in grant["verification_uri_complete"]
        poll = {"grant_type": DEVICE_GRANT, "device_code": grant["device_code"]}
        pending = cli.post("/device/token", json=poll)
        assert pending.status_code == 400
        assert pending.json()["error"] == "authorization_pending"
        assert pending.headers["Cache-Control"] == "no-store"

        page = cli.get("/device")
        assert page.status_code == 200
        assert "text/html" in page.headers["Content-Type"]

        browser = _browser(origin, store)
        shown = browser.post("/api/devices/code", json={"code": grant["user_code"]})
        assert shown.json()["name"] == "laptop"
        assert browser.post("/api/devices/allow", json={"code": grant["user_code"]}).json() == {
            "allowed": True
        }
        tokens = _poll_until(cli, poll)
        listed = browser.get("/api/devices").json()["devices"]
        assert [(d["kind"], d["current"]) for d in listed] == [
            ("browser", True),
            ("computer", False),
        ]
        assert listed[1]["id"] == tokens["device"]
        assert not any("profile" in device for device in listed)

        renewed = cli.post(
            "/device/token",
            json={"grant_type": REFRESH_GRANT, "refresh_token": tokens["refresh_token"]},
        )
        assert renewed.status_code == 200
        assert renewed.json()["refresh_token"] != tokens["refresh_token"]

        out = cli.post(
            "/device/logout",
            json={},
            headers={"Authorization": f"Bearer {renewed.json()['access_token']}"},
        )
        assert out.status_code == 200
        left = browser.get("/api/devices").json()["devices"]
        assert [device["kind"] for device in left] == ["browser"]
        browser.close()


def _poll_until(cli: httpx.Client, poll: dict[str, str]) -> dict[str, object]:
    # The interval is five seconds: the store's clock moves on instead of the test waiting.
    LATER.shift = 10
    try:
        answer = cli.post("/device/token", json=poll)
    finally:
        LATER.shift = 0
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["token_type"] == "Bearer"
    return body


def test_the_page_routes_need_a_signed_in_account(tmp_path: Path) -> None:
    with (
        _served(tmp_path) as (origin, _store, _site),
        httpx.Client(base_url=origin, trust_env=False, headers={"Origin": origin}) as anon,
    ):
        assert anon.get("/api/devices").status_code == 401
        assert anon.post("/api/devices/allow", json={"code": "BBBB-BBBB"}).status_code == 401


def test_cli_routes_need_the_site_address_and_json(tmp_path: Path) -> None:
    with _served(tmp_path) as (origin, _store, _site), httpx.Client(trust_env=False) as cli:
        wrong_host = cli.post(
            f"{origin}/device/start", json={"name": "x"}, headers={"Host": "evil.example"}
        )
        assert wrong_host.status_code == 403
        form = cli.post(f"{origin}/device/start", content=b"name=x")
        assert form.status_code == 400
        odd = cli.post(f"{origin}/device/token", json={"grant_type": "password"})
        assert odd.json()["error"] == "unsupported_grant_type"


def test_a_revoked_or_unconsenting_account_cannot_refresh(tmp_path: Path) -> None:
    with (
        _served(tmp_path) as (origin, store, site),
        httpx.Client(base_url=origin, trust_env=False) as cli,
    ):
        browser = _browser(origin, store)
        profile = TESTER.profile
        computers = site.computers()
        device, code = computers.start("laptop", "Linux", "0.1.0")
        computers.decide(code, "s", profile, allow=True)
        tokens = computers.poll(device)
        assert isinstance(tokens, Tokens)

        terms = tmp_path / "consent.sqlite3"
        terms.unlink()
        for side in ("-wal", "-shm"):
            terms.with_name(terms.name + side).unlink(missing_ok=True)
        refresh = {"grant_type": REFRESH_GRANT, "refresh_token": tokens.refresh}
        paused = cli.post("/device/token", json=refresh)
        assert paused.status_code == 403
        assert "terms" in paused.json()["error_description"]
        assert computers.holder(tokens.refresh) is not None  # paused, not ended

        assert browser.post("/api/consent", json={"version": TERMS_VERSION}).status_code == 200
        store.allow_discord(ACCOUNT, permitted=False)
        gone = cli.post("/device/token", json=refresh)
        assert gone.json()["error"] == "invalid_grant"
        assert not computers.computers()
        browser.close()


def test_one_code_signs_in_one_computer_however_many_ask_at_once(tmp_path: Path) -> None:
    store = DeviceStore(tmp_path / "devices.sqlite3")
    for turn in range(12):
        device, code = store.start("laptop", "Linux", "1")
        assert store.decide(code, "session", f"profile-{turn}", allow=True)
        start = threading.Barrier(8)

        def poll(device: str = device, start: threading.Barrier = start) -> object:
            start.wait()
            return store.poll(device)

        with ThreadPoolExecutor(8) as pool:
            answers = [asked.result() for asked in [pool.submit(poll) for _ in range(8)]]
        assert sum(isinstance(answer, Tokens) for answer in answers) == 1
        assert len(store.computers(f"profile-{turn}")) == 1
