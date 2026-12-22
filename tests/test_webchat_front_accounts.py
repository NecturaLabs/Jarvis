"""Accounts through the Rust program: what each answers, asks a provider and keeps is the same."""

import base64
import hashlib
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import ssl
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, override
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from front_program import needs_program, program
from waiting import wait_until

from jarvis import logfiles
from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis_host.webchat import front, maintenance, webprefs
from jarvis_host.webchat.auth import AuthStore, DiscordAuth, GoogleAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.devices import MAX_COMPUTERS, Tokens
from jarvis_host.webchat.front import FrontServer
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.transport import ensure_self_signed_cert
from jarvis_host.webchat.usage import Spent, UsageStore

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

pytestmark = needs_program

SITE = "https://chat.example.test"
PAGE = "https://page.example.test"
OWNER, TESTER, SECOND = "owner@example.com", "tester@example.com", "second@example.com"
AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/140 Safari/537.36"


class Providers(ThreadingHTTPServer):
    """Google and Discord on loopback: a code names who comes back, and `heard` what they got."""

    def __init__(self) -> None:
        self.heard: list[tuple[str, ...]] = []
        super().__init__(("127.0.0.1", 0), _Provider)


class _Provider(BaseHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def _answer(self, body: object, status: int = 200) -> None:
        words = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(words)))
        self.end_headers()
        self.wfile.write(words)

    def _hear(self, body: str = "") -> None:
        names = ("Authorization", "Content-Type", "User-Agent", "Accept", "Cookie")
        said = (str(self.headers.get(name)) for name in names)
        assert isinstance(self.server, Providers)
        self.server.heard.append((self.command, self.path, *said, body))

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self._hear(body)
        form = {name: values[0] for name, values in parse_qs(body).items()}
        code = form["code"]
        if code == "refused":
            self._answer({"error": "invalid_grant"}, 400)
        elif code == "moved":
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif code == "no-json":
            self._answer(b"<html>")
        elif self.path == "/discord":
            self._answer({"access_token": code})
        else:
            nonce = hashlib.sha256(f"nonce:{form['code_verifier']}".encode()).hexdigest()
            claims = {
                "iss": "https://accounts.google.com",
                "aud": form["client_id"],
                "nonce": "wrong" if code == "replayed" else nonce,
                "exp": int(time.time()) + 60,
                "sub": f"subject of {code}".replace(" ", "-"),
                "email": f"{code}@example.com",
                "email_verified": True,
                "hd": "example.com",
                "name": f"  {code}\u00a0É  of\tGoogle ",
                "picture": "https://lh3.googleusercontent.com/a/picture_1",
            }
            part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
            self._answer({"id_token": f"head.{part}.signature"})

    def do_GET(self) -> None:
        self._hear()
        who = self.headers["Authorization"].removeprefix("Bearer ")
        number = str(int(hashlib.sha256(who.encode()).hexdigest()[:12], 16))
        self._answer(
            {
                "id": "1" if who == "one" else number,
                "username": who,
                "global_name": None,
                "avatar": None,
                "email": f"{who}@example.test",
                "verified": who != "unverified",
            }
        )


@dataclass
class Side:
    """One server with a state folder of its own, and what a browser there would remember."""

    port: int
    site: Site
    handed_on: list[bytes]
    kept: dict[str, str] = field(default_factory=dict)
    front: FrontServer | None = None

    def send(self, request: str) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=8) as client:
            client.sendall(request.encode())
            reply = b""
            while part := client.recv(65536):
                reply += part
        return reply

    @property
    def store(self) -> AuthStore:
        assert self.site.auth_store is not None
        return self.site.auth_store


def _identity(email: str, principal: str) -> Identity:
    if not principal.isdigit():
        principal = "google:" + hashlib.sha256(f"google:{principal}".encode()).hexdigest()
    return Identity(principal, principal[-6:], email=email)


def _seed(side: Side) -> None:
    """Make the accounts everything starts from: the owner, two testers and one revoked."""
    store, site = side.store, side.site
    store.allow(OWNER, permitted=True, owner=True)
    store.allow_discord("77", permitted=True)
    for name, email, principal in (
        ("owner", OWNER, "subject-of-owner"),
        ("tester", TESTER, "subject-of-tester"),
        ("second", SECOND, "subject-of-second"),
        ("gone", "gone@example.com", "subject-of-gone"),
        ("discord", "d@example.test", "77"),
    ):
        if name not in {"owner", "discord"}:
            store.allow(email, permitted=True)
        user = _identity(email, principal)
        token = store.grant(user)
        assert token is not None
        side.kept[name] = token
        side.kept[f"{name} profile"] = user.profile
        if name != "second":
            site.terms().accept(user.profile, TERMS_VERSION)
        (site.root / "profiles" / user.profile).mkdir(parents=True)
    store.revoke_entry("google", "gone@example.com")
    usage, now = site.usage_store(), time.time()
    replace(usage, clock=lambda: now).record(side.kept["tester profile"], Spent(1234, 56, 1000))
    usage.record_transfer(side.kept["tester profile"], "upload", 5000)
    damaged = site.root / "profiles" / side.kept["discord profile"] / "web-preferences.json"
    damaged.write_text('{"theme": "dark", "version": 9}')
    damaged.chmod(0o600)


