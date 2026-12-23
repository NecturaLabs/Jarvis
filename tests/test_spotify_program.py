"""The Rust program on Spotify beside Python: one login for both, and what a crash leaves.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. Spotify and its token service are this file's own, and so are the logins. See ADR 0075.
"""

from __future__ import annotations

import functools
import json
import os
import signal
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from rust_relay import RELAYED, Handled, Relay
from test_spotify_ops import LOW_TIDE, find_op
from waiting import wait_until

from jarvis.config import SpotifyConfig
from jarvis.operations import UncertainOutcomeError
from jarvis.secretfile import write_private_json
from jarvis_host.spotify.api import API, SpotifyApi
from jarvis_host.spotify.auth import TokenStore
from jarvis_host.spotify.errors import SpotifyAuthError, SpotifyError
from jarvis_host.spotify.ops import QUEUED_LATELY
from jarvis_host.spotify.rustspotify import RustSpotifyOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")


@dataclass
class Spotify:
    """Spotify and its token service, which takes each refresh token once."""

    refresh: str = "ref-0"
    renewals: int = 0
    refused: int = 0
    lasts: float = 0.0
    seen: list[httpx.Request] = field(default_factory=list[httpx.Request])
    before: Callable[[httpx.Request], httpx.Response | None] = lambda _: None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=API, transport=httpx.MockTransport(self.answer))

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            return self._renew(request)
        self.seen.append(request)
        if (answer := self.before(request)) is not None:
            return answer
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"tracks": {"items": [LOW_TIDE]}})
        return httpx.Response(204 if request.method != "GET" else 200)

    def _renew(self, request: httpx.Request) -> httpx.Response:
        form = dict(urllib.parse.parse_qsl(request.content.decode()))
        if form["grant_type"] == "authorization_code":
            said = {"access_token": "acc-new", "refresh_token": "ref-new", "expires_in": 3600}
            return httpx.Response(200, json=said)
        with self._lock:
            if form["refresh_token"] != self.refresh:
                self.refused += 1
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.renewals += 1
            self.refresh = f"ref-{self.renewals}"
            said = {"access_token": f"acc-{self.renewals}", "refresh_token": self.refresh}
        time.sleep(self.lasts)
        return httpx.Response(200, json=said | {"expires_in": 3600})

    def sent(self, method: str) -> list[str]:
        return [r.headers["Authorization"] for r in self.seen if r.method == method]


def _login(file: Path, **changed: object) -> None:
    write_private_json(
        file,
        {"access_token": "acc-0", "refresh_token": "ref-0", "expires_at": time.time() + 3600}
        | changed,
    )


@pytest.fixture
def spotify() -> Spotify:
    return Spotify()


@pytest.fixture
def relay(tmp_path: Path, spotify: Spotify) -> Iterator[Relay[Any]]:
    relay = Relay(Handled(spotify.client()), tmp_path)
    yield relay
    relay.close()


def _ops(relay: Relay[Any], spotify: Spotify, file: Path) -> RustSpotifyOps:
    api = SpotifyApi(TokenStore("client", file, spotify.client()), spotify.client())
    return RustSpotifyOps(api, SpotifyConfig(), ("client", file), relay.program)


def test_both_sides_renew_one_login_and_never_lose_it(
    tmp_path: Path, spotify: Spotify, relay: Relay[Any]
) -> None:
    file, rounds = tmp_path / "token.json", 25
    _login(file, expires_at=0)
    rust = [find_op(_ops(relay, spotify, file), "spotify_pause") for _ in range(3)]
    python = [TokenStore("client", file, spotify.client()) for _ in range(3)]
    spotify.lasts = 0.005
    failed: list[Exception] = []

    def use(work: Callable[[], object]) -> None:
        try:
            work()
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - any of them is a lost login
            failed.append(exc)

    for _ in range(rounds):
        works: list[Callable[[], object]] = [functools.partial(op.run, {}) for op in rust]
        works += [store.access_token for store in python]
        threads = [threading.Thread(target=use, args=(work,)) for work in works]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        held = json.loads(file.read_text("utf-8"))
        assert held["refresh_token"] == spotify.refresh
        write_private_json(file, held | {"expires_at": 0})  # and all find it run out again

    assert failed == []
    assert spotify.refused == 0
    assert spotify.renewals == rounds  # once each time, whoever was first
    assert file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("may", [True, False])
