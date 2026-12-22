"""Two servers side by side, one behind the Rust program, for tests that compare them."""

import base64
import hashlib
import io
import json
import re
import socket
import sqlite3
import threading
import time
import zipfile
from collections import Counter
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, cast, override
from urllib.parse import parse_qs, urlsplit

import httpx
from front_program import program

from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis_host.webchat.auth import AuthStore, DiscordAuth, GoogleAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.front import FrontServer
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.usage import Spent, UsageStore
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    import pytest

    from jarvis_host.webchat.sandbox import Sandbox

type Line = tuple[tuple[str, object], ...]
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
    site.artifact_store().prepare()  # as the program has it done when it starts
    usage, now = site.usage_store(), time.time()
    replace(usage, clock=lambda: now).record(side.kept["tester profile"], Spent(1234, 56, 1000))
    usage.record_transfer(side.kept["tester profile"], "upload", 5000)
    damaged = site.root / "profiles" / side.kept["discord profile"] / "web-preferences.json"
    damaged.write_text('{"theme": "dark", "version": 9}')
    damaged.chmod(0o600)


@contextmanager
def serving(root: Path, *, rust: bool) -> Generator[Side]:
    """Run one server on accounts of its own, behind the Rust program or not."""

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


@contextmanager
def stand_ins(monkeypatch: pytest.MonkeyPatch) -> Generator[Providers]:
    """Stand in for Google and Discord in both servers."""
    with Providers() as server:
        at = f"http://127.0.0.1:{server.server_address[1]}"
        monkeypatch.setattr(DiscordAuth, "exchange_url", f"{at}/discord")
        monkeypatch.setattr(DiscordAuth, "user_url", f"{at}/me")
        monkeypatch.setattr(GoogleAuth, "exchange_url", f"{at}/google")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server
        finally:
            server.shutdown()


@contextmanager
def both(root: Path) -> Generator[tuple[Side, Side]]:
    """Run the Python server, and one behind the Rust program, with the same accounts."""
    with serving(root / "python", rust=False) as python, serving(root / "rust", rust=True) as rust:
        yield python, rust


type Step = Callable[[Side], str]


def _head(line: str, who: str, side: Side, *, extra: str = "", cookies: str = "") -> str:
    jar = [f"__Host-jarvis-chat={side.kept[who]}"] if who else []
    jar += [cookies] if cookies else []
    cookie = f"Cookie: {'; '.join(jar)}\r\n" if jar else ""
    host = urlsplit(SITE).netloc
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


def remember(side: Side, name: str, reply: str) -> None:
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


def alike(words: str) -> str:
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
        (r'"id": "[\w-]{24}"', "ARTIFACT"),
        (r'(/a/|artifact=|"artifact": ")[\w-]{24}(?![\w-])', r"\1ARTIFACT"),
    ):
        words = re.sub(pattern, name, words)
    return re.sub(r"\b1[78]\d{8}(\.\d+)?\b", from_now, words)


def kept_files(root: Path) -> dict[str, str]:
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
                    words = alike(repr(rows))
                    made_up = r"'[0-9a-f]{16}'" if table != "computer" else r"'[0-9a-f]{16,64}'"
                    if table in {
                        "email_session",
                        "session_browser",
                        "session_cookie",
                        "flow",
                        "access",
                        "miss",
                        "pending",
                    }:
                        made_up = r"'[0-9a-f]{16,64}'|'[\w-]{64}:[^']*'"
                    kept[f"{name} {table}"] = re.sub(made_up, "SECRET", words)
        elif file.is_file() and not name.endswith(("-wal", "-shm")):
            kept[name] = f"{file.stat().st_mode:o} {file.read_text()}"
    return kept


def told(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """Return what both halves of a server logged of the requests they answered."""
    lines = [json.loads(line) for line in caplog.text.splitlines()]
    return [
        line for line in lines if line.get("event") in {"web.request.ended", "web.signin.ended"}
    ]


def alike_lines(side: Side, caplog: pytest.LogCaptureFixture) -> Counter[Line]:
    """Return what was logged of each request, with the same words for the same account."""
    accounts = {who: name for name, who in side.kept.items() if name.endswith("profile")}
    compared = ("event", "level", "method", "route", "status", "outcome", "provider", "linking")
    return Counter(
        (
            ("account", accounts.get(line.get("account", ""), line.get("account"))),
            *((key, line.get(key)) for key in compared),
        )
        for line in told(caplog)
    )


@dataclass
class Workspaces:
    """Folders that stand in for the mounted disks of the accounts."""

    root: Path
    mounted: bool = True
    asked: list[str] = field(default_factory=list[str])

    def mount(self, profile: str) -> Path:
        self.asked.append(profile)
        if not self.mounted:
            raise WorkspaceError
        folder = self.root / profile
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    @staticmethod
    def used(_profile: str) -> int:
        return 4096


@dataclass
class Box:
    """A sandbox, as far as the files need one."""

    workspaces: Workspaces


def lend(side: Side, folder: Path) -> Workspaces:
    """Give the accounts of a server workspaces below `folder`."""
    workspaces = Workspaces(folder)
    side.site.chat.sandbox = cast("Sandbox", Box(workspaces))
    return workspaces


def files_of(side: Side, who: str = "tester") -> Path:
    """Return the workspace of `who`."""
    assert side.site.chat.sandbox is not None
    return side.site.chat.sandbox.workspaces.mount(side.kept[f"{who} profile"])


def reply_of(side: Side, request: str) -> tuple[str, bytes]:
    """Send a request, and return the head and the body of the reply, its chunks put together."""
    head, _, body = side.send(request).partition(b"\r\n\r\n")
    if b"\r\nTransfer-Encoding: chunked" in head:
        whole, left = b"", body
        while True:
            size, _, left = left.partition(b"\r\n")
            if not (length := int(size, 16)):
                assert left == b"\r\n"
                break
            whole += left[:length]
            assert left[length : length + 2] == b"\r\n"
            left = left[length + 2 :]
        body = whole
    elif found := re.search(rb"\r\nContent-Length: (\d+)", head):
        assert len(body) == int(found[1])
    return head.decode("latin-1"), body


def _unzipped(body: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        assert archive.testzip() is None
        return repr(
            [
                (
                    one.filename,
                    one.date_time,
                    one.external_attr,
                    one.compress_type,
                    one.file_size,
                    hashlib.sha256(archive.read(one)).hexdigest(),
                )
                for one in archive.infolist()
            ]
        )


def words_of(side: Side, step: Step) -> str:
    """Return a reply without what differs between runs, a zip as what is in it."""
    head, body = reply_of(side, step(side))
    if "\r\nContent-Type: application/zip" in head:
        said = _unzipped(body)
    elif "\r\nContent-Type: application/json" in head:
        said = re.sub(r'"revision": "[0-9a-f]{64}"', "REVISION", body.decode())
    else:
        said = body.decode("latin-1")
    head = re.sub(r"\r\nContent-Length: \d+", "", head)  # a time may have a digit less
    return alike(f"{head}\r\n\r\n{said}")


def alike_on_both(sides: tuple[Side, Side], name: str, step: Step, *, handed_on: bool) -> str:
    """Take one step on both servers, and return the reply they both gave."""
    before = len(sides[1].handed_on)
    python, rust = (words_of(side, step) for side in sides)
    assert (name, rust) == (name, python)  # so that a failure shows where they differ
    assert python.startswith("HTTP/1.1 "), name
    assert (len(sides[1].handed_on) > before) == handed_on, name
    return python