@contextmanager
def _serving(root: Path, *, rust: bool) -> Generator[Side]:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "m", "status": {"value": "loaded"}}]})

    config = ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias")
    chat = ChatService(StrataModel(config, "k", transport=httpx.MockTransport(respond)))
    store = AuthStore(root / "access.sqlite3")
    auth = DiscordAuth("2000", "a secret", f"{SITE}/auth/callback", store)
    google = GoogleAuth("fixture.apps.googleusercontent.com", "s%&", f"{SITE}/x", store)
    usage = UsageStore(root / "usage.sqlite3", owner=store.is_owner)
    backend = Server(0, Site(SITE, root, chat, auth, page=PAGE, google=google, usage=usage))
    port = backend.server_address[1]
    backend.site = replace(backend.site, loopback=f"http://127.0.0.1:{port}")
    side = Side(port, backend.site, [])
    take = backend.process_request

    def counted(request: socket.socket, address: tuple[str, int]) -> None:
        side.handed_on.append(request.recv(200, socket.MSG_PEEK))
        take(request, address)

    if rust:
        backend.process_request = counted  # ty: ignore[invalid-assignment] - for this test alone
    _seed(side)
    running = FrontServer(program(), backend, [backend.socket]) if rust else backend
    side.front = running if isinstance(running, FrontServer) else None
    with running:
        thread = threading.Thread(target=running.serve_forever, daemon=True)
        thread.start()
        try:
            yield side
        finally:
            running.shutdown()
            thread.join(5)


@pytest.fixture
def providers(monkeypatch: pytest.MonkeyPatch) -> Generator[Providers]:
    with Providers() as server:
        at = f"http://127.0.0.1:{server.server_address[1]}"
        monkeypatch.setattr(DiscordAuth, "exchange_url", f"{at}/discord")
        monkeypatch.setattr(DiscordAuth, "user_url", f"{at}/me")
        monkeypatch.setattr(GoogleAuth, "exchange_url", f"{at}/google")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def sides(tmp_path: Path, providers: Providers) -> Generator[tuple[Side, Side]]:
    del providers
    with (
        _serving(tmp_path / "python", rust=False) as python,
        _serving(tmp_path / "rust", rust=True) as rust,
    ):
        yield python, rust


type Step = Callable[[Side], str]


def _head(
    line: str, who: str, side: Side, *, extra: str = "", cookies: str = "", host: str = ""
) -> str:
    jar = [f"__Host-jarvis-chat={side.kept[who]}"] if who else []
    jar += [cookies] if cookies else []
    cookie = f"Cookie: {'; '.join(jar)}\r\n" if jar else ""
    host = host or urlsplit(SITE).netloc
    return f"{line} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: {AGENT}\r\n{cookie}{extra}\r\n"


def get(path: str, who: str = "", *, extra: str = "", cookies: str = "") -> Step:
    """Ask for a page as `who`; `{name}` in the path and cookies is what the browser remembers."""
    return lambda side: _head(
        f"GET {path.format(**side.kept)}",
        who,
        side,
        extra=extra,
        cookies=cookies.format(**side.kept),
    )


def post(path: str, body: object, who: str = "", *, origin: str = SITE, extra: str = "") -> Step:
    """Send JSON as `who`; a string in it that starts with `$` is what the browser remembers."""

    def filled(value: object, side: Side) -> object:
        if isinstance(value, dict):
            return {name: filled(item, side) for name, item in value.items()}
        if isinstance(value, str) and value.startswith("$"):
            return side.kept[value[1:]]
        return value

    def step(side: Side) -> str:
        words = body if isinstance(body, str) else json.dumps(filled(body, side))
        head = f"Origin: {origin}\r\n" if origin else ""
        head += f"Content-Type: application/json\r\nContent-Length: {len(words.encode())}\r\n"
        return _head(f"POST {path}", who, side, extra=head + extra.format(**side.kept)) + words

    return step


def _remember(side: Side, name: str, reply: str) -> None:
    """Keep what a browser or a computer would keep of a reply, under the step's name."""
    if found := re.search(r"[?&]state=([\w-]+)", reply):
        side.kept["state"] = found[1]
    if found := re.search(r"__Host-jarvis-chat=([\w-]{43})", reply):
        side.kept[name] = found[1]
    for key in ("device_code", "user_code", "refresh_token", "access_token", "subject"):
        if found := re.search(rf'"{key}": "([^"]+)"', reply):
            side.kept[key] = found[1]
    if (found := re.search(r'"id": "(web-\w+)", (?:[^{}]*)"current": false', reply)) and name:
        side.kept["other browser"] = found[1]
    if found := re.search(r'"id": "([0-9a-f]{16})", "name"', reply):
        side.kept["computer"] = found[1]


def _gone(side: Side) -> Side:
    """Leave a revoked account a computer that is still signed in, and remember its token."""
    store = side.site.computers()
    device, code = store.start("PC", "Linux", "1.0")
    assert store.decide(code, "a session", side.kept["gone profile"], allow=True)
    tokens = store.poll(device)
    assert isinstance(tokens, Tokens)
    side.kept["refresh_token"] = tokens.refresh
    return side


def _pin(side: Side) -> None:
    """Give each account and browser a last visit of its own, so that no list's order is luck."""
    with closing(sqlite3.connect(side.store.file, timeout=5)) as db, db:
        db.execute("UPDATE email_account SET last_seen_at = 1900000000 + rowid")
        db.execute("UPDATE session_browser SET seen = 1900000000 + rowid")


