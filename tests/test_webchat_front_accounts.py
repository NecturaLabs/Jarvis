"""Accounts through the Rust program: what each answers, asks a provider and keeps is the same."""

import hashlib
import logging
import os
import re
import signal
import socket
import sqlite3
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import TYPE_CHECKING

import pytest
from front_program import needs_program, program
from front_sides import (
    AGENT,
    OWNER,
    PAGE,
    TESTER,
    Line,
    Providers,
    Side,
    Step,
    alike,
    alike_lines,
    both,
    get,
    kept_files,
    post,
    remember,
    serving,
    stand_ins,
    told,
)
from waiting import wait_until

from jarvis import logfiles
from jarvis_host.webchat import front, maintenance, webprefs
from jarvis_host.webchat.auth import GoogleAuth
from jarvis_host.webchat.devices import MAX_COMPUTERS, Tokens
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.transport import ensure_self_signed_cert

if TYPE_CHECKING:
    from collections import Counter
    from collections.abc import Generator
    from pathlib import Path

pytestmark = needs_program


@pytest.fixture
def providers(monkeypatch: pytest.MonkeyPatch) -> Generator[Providers]:
    with stand_ins(monkeypatch) as server:
        yield server


@pytest.fixture
def sides(tmp_path: Path, providers: Providers) -> Generator[tuple[Side, Side]]:
    del providers
    with both(tmp_path) as servers:
        yield servers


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
    """Give each account, browser and computer times of its own, so that no list's order is luck.

    The clock counts whole seconds: one may end between two steps of one side and not the other's.
    """
    with closing(sqlite3.connect(side.store.file, timeout=5)) as db, db:
        db.execute("UPDATE email_account SET last_seen_at = 1900000000 + rowid")
        # 0 says that a time is not known.
        db.execute("UPDATE email_account SET joined_at = 1900000000 + rowid WHERE joined_at > 0")
        db.execute(
            "UPDATE email_account SET last_activity_at = 1900000000 + rowid"
            " WHERE last_activity_at > 0"
        )
        db.execute("UPDATE session_browser SET seen = 1900000000 + rowid")
    computers = side.site.computers()
    computers.computers()  # makes the tables
    with closing(sqlite3.connect(computers.file, timeout=5)) as db, db:
        db.execute("UPDATE computer SET seen = 1900000000 + rowid")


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
CLOSED = "closed: "  # marks a step asked during maintenance, which turns it away
RENEWAL = {"grant_type": "refresh_token", "refresh_token": "$refresh_token"}