def test_the_program_asks_whether_a_new_login_may_be_saved(
    tmp_path: Path, spotify: Spotify, relay: Relay[Any], may: bool
) -> None:
    file = tmp_path / "token.json"
    _login(file)
    ops, asked = _ops(relay, spotify, file), list[str]()

    def may_save() -> bool:
        asked.append(json.loads(file.read_text("utf-8"))["refresh_token"])
        return may

    if may:
        assert ops.sign_in("http://127.0.0.1:1/callback", "c", "v", may_save)
    else:
        with pytest.raises(SpotifyAuthError):
            ops.sign_in("http://127.0.0.1:1/callback", "c", "v", may_save)

    assert asked == ["ref-0"], "once, right before the save"
    held = json.loads(file.read_text("utf-8"))["refresh_token"]
    assert held == ("ref-new" if may else "ref-0")


def test_a_program_that_is_ended_saves_the_login_it_is_renewing(
    tmp_path: Path, spotify: Spotify, relay: Relay[Any]
) -> None:
    file = tmp_path / "token.json"
    _login(file, expires_at=0)
    spotify.lasts = 1.0
    pause = find_op(_ops(relay, spotify, file), "spotify_pause")
    unknown: list[Exception] = []

    def run() -> None:
        try:
            pause.run({})
        except UncertainOutcomeError as exc:
            unknown.append(exc)

    waits = threading.Thread(target=run)
    waits.start()
    assert wait_until(lambda: spotify.renewals == 1)

    os.kill(relay.program.pid, signal.SIGTERM)  # as a service manager ends everything at once
    relay.program.close()
    waits.join()

    assert json.loads(file.read_text("utf-8"))["refresh_token"] == "ref-1"
    assert len(unknown) == 1
    assert spotify.seen == []  # and what was asked for is not begun any more


def test_a_command_that_crashed_on_its_way_is_not_sent_again(
    tmp_path: Path, spotify: Spotify, relay: Relay[Any]
) -> None:
    _login(tmp_path / "token.json")
    queue = find_op(_ops(relay, spotify, tmp_path / "token.json"), "spotify_queue")

    def crash(request: httpx.Request) -> None:
        if request.method == "POST":
            spotify.before = lambda _: None
            os.kill(relay.program.pid, signal.SIGKILL)

    spotify.before = crash
    with pytest.raises(UncertainOutcomeError):
        queue.run({"query": "low tide"})
    assert len(spotify.sent("POST")) == 1

    again = queue.run({"query": "low tide"})

    assert again.text == QUEUED_LATELY  # a new program, which was told what the last one sent
    assert len(spotify.sent("POST")) == 1


@pytest.mark.parametrize("program", ["another", "none"])
def test_a_limit_holds_when_the_program_that_met_it_is_gone(
    tmp_path: Path, spotify: Spotify, relay: Relay[Any], program: str
) -> None:
    _login(tmp_path / "token.json")
    pause = find_op(_ops(relay, spotify, tmp_path / "token.json"), "spotify_pause")
    spotify.before = lambda _: httpx.Response(429, headers={"Retry-After": "300"})
    with pytest.raises(SpotifyError, match="again in 5 minutes"):
        pause.run({})
    os.kill(relay.program.pid, signal.SIGKILL)
    assert wait_until(lambda: relay.program.pid == 0)
    if program == "none":
        (tmp_path / "jarvis-tools").unlink()

    with pytest.raises(SpotifyError, match="again in 5 minutes"):
        pause.run({})

    assert len(spotify.seen) == 1


def test_accounts_share_no_login_and_no_memory(
    tmp_path: Path, spotify: Spotify, relay: Relay[Any]
) -> None:
    for name in ("one", "two"):
        _login(tmp_path / f"{name}.json", access_token=f"acc-{name}")
        queue = find_op(_ops(relay, spotify, tmp_path / f"{name}.json"), "spotify_queue")

        assert "Queued 1 song" in queue.run({"query": "low tide"}).text

    assert spotify.sent("POST") == ["Bearer acc-one", "Bearer acc-two"]