def _alike(words: str) -> str:
    """Take out what differs between runs: secrets, their hashes, and the time to the minute."""

    def from_now(found: re.Match[str]) -> str:
        return f"NOW{round((float(found[0]) - time.time()) / 60):+}"

    for pattern, name in (
        (r"\r\nDate: [^\r]+", ""),
        (r"\b190000000\d\b", "PINNED"),
        (r"web-[0-9a-f]{16}", "BROWSER"),
        (r"(code_challenge|nonce|state)=[\w-]+", r"\1=SECRET"),
        (r'"(?:access_token|refresh_token|device_code)": "[\w-]{43}"', "TOKEN"),
        (r"__Host-[\w-]+=[\w-]{43}", "COOKIE"),
        (r"\b[A-Z]{4}-[A-Z]{4}\b", "CODE"),
        (r'"(id|device)": "[0-9a-f]{16}"', r"\1"),
    ):
        words = re.sub(pattern, name, words)
    return re.sub(r"\b1[78]\d{8}(\.\d+)?\b", from_now, words)


def _google(code: str, **more: str) -> Step:
    return get(
        f"/auth/google/callback?code={code}&state={{state}}",
        more.get("who", ""),
        cookies="__Host-jarvis-google={state}",
    )


def _discord(code: str, who: str = "") -> Step:
    return get(
        f"/auth/callback?state={{state}}&code={code}",
        who,
        cookies="a=b; __Host-jarvis-discord={state}",
    )


GRANT = "urn:ietf:params:oauth:grant-type:device_code"
ALLOW, REVOKE = "/api/access/allow", "/api/access/revoke"
ACCOUNT, DEVICES, PREFS = "/api/accounts/", "/api/devices/", "/api/preferences"
TOKEN = "/device/token"
HANDED_ON = "handed on: "  # marks a step the Python server answers behind the program too
CLOSED = "closed: "  # marks a step asked during maintenance, which turns it away
RENEWAL = {"grant_type": "refresh_token", "refresh_token": "$refresh_token"}