STEPS: list[tuple[str, Step]] = [
    # Who may ask at all.
    ("me, a stranger", get("/api/me")),
    ("me", get("/api/me", "tester")),
    ("me, the owner on the page", get("/api/me", "owner", extra=f"Origin: {PAGE}\r\n")),
    ("me before the terms", get("/api/me", "second")),
    ("me, revoked", get("/api/me", "gone")),
    ("me with a chat", get("/api/me?init=1", "tester")),
    ("me, damaged settings", get("/api/me", "discord")),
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
    ("consent from elsewhere", post("/api/consent", {}, "second", origin="https://e")),
    ("consent from nowhere", post("/api/consent", {}, "second", origin="")),
    ("consent as a list", post("/api/consent", [], "second")),
    ("consent, no json", post("/api/consent", "{'a'}", "second")),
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
    ("a computer with an odd name", post("/device/start", {"name": "é\u202e"})),
    ("a computer asks", post("/device/start", {"name": " My  PC", "system": 1}, origin="")),
    ("a computer asks for nothing", post("/device/start", "[]", origin="")),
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
        for side in sides:
            _pin(side)
            maintenance.switch(side.site.root, closed=closed or name.startswith(CLOSED))
            providers.heard.clear()
            sent = side.send(step(side))
            head, _, body = sent.partition(b"\r\n\r\n")
            length = f"\r\nContent-Length: {len(body)}"  # a time may have a digit less
            assert head.decode().count(length) == 1, name
            reply = sent.decode().replace(length, "")
            remember(side, name, reply)
            replies.append(reply)
            heard.append([tuple(map(alike, said)) for said in providers.heard])
        assert alike(replies[1]) == alike(replies[0]), name
        assert replies[0].startswith("HTTP/1.1 "), name
        secrets = re.compile(r"code_verifier=[\w-]{64}")
        assert secrets.sub("", repr(heard[1])) == secrets.sub("", repr(heard[0])), name
        assert not sides[1].handed_on, name
        is_turned_away = maintenance.WORDS in replies[0]
        assert is_turned_away == name.startswith(CLOSED) or closed, name
    python, rust = (kept_files(side.site.root) for side in sides)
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
        with serving(tmp_path / "rust", rust=True) as side:
            remember(side, "", side.send(get("/auth/google/start")(side)).decode())
            reply = side.send(_google("tester")(side)).decode()
        server.shutdown()
    assert (len(server.heard), "Location: https://page.example.test/\r\n" in reply) == (
        (1, True) if is_known else (0, False)
    )
    assert is_known or "/?access=retry" in reply


def _sign_in(side: Side, name: str) -> None:
    remember(side, "", side.send(get("/auth/google/start")(side)).decode())
    remember(side, name, side.send(_google("tester")(side)).decode())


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


def test_accounts_kept_by_an_earlier_version_are_brought_up_to_date(
    sides: tuple[Side, Side],
) -> None:
    for side in sides:
        remember(side, "", side.send(get("/auth/google/start")(side)).decode())
        # As a copy kept from before, put in place while the server runs.
        copy = side.store.file.with_name("copy")
        with closing(sqlite3.connect(side.store.file)) as db, closing(sqlite3.connect(copy)) as to:
            db.backup(to)
            to.execute("DROP TABLE session_cookie")
        side.store.file.with_name("before").hardlink_to(side.store.file)
        copy.replace(side.store.file)
        remember(side, "session", side.send(_google("tester")(side)).decode())
        assert b'"name": "tester' in side.send(get("/api/me", "session")(side))
    assert not sides[1].handed_on


def test_one_sign_in_too_many_ends_the_one_unused_longest(sides: tuple[Side, Side]) -> None:
    left: list[list[bool]] = []
    for side in sides:
        names = [f"browser {number}" for number in range(12)]
        for name in names:
            _sign_in(side, name)
        now = int(time.time())  # once: a second that passed between two would make them equal
        for number, name in enumerate(names):
            key = hashlib.sha256(side.kept[name].encode()).hexdigest()
            expires = now + 1000 - (number or -50)  # the first is in use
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


def test_the_page_from_elsewhere_reads_files_and_may_ask_first(sides: tuple[Side, Side]) -> None:
    host, first = "Host: chat.example.test\r\n", "Access-Control-Request-Method: POST\r\n"
    asked = [("GET", "/chat.css", PAGE, ""), ("GET", "/chat.css", f"{PAGE}.", "")]
    asked += [
        ("OPTIONS", path, origin, first)
        for path in ("/api/me", "/chat.css", "/nothing")
        for origin in (PAGE, f"{PAGE}.", "null", "https://chat.example.test")
    ]
    for method, path, origin, more in asked:
        request = f"{method} {path} HTTP/1.1\r\n{host}Origin: {origin}\r\n{more}\r\n"
        python, ours = (re.sub(rb"\r\nDate: [^\r]+", b"", side.send(request)) for side in sides)
        assert ours == python, request
        assert (f"Allow-Origin: {PAGE}\r\n".encode() in ours) == (origin == PAGE), request
    # The space after a value is none of it (RFC 9110, section 5.5).
    spaced = sides[1].send(f"GET /chat.css HTTP/1.1\r\n{host}Origin: {PAGE} \r\n\r\n")
    assert f"Allow-Origin: {PAGE}\r\n".encode() in spaced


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


def test_a_change_that_fails_half_way_ends_without_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    for rust in (False, True):
        with serving(tmp_path / str(rust), rust=rust) as side:
            for left in side.site.root.glob("devices.sqlite3*"):
                left.unlink()
            (side.site.root / "devices.sqlite3").write_bytes(b"no database" * 1000)
            step = post(REVOKE, {"provider": "google", "id": TESTER}, "owner")
            assert side.send(step(side)) == b""
            assert side.store.session(side.kept["tester"]) is None
        assert side.kept["tester"] not in caplog.text
    python, rust_said = told(caplog)
    for said in (python, rust_said):
        assert (said["route"], said["level"], said["outcome"]) == (REVOKE, "WARNING", "failed")
        assert said["error"]


def test_both_servers_log_the_same_of_each_step(
    tmp_path: Path,
    providers: Providers,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    del providers
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    said: list[Counter[Line]] = []
    page = "ab" * 16
    with caplog.at_level(logging.DEBUG):
        for rust in (False, True):
            caplog.clear()
            with serving(tmp_path / str(rust), rust=rust) as side:
                side.kept |= dict.fromkeys(("refresh_token", "computer", "other browser"), "none")
                for name, step in STEPS:
                    remember(side, name, side.send(step(side)).decode())
                side.send(get("/api/me", extra=f"Jarvis-Request: {page}\r\n")(side))
                assert wait_until(lambda: page in caplog.text)
            named = [line for line in told(caplog) if line["request"] == page]
            assert [line["route"] for line in named] == ["/api/me"]
            assert named[0]["came_as"] != page  # what it was called before its head was read
            secrets = {kept for name, kept in side.kept.items() if not name.endswith("profile")}
            assert not [kept for kept in secrets if len(kept) > 20 and kept in caplog.text]
            said.append(alike_lines(side, caplog))
    python, own = said
    assert own == python
    assert {dict(line)["outcome"] for line in own if ("event", "web.signin.ended") in line} == {
        "ok",
        "refused",
        "failed",
    }


def test_a_store_that_is_missing_is_made_again_and_a_damaged_one_ends_the_answer(
    sides: tuple[Side, Side],
) -> None:
    made: list[list[tuple[int, ...]]] = []
    for side in sides:
        usage = side.site.usage_store().file
        for file in usage.parent.glob(f"{usage.name}*"):
            file.unlink()
        for _ in range(2):
            assert b'"used": 0' in side.send(get("/api/usage", "tester")(side))
        assert usage.stat().st_mode & 0o777 == 0o600
        with closing(sqlite3.connect(usage)) as db:
            made.append(sorted(db.execute("SELECT name, sql FROM sqlite_master")))
        damaged = b"not a database, but long enough to look like one" * 90
        side.site.terms().file.write_bytes(damaged)
        assert side.send(get("/api/usage", "tester")(side)) == b""
        assert side.site.terms().file.read_bytes() == damaged
    assert made[1] == made[0]
    assert not sides[1].handed_on


@pytest.mark.parametrize(
    "body",
    [
        '{"version": NaN, "voice": "\ud800"}',
        '{"voice": "\\ud800"}',
        "\ufeff{}",
    ],
    ids=["no number", "half a letter", "a mark first"],
)
def test_json_that_only_python_reads_is_refused_and_changes_nothing(
    sides: tuple[Side, Side], body: str
) -> None:
    rust = sides[1]
    body = body.encode("utf-8", "replace").decode()
    rust.send(get("/api/me", "tester")(rust))  # which notes the browser of the session
    before = kept_files(rust.site.root)
    for path in ("/api/consent", "/api/profile", "/api/memories/forget", "/api/notes/forget"):
        said = rust.send(post(path, body, "tester")(rust)).decode()
        assert said.startswith("HTTP/1.1 400 "), path
        assert '{"error": "Invalid request."}' in said, path
    said = rust.send(post("/api/files/create", body, "tester")(rust)).decode()
    assert said.startswith("HTTP/1.1 400 ")
    assert '{"error": "Invalid workspace upload."}' in said
    assert kept_files(rust.site.root) == before
    assert not rust.handed_on


def test_a_body_whose_kind_is_said_twice_is_refused(sides: tuple[Side, Side]) -> None:
    """Python goes by the first, and what stands before it may go by the other."""
    rust = sides[1]
    twice = post("/api/profile", {}, "tester", extra="Content-Type: text/plain\r\n")
    assert rust.send(twice(rust)).startswith(b"HTTP/1.1 400 ")
    assert not rust.handed_on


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


def test_a_damaged_file_costs_only_what_needs_it(tmp_path: Path) -> None:
    with serving(tmp_path, rust=True) as side:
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
            assert b'"consented": true' in side.send(get("/api/me", "tester")(side))
            assert side.send(get("/api/usage", "tester")(side)) == b""
        assert not side.handed_on
    running = front.serve_http(program(), 0, side.site)
    running.server_close()