STEPS: list[tuple[str, Step]] = [
    # Who may ask at all.
    ("me, a stranger", get("/api/me")),
    ("me", get("/api/me", "tester")),
    ("me, the owner on the page", get("/api/me", "owner", extra=f"Origin: {PAGE}\r\n")),
    ("me before the terms", get("/api/me", "second")),
    ("me, revoked", get("/api/me", "gone")),
    (HANDED_ON + "me with a chat", get("/api/me?init=1", "tester")),
    (HANDED_ON + "me, damaged settings", get("/api/me", "discord")),
    ("me, two sessions", get("/api/me", "tester", cookies="__Host-jarvis-chat={owner}")),
    ("me, two cookie headers", get("/api/me", "tester", extra="Cookie: a=b\r\n")),
    (
        "me, a quoted cookie",
        get("/api/me", cookies='x; =;  __Host-jarvis-chat = "{tester}" ;__Host-jarvis-chat'),
    ),
    ("me, a cookie of plain http", get("/api/me", cookies="jarvis-chat={tester}")),
    ("me, a short cookie", get("/api/me", cookies="__Host-jarvis-chat=abc")),
    *(
        (f"{path}, {who or 'a stranger'}", get(path, who))
        for path in ("/api/access", "/api/accounts", "/api/usage", "/api/devices")
        for who in ("", "second", "gone", "tester", "owner")
    ),
    ("usage with the status", get("/api/usage?status=1", "tester")),
    ("usage with another query", get("/api/usage?status=2#x", "owner")),
    # Cross-site requests, cookies and bodies.
    (HANDED_ON + "consent from elsewhere", post("/api/consent", {}, "second", origin="https://e")),
    (HANDED_ON + "consent from nowhere", post("/api/consent", {}, "second", origin="")),
    (HANDED_ON + "consent as a list", post("/api/consent", [], "second")),
    (HANDED_ON + "consent, no json", post("/api/consent", "{'a'}", "second")),
    (HANDED_ON + "consent, not a number", post("/api/consent", '{"version": NaN}', "second")),
    (HANDED_ON + "consent, half a letter", post("/api/consent", r'{"a": "\ud800"}', "second")),
    ("consent to old terms", post("/api/consent", {"version": "old"}, "second")),
    ("consent, a stranger", post("/api/consent", {"version": TERMS_VERSION})),
    ("settings before the terms", post(PREFS, {"preferences": {}}, "second")),
    ("consent", post("/api/consent", {"version": TERMS_VERSION}, "second", origin=PAGE)),
    ("me after the terms", get("/api/me", "second")),
    # Settings.
    ("settings", post(PREFS, {"subject": "$subject", "preferences": {"theme": "dark"}}, "second")),
    (
        "more settings",
        post(
            PREFS,
            {"subject": "$subject", "preferences": {"notifications": True, "theme": "light"}},
            "second",
        ),
    ),
    ("settings of another", post(PREFS, {"subject": "x", "preferences": {}}, "second")),
    ("settings of nobody", post(PREFS, {"preferences": {}}, "second")),
    *(
        (f"odd settings {odd}", post(PREFS, {"subject": "$subject", "preferences": odd}, "second"))
        for odd in ({"theme": 1}, {"handsFree": True}, {"notifications": 1}, [], None, "x")
    ),
    ("me with settings", get("/api/me", "second")),
    # Signing in.
    ("start with google", get("/auth/google/start")),
    ("google, not on the list", _google("stranger")),
    ("google, again", _google("stranger")),
    ("start with google 2", get("/auth/google/start?x=1")),
    ("google signs in", _google("tester")),
    ("me, signed in with google", get("/api/me", "google signs in")),
    ("start with google 3", get("/auth/google/start")),
    ("google signs in over a session", _google("tester", who="google signs in")),
    ("the session before", get("/api/me", "google signs in")),
    *(
        step
        for code in ("refused", "moved", "no-json", "replayed", "a%00b", "x" * 2049)
        for step in (
            (f"start for {code[:9]}", get("/auth/google/start")),
            (f"google says {code[:9]}", _google(code)),
        )
    ),
    ("start with discord", get("/auth/start")),
    ("discord, not on the list", _discord("someone")),
    ("allow by id", post(ALLOW, {"provider": "discord", "account": " 1 "}, "owner")),
    ("start with discord 2", get("/auth/start")),
    ("discord signs in", _discord("one")),
    ("me, signed in with discord", get("/api/me", "discord signs in")),
    ("start with discord 3", get("/auth/start")),
    ("discord, unverified", _discord("unverified", "tester")),
    *(
        (
            f"a callback with {query or 'nothing'}, {who or 'a stranger'}",
            get(f"/auth/callback?{query}", who),
        )
        for query in ("", "code=a", "code=a&state=b", "code=a&code=b&state=c", "&" * 9)
        for who in ("", "tester")
    ),
    ("a state without its cookie", get("/auth/start")),
    ("back without its cookie", get("/auth/callback?code=one&state={state}")),
    # Adding another provider.
    ("link to nothing", post("/auth/link", {"provider": "x"}, "tester")),
    ("link the same", post("/auth/link", {"provider": "google"}, "tester")),
    ("link", post("/auth/link", {"provider": "discord"}, "tester")),
    ("linked by another session", _discord("tester2", "owner")),
    ("link again", post("/auth/link", {"provider": "discord"}, "tester")),
    ("linked", _discord("tester2", "tester")),
    ("me, linked", get("/api/me", "tester")),
    ("link a login of another", post("/auth/link", {"provider": "discord"}, "second")),
    ("not linked", _discord("tester2", "second")),
    # The access list.
    *(
        (f"allow {provider} {account}", post(ALLOW, {"provider": provider, "account": account}, by))
        for provider, account, by in (
            ("google", " New@Example.com ", "owner"),
            ("google", "new@example.com", "owner"),
            ("google", "no address", "owner"),
            ("discord", "name#1", "owner"),
            ("x", "1", "owner"),
            (None, "1", "owner"),
            ("google", "me@example.com", "tester"),
        )
    ),
    *(
        (f"revoke {body}", post(REVOKE, body, by))
        for body, by in (
            ({"provider": "google", "id": "no"}, "owner"),
            ({"provider": "google", "account": "nobody@example.com"}, "owner"),
            ({"provider": "discord", "account": "123"}, "owner"),
            ({"provider": "google"}, "owner"),
            ({"provider": "google", "id": OWNER}, "owner"),
            ({"provider": "google", "id": 1, "account": "new@example.com"}, "owner"),
            ({"provider": "google", "id": TESTER}, "tester"),
        )
    ),
    # Computers.
    (HANDED_ON + "a computer with an odd name", post("/device/start", {"name": "é\u202e"})),
    ("a computer asks", post("/device/start", {"name": " My  PC", "system": 1}, origin="")),
    (HANDED_ON + "a computer asks for nothing", post("/device/start", "[]", origin="")),
    ("not yet", post(TOKEN, {"grant_type": GRANT, "device_code": "$device_code"})),
    ("too soon", post(TOKEN, {"grant_type": GRANT, "device_code": "$device_code"})),
    ("no such code", post(TOKEN, {"grant_type": GRANT, "device_code": 1})),
    ("no such grant", post(TOKEN, {"grant_type": "password"})),
    ("which computer", post(DEVICES + "code", {"code": "$user_code"}, "tester")),
    ("no such computer", post(DEVICES + "code", {"code": "BCDF-GHJK"}, "tester")),
    ("allow no such computer", post(DEVICES + "allow", {}, "tester")),
    ("deny a computer", post(DEVICES + "deny", {"code": "$user_code"}, "tester")),
    ("denied", post(TOKEN, {"grant_type": GRANT, "device_code": "$device_code"})),
    ("another computer asks", post("/device/start", {"name": "PC", "version": "1.2"}, origin="")),
    ("allow it", post(DEVICES + "allow", {"code": "$user_code"}, "tester")),
    ("it signs in", post(TOKEN, {"grant_type": GRANT, "device_code": "$device_code"}, origin="")),
    ("devices with it", get("/api/devices", "tester")),
    ("it renews", post(TOKEN, RENEWAL)),
    (CLOSED + "it renews", post(TOKEN, RENEWAL)),
    (CLOSED + "me", get("/api/me", "tester")),
    (CLOSED + "usage", get("/api/usage", "tester")),
    (CLOSED + "revoke it", post(DEVICES + "revoke", {"id": "$computer"}, "tester")),
    ("accounts with it", get("/api/accounts", "owner")),
    (
        "pause it",
        post(ACCOUNT + "pause", {"profile": "$tester profile", "paused": True}, "owner"),
    ),
    (
        "it renews, paused",
        post(TOKEN, RENEWAL),
    ),
    (CLOSED + "it renews, paused", post(TOKEN, RENEWAL)),
    ("revoke it as another", post(DEVICES + "revoke", {"id": "$computer"}, "second")),
    ("revoke nothing", post(DEVICES + "revoke", {}, "tester")),
    ("revoke it", post(DEVICES + "revoke", {"id": "$computer"}, "tester")),
    (
        "it renews, revoked",
        post(TOKEN, RENEWAL),
    ),
    *(
        (f"wrong code {number}", post(DEVICES + "allow", {"code": "BCDFGHJK"}, "second"))
        for number in range(6)
    ),
    ("a computer of someone revoked", lambda side: post(TOKEN, RENEWAL)(_gone(side))),
    ("a third computer asks", post("/device/start", {}, origin="")),
    ("allow the third", post(DEVICES + "allow", {"code": "$user_code"}, "owner")),
    ("the third signs in", post(TOKEN, {"grant_type": GRANT, "device_code": "$device_code"})),
    ("the third renews", post(TOKEN, RENEWAL)),
    (
        "the third signs out",
        post("/device/logout", {}, origin="", extra="Authorization: Bearer {access_token}\r\n"),
    ),
    (
        "the third again",
        post(TOKEN, RENEWAL),
    ),
    ("devices of the tester", get("/api/devices", "tester")),
    ("revoke a browser", post(DEVICES + "revoke", {"id": "$other browser"}, "tester")),
    # The owner's changes.
    *(
        (f"account {what} {body} by {by}", post(ACCOUNT + what, body, by))
        for what, body, by in (
            ("tier", {"profile": "$tester profile", "tier": "T3"}, "owner"),
            ("tier", {"profile": "$tester profile", "tier": "T9"}, "owner"),
            ("tier", {"profile": "profile-x", "tier": "T1"}, "owner"),
            ("tier", {"tier": "T1"}, "owner"),
            ("tier", {"profile": "$tester profile", "tier": "T0"}, "tester"),
            ("pause", {"profile": "$tester profile", "paused": 0}, "owner"),
            ("pause", {"profile": "$tester profile", "paused": False}, "owner"),
            ("reset", {"profile": "$tester profile", "window": "upload"}, "owner"),
            ("reset", {"profile": "$tester profile", "window": "x"}, "owner"),
            ("reset", {"profile": "$tester profile"}, "owner"),
            ("reset-all", {"window": "all"}, "owner"),
            ("reset-all", {"window": "all", "confirm": True, "x": 1}, "owner"),
            ("reset-all", {"window": "five", "confirm": True}, "owner"),
            ("unlink", {"profile": "$tester profile", "computer": 1}, "owner"),
            ("unlink", {"profile": "$tester profile", "computer": None}, "owner"),
            ("unlink", {"profile": "$tester profile"}, "second"),
        )
    ),
    ("access, changed", get("/api/access", "owner")),
    ("revoke the tester", post(REVOKE, {"provider": "google", "id": TESTER}, "owner")),
    ("me, just revoked", get("/api/me", "tester")),
    ("accounts without them", get("/api/accounts", "owner")),
    # Signing out.
    ("sign out", post("/auth/logout", {}, "second")),
    ("sign out again", post("/auth/logout", {}, "second")),
    ("sign out, a stranger", post("/auth/logout", {})),
    ("me, signed out", get("/api/me", "second")),
]


def _kept(root: Path) -> dict[str, str]:
    """Return everything written below a state folder, without what a run makes up."""
    kept: dict[str, str] = {}
    for file in sorted(root.rglob("*")):
        name = re.sub(r"\.bad-.*", ".bad", file.relative_to(root).as_posix())
        if file.suffix == ".sqlite3":
            with closing(sqlite3.connect(file)) as db:
                for (table,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall():
                    rows = db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()  # ruff: ignore[suspicious-sql-string-construction] - a table's own name
                    words = _alike(repr(rows))
                    secret = r"'[0-9a-f]{16}'" if table != "computer" else r"'[0-9a-f]{16,64}'"
                    if table in {
                        "email_session",
                        "session_browser",
                        "session_cookie",
                        "flow",
                        "access",
                        "miss",
                        "pending",
                    }:
                        secret = r"'[0-9a-f]{16,64}'|'[\w-]{64}:[^']*'"
                    kept[f"{name} {table}"] = re.sub(secret, "SECRET", words)
        elif file.is_file() and not name.endswith(("-wal", "-shm")):
            kept[name] = f"{file.stat().st_mode:o} {file.read_text()}"
    return kept


@pytest.mark.parametrize("closed", [False, True], ids=["open", "maintenance"])
def test_every_step_of_an_account_is_the_same_on_both(
    sides: tuple[Side, Side], providers: Providers, *, closed: bool
) -> None:
    assert len(dict(STEPS)) == len(STEPS)
    for side in sides:  # what no reply tells a tester whom the site turns away
        side.kept |= dict.fromkeys(("refresh_token", "computer", "other browser"), "none")
    for name, step in STEPS:
        replies: list[str] = []
        heard: list[list[tuple[str, ...]]] = []
        before = len(sides[1].handed_on)
        for side in sides:
            _pin(side)
            maintenance.switch(side.site.root, closed=closed or name.startswith(CLOSED))
            providers.heard.clear()
            sent = side.send(step(side))
            head, _, body = sent.partition(b"\r\n\r\n")
            length = f"\r\nContent-Length: {len(body)}"  # a time may have a digit less
            assert head.decode().count(length) == 1, name
            reply = sent.decode().replace(length, "")
            _remember(side, name, reply)
            replies.append(reply)
            heard.append([tuple(map(_alike, said)) for said in providers.heard])
        assert _alike(replies[1]) == _alike(replies[0]), name
        assert replies[0].startswith("HTTP/1.1 "), name
        secrets = re.compile(r"code_verifier=[\w-]{64}")
        assert secrets.sub("", repr(heard[1])) == secrets.sub("", repr(heard[0])), name
        was_handed_on = len(sides[1].handed_on) > before
        # Whom a closed site turns away may be told so before the reason to hand it on is met.
        is_turned_away = maintenance.WORDS in replies[0]
        assert is_turned_away == name.startswith(CLOSED) or closed, name
        if not (is_turned_away and name.startswith(HANDED_ON)):
            assert was_handed_on == name.startswith(HANDED_ON), name
    python, rust = (_kept(side.site.root) for side in sides)
    assert rust == python


@pytest.mark.parametrize("is_known", [True, False])
def test_a_provider_must_prove_who_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, is_known: bool
) -> None:
    cert, key = ensure_self_signed_cert(tmp_path / "tls", ("localhost",))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    if is_known:
        monkeypatch.setattr(front.certifi, "where", lambda: str(cert))
    with Providers() as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        url = f"https://localhost:{server.server_address[1]}/google"
        monkeypatch.setattr(GoogleAuth, "exchange_url", url)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with _serving(tmp_path / "rust", rust=True) as side:
            _remember(side, "", side.send(get("/auth/google/start")(side)).decode())
            reply = side.send(_google("tester")(side)).decode()
        server.shutdown()
    assert (len(server.heard), "Location: https://page.example.test/\r\n" in reply) == (
        (1, True) if is_known else (0, False)
    )
    assert is_known or "/?access=retry" in reply


def _sign_in(side: Side, name: str) -> None:
    _remember(side, "", side.send(get("/auth/google/start")(side)).decode())
    _remember(side, name, side.send(_google("tester")(side)).decode())


def _sessions(side: Side, statement: str, *values: object) -> list[tuple[int, ...]]:
    with closing(sqlite3.connect(side.store.file, timeout=5)) as db, db:
        return db.execute(statement, values).fetchall()


def test_a_sign_in_ends_when_it_is_unused_for_fourteen_days(sides: tuple[Side, Side]) -> None:
    lasts = "SELECT expires FROM email_session WHERE token = ?"
    for side in sides:
        _sign_in(side, "session")
        me, key = get("/api/me", "session"), hashlib.sha256(side.kept["session"].encode())
        for ago, is_noted in ((50, False), (61, True)):  # a use is noted once a minute at most
            now = int(time.time())
            _sessions(side, "UPDATE session_browser SET seen = ?", now - ago)
            _sessions(side, "UPDATE email_session SET expires = ?", now + 100)
            if is_noted:
                assert b'"name": "tester' in side.send(me(side))
            else:
                side.send(me(side))  # the first visit only names the browser
                _sessions(side, "UPDATE session_browser SET seen = ?", now - ago)
                _sessions(side, "UPDATE email_session SET expires = ?", now + 100)
                side.send(me(side))
            ((expires,),) = _sessions(side, lasts, key.hexdigest())
            assert expires - now - (14 * 86_400 if is_noted else 100) in {0, 1, 2}
        _sessions(side, "UPDATE email_session SET expires = ?", int(time.time()))
        assert b'"name": null' in side.send(me(side))


@pytest.mark.parametrize("path", ["/api/me", "/api/usage?status=1"])
@pytest.mark.parametrize(
    ("agent", "keeps"),
    [(AGENT, 400), ("Mozilla/5.0 Firefox/140.0", 400), ("CriOS/140 Safari/604.1", 7), ("other", 7)],
)
def test_a_cookie_is_given_again_daily_where_it_then_lasts_longer(
    sides: tuple[Side, Side], path: str, agent: str, keeps: int
) -> None:
    day = 86_400
    for side in sides:
        _sign_in(side, "session")
        ((until,),) = _sessions(side, "SELECT max(until) FROM session_cookie")
        assert until - int(time.time()) - 400 * day in {-2, -1, 0}
        key = hashlib.sha256(side.kept["session"].encode()).hexdigest()
        again = (
            f"Set-Cookie: __Host-jarvis-chat={side.kept['session']}; Path=/; Max-Age=34560000;"
            " HttpOnly; SameSite=Lax; Secure\r\n"
        )
        plain, ask = (
            get(asked, "session")(side).replace(AGENT, agent) for asked in ("/api/usage", path)
        )
        for left, is_given in ((60, False), (0, True), (-5 * day, True)):
            now = int(time.time())
            until = now + (keeps - 1) * day + left
            _sessions(side, "UPDATE session_cookie SET until = ?", until)
            maintenance.switch(side.site.root, closed=True)
            assert "Set-Cookie" not in side.send(ask).decode()  # it is turned away
            maintenance.switch(side.site.root, closed=False)
            assert "Set-Cookie" not in side.send(plain).decode()
            assert (again in side.send(ask).decode()) == is_given
            assert "Set-Cookie" not in side.send(ask).decode()
            ((kept,),) = _sessions(side, "SELECT until FROM session_cookie WHERE token = ?", key)
            assert kept - (now + keeps * day if is_given else until) in {0, 1, 2}
        assert not side.handed_on


def test_accounts_kept_by_an_earlier_version_are_first_for_the_python_server(
    sides: tuple[Side, Side],
) -> None:
    for side in sides:
        _remember(side, "", side.send(get("/auth/google/start")(side)).decode())
        # As a copy kept from before, put in place while the server runs.
        copy = side.store.file.with_name("copy")
        with closing(sqlite3.connect(side.store.file)) as db, closing(sqlite3.connect(copy)) as to:
            db.backup(to)
            to.execute("DROP TABLE session_cookie")
        side.store.file.with_name("before").hardlink_to(side.store.file)
        copy.replace(side.store.file)
        _remember(side, "session", side.send(_google("tester")(side)).decode())
        assert b'"name": "tester' in side.send(get("/api/me", "session")(side))
    assert len(sides[1].handed_on) == 1


def test_one_sign_in_too_many_ends_the_one_unused_longest(sides: tuple[Side, Side]) -> None:
    left: list[list[bool]] = []
    for side in sides:
        names = [f"browser {number}" for number in range(12)]
        for name in names:
            _sign_in(side, name)
        for number, name in enumerate(names):
            key = hashlib.sha256(side.kept[name].encode()).hexdigest()
            expires = int(time.time()) + 1000 - (number or -50)  # the first is in use
            _sessions(side, "UPDATE email_session SET expires = ? WHERE token = ?", expires, key)
        _sign_in(side, "one more")
        names.append("one more")
        left.append([side.store.session(side.kept[name]) is not None for name in names])
    assert left[0] == left[1]
    assert left[0] == [True] * 11 + [False, True]


def test_a_visit_is_noted_once_a_minute(sides: tuple[Side, Side]) -> None:
    ask = get("/api/me", "tester")

    def seen(side: Side) -> list[tuple[int, int, str]]:
        with closing(sqlite3.connect(side.store.file)) as db:
            return db.execute(
                "SELECT a.last_seen_at, b.seen, b.name FROM email_account a"
                " JOIN email_session s ON s.principal = a.principal"
                " JOIN session_browser b ON b.token = s.token WHERE a.profile = ?",
                (side.kept["tester profile"],),
            ).fetchall()

    for side in sides:
        assert b'"consented": true' in side.send(ask(side))
        for ago, is_noted in ((50, False), (61, True)):
            before = int(time.time()) - ago
            with closing(sqlite3.connect(side.store.file, timeout=5)) as db, db:
                db.execute("UPDATE email_account SET last_seen_at = ?", (before,))
                db.execute("UPDATE session_browser SET seen = ?", (before,))
            side.send(ask(side))
            ((account, browser, name),) = seen(side)
            assert name == "Chrome"
            assert (account > before, browser > before) == (is_noted, is_noted)


def test_a_body_that_comes_late_or_not_at_all_is_refused_alike(sides: tuple[Side, Side]) -> None:
    whole = post("/api/consent", {"version": TERMS_VERSION}, "second")

    def ends(side: Side, *, stop: bool) -> bytes:
        with socket.create_connection(("127.0.0.1", side.port), timeout=9) as client:
            client.sendall(whole(side)[:-3].encode())
            if stop:
                client.shutdown(socket.SHUT_WR)
            reply = b""
            while part := client.recv(65536):
                reply += part
        return reply

    with ThreadPoolExecutor(4) as pool:
        asked = [pool.submit(ends, side, stop=stop) for stop in (True, False) for side in sides]
        replies = [one.result() for one in asked]
    assert len(set(replies)) == 1
    assert replies[0].startswith(b"HTTP/1.1 400 ")
    for side in sides:
        assert not side.site.terms().accepted(side.kept["second profile"])


def test_one_computer_signs_in_however_many_ask_both_halves_at_once(
    sides: tuple[Side, Side],
) -> None:
    rust = sides[1]
    store = rust.site.computers()
    for _ in range(4):
        device, code = store.start("PC", "", "")
        assert store.decide(code, "s", rust.kept["tester profile"], allow=True)
        ask = post(TOKEN, {"grant_type": GRANT, "device_code": device})(rust)

        def through_rust(ask: str) -> bool:
            return b"access_token" in rust.send(ask)

        def in_python(device: str) -> bool:
            return not isinstance(store.poll(device), str)

        with ThreadPoolExecutor(12) as pool:
            tries = [
                started
                for _ in range(6)
                for started in (pool.submit(through_rust, ask), pool.submit(in_python, device))
            ]
            assert sum(one.result() for one in tries) == 1
    assert len(store.computers(rust.kept["tester profile"])) == 4


def test_settings_changed_through_both_halves_at_once_are_all_kept(
    sides: tuple[Side, Side],
) -> None:
    rust = sides[1]
    profile = rust.kept["tester profile"]
    folder = rust.site.root / "profiles" / profile
    subject = hashlib.sha256(f"web-ui:{profile}".encode()).hexdigest()[:16]
    switches = [name for name, values in webprefs.CHOICES.items() if True in values]
    for value in (True, False):
        changes = [{name: value} for name in switches]
        with ThreadPoolExecutor(8) as pool:
            for number, chosen in enumerate(changes):
                if number % 2:
                    pool.submit(webprefs.change, folder, chosen)
                else:
                    body = {"subject": subject, "preferences": chosen}
                    pool.submit(rust.send, post(PREFS, body, "tester")(rust))
        assert webprefs.read(folder) == dict.fromkeys(switches, value)


def test_a_sign_out_stops_what_the_session_runs_and_queued(
    sides: tuple[Side, Side], monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped: list[tuple[str, ...]] = []
    dropped: list[tuple[str, ...]] = []
    chat = type(sides[1].site.chat)
    monkeypatch.setattr(
        chat, "stop_session", lambda _chat, profile, key: stopped.append((profile, key))
    )
    monkeypatch.setattr(chat, "stop_profile", lambda _chat, profile: stopped.append((profile,)))
    queues = type(sides[1].site.chat.queues)
    monkeypatch.setattr(
        queues, "drop_session", lambda _queues, root, key: dropped.append((root.name, key))
    )
    monkeypatch.setattr(queues, "clear", lambda _queues, root: dropped.append((root.name,)))
    for side in sides:
        profile, second = side.kept["tester profile"], side.kept["second profile"]
        key = hashlib.sha256(side.kept["tester"].encode()).hexdigest()
        side.send(post("/auth/logout", {}, "tester")(side))
        side.send(post(REVOKE, {"provider": "google", "id": SECOND}, "owner")(side))
        assert stopped == dropped == [(profile, key), (second,)]
        stopped.clear()
        dropped.clear()


def test_a_sign_out_that_fails_half_way_ends_without_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: object) -> None:
        raise OSError

    monkeypatch.setattr(ChatService, "stop_session", broken)
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    for rust in (False, True):
        with _serving(tmp_path / str(rust), rust=rust) as side:
            assert side.send(post("/auth/logout", {}, "tester")(side)) == b""
            assert side.store.session(side.kept["tester"]) is None
        assert side.kept["tester"] not in caplog.text
    python, rust_said = _told(caplog)
    for said in (python, rust_said):
        assert (said["route"], said["level"], said["outcome"]) == (
            "/auth/logout",
            "WARNING",
            "failed",
        )
        assert said["error"]


def _told(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """Return what both halves of a server logged of the requests they answered."""
    lines = [json.loads(line) for line in caplog.text.splitlines()]
    return [
        line for line in lines if line.get("event") in {"web.request.ended", "web.signin.ended"}
    ]


def test_both_servers_log_the_same_of_each_step(
    tmp_path: Path,
    providers: Providers,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    del providers
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    said: list[Counter[tuple[tuple[str, object], ...]]] = []
    compared = ("event", "level", "method", "route", "status", "outcome", "provider", "linking")
    page = "ab" * 16
    with caplog.at_level(logging.DEBUG):
        for rust in (False, True):
            caplog.clear()
            with _serving(tmp_path / str(rust), rust=rust) as side:
                side.kept |= dict.fromkeys(("refresh_token", "computer", "other browser"), "none")
                for name, step in STEPS:
                    _remember(side, name, side.send(step(side)).decode())
                side.send(get("/api/me", extra=f"Jarvis-Request: {page}\r\n")(side))
                assert wait_until(lambda: page in caplog.text)
            named = [line for line in _told(caplog) if line["request"] == page]
            assert [line["route"] for line in named] == ["/api/me"]
            assert named[0]["came_as"] != page  # what it was called before its head was read
            secrets = {kept for name, kept in side.kept.items() if not name.endswith("profile")}
            assert not [kept for kept in secrets if len(kept) > 20 and kept in caplog.text]
            accounts = {who: name for name, who in side.kept.items() if name.endswith("profile")}
            said.append(
                Counter(
                    (
                        ("account", accounts.get(line.get("account", ""), line.get("account"))),
                        *((key, line.get(key)) for key in compared),
                    )
                    for line in _told(caplog)
                )
            )
    python, own = said
    assert own == python
    assert {dict(line)["outcome"] for line in own if ("event", "web.signin.ended") in line} == {
        "ok",
        "refused",
        "failed",
    }


def test_a_store_that_is_missing_or_damaged_is_left_to_the_python_server(
    sides: tuple[Side, Side],
) -> None:
    rust = sides[1]
    usage = rust.site.usage_store().file
    for file in usage.parent.glob(f"{usage.name}*"):
        file.unlink()
    assert b'"used": 0' in rust.send(get("/api/usage", "tester")(rust))
    assert len(rust.handed_on) == 1
    assert b'"used": 0' in rust.send(get("/api/usage", "tester")(rust))
    assert len(rust.handed_on) == 1  # the Python server made it again
    rust.site.terms().file.write_bytes(b"not a database, but long enough to look like one" * 90)
    rust.send(get("/api/usage", "tester")(rust))
    assert len(rust.handed_on) == 2


def test_a_code_allowed_but_not_used_yet_counts_as_a_computer(sides: tuple[Side, Side]) -> None:
    for side in sides:
        profile = side.kept["tester profile"]
        store = side.site.computers()
        said = [
            side.send(
                post(DEVICES + "allow", {"code": store.start("PC", "", "")[1]}, "tester")(side)
            )
            for _ in range(MAX_COMPUTERS + 1)
        ]
        assert [reply.split()[1] for reply in said] == [b"200"] * MAX_COMPUTERS + [b"409"]
        assert not store.computers(profile)


def test_a_sign_in_to_see_something_shared_ends_in_the_python_server(
    sides: tuple[Side, Side],
) -> None:
    for side in sides:
        google = side.site.google
        assert google is not None
        back = replace(google, redirect_uri=SITE + google.callback)
        side.kept["state"] = back.begin("viewer:shared")[1]
        reply = side.send(_google("tester")(side)).decode()
        assert "\r\nLocation: /a/shared\r\n" in reply
        assert "jarvis-chat" not in reply
    assert len(sides[1].handed_on) == 1


def test_a_damaged_file_of_accounts_leaves_them_to_the_python_server(tmp_path: Path) -> None:
    with _serving(tmp_path, rust=True) as side:
        usage = side.site.usage_store().file
        for file in usage.parent.glob(f"{usage.name}*"):
            file.unlink()
        usage.write_bytes(b"not a database, but long enough to look like one" * 90)
        for _ in range(2):  # at its start, and when it starts again after a crash
            assert side.front is not None
            before = side.front.pid
            os.kill(before, signal.SIGKILL)
            assert b"200 OK" in side.send(get("/api/status")(side))
            assert side.front.pid != before
            handed_on = len(side.handed_on)
            assert b'"consented": true' in side.send(get("/api/me", "tester")(side))
            assert len(side.handed_on) == handed_on + 1
    running = front.serve_http(program(), 0, side.site)
    running.server_close()
