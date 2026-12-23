"""The Rust program at Jarvis Web's address: the same answers, and what happens when a half ends."""

import errno
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from front_program import needs_program, program
from waiting import wait_until

from jarvis import logfiles
from jarvis.config import Config, ModelConfig
from jarvis.config_tools import ToolsConfig
from jarvis.config_webchat import WebchatConfig
from jarvis.model import StrataModel
from jarvis_host.cli import doctor
from jarvis_host.webchat import __main__ as entry
from jarvis_host.webchat import front, maintenance, server
from jarvis_host.webchat.auth import AuthStore
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.front import FrontError, FrontServer
from jarvis_host.webchat.pagefiles import ASSETS
from jarvis_host.webchat.profile import SpotifyLink
from jarvis_host.webchat.server import MAX_BODY, Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

SITE = "https://localhost"
HOST = "Host: localhost\r\n"
JSON = "Content-Type: application/json\r\n"
CONSENT = json.dumps({"version": TERMS_VERSION})
LEFT = "/spotify/start"  # what the program leaves to the Python server while `spotify = "python"`


def _site(root: Path, port: int = 0) -> Site:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "m", "status": {"value": "loaded"}}]})

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "k",
        transport=httpx.MockTransport(respond),
    )
    spotify = SpotifyLink("a client", AuthStore(root / "a.sqlite3"), ToolsConfig(spotify="python"))
    loopback = f"http://127.0.0.1:{port}"
    return Site(SITE, root, ChatService(model), loopback=loopback, spotify=spotify)


@contextmanager
def _serving(root: Path, *, rust: bool) -> Generator[Server | FrontServer]:
    backend = Server(0, _site(root))
    backend.site = _site(root, backend.server_address[1])
    running = FrontServer(program(), backend, [backend.socket]) if rust else backend
    with running:
        thread = threading.Thread(target=running.serve_forever, daemon=True)
        thread.start()
        try:
            yield running
        finally:
            running.shutdown()
            thread.join(5)
        assert not thread.is_alive()


@pytest.fixture
def rust(tmp_path: Path) -> Iterator[FrontServer]:
    with _serving(tmp_path, rust=True) as running:
        assert isinstance(running, FrontServer)
        yield running


def _exchange(port: int, *pieces: str | bytes, stop: bool = False) -> bytes:
    """Send a request as it is, piece by piece, and return the reply as it came."""
    reply = bytearray()
    with socket.create_connection(("127.0.0.1", port), timeout=8) as client:
        for number, piece in enumerate(pieces):
            if number:
                time.sleep(0.05)
            client.sendall(piece if isinstance(piece, bytes) else piece.encode())
        if stop:
            client.shutdown(socket.SHUT_WR)
        while part := client.recv(65536):
            reply += part
    return bytes(reply)


def _get(port: int, path: str = "/api/status") -> bytes:
    return _exchange(port, f"GET {path} HTTP/1.1\r\n{HOST}\r\n")


def _post(path: str, body: str = CONSENT, origin: str = SITE, extra: str = "") -> str:
    head = f"POST {path} HTTP/1.1\r\n{HOST}Origin: {origin}\r\n{JSON}{extra}"
    return f"{head}Content-Length: {len(body)}\r\n\r\n{body}"


# Each is the pieces of one request; one that ends in None stops sending and waits for the reply.
REQUESTS: dict[str, tuple[str | bytes | None, ...]] = {
    "status": (f"GET /api/status HTTP/1.1\r\n{HOST}\r\n",),
    "status with a query": (f"GET /api/status?x=1 HTTP/1.1\r\n{HOST}\r\n",),
    "a file for another origin": (f"GET /chat.css HTTP/1.1\r\n{HOST}Origin: {SITE}\r\n\r\n",),
    "a file over loopback": ("GET /mark.svg HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n",),
    "a sign-in's return": (f"GET /?link=failed HTTP/1.1\r\n{HOST}\r\n",),
    "a file and more": (f"GET /mark.svg HTTP/1.1\r\n{HOST}\r\n", "GET / HTTP/1.1\r\n\r\n"),
    "a file asked in pieces": ("GE", "T /mark.svg HT", f"TP/1.1\r\n{HOST}", "\r\n"),
    "a file, then no more": (f"GET /mark.svg HTTP/1.1\r\n{HOST}\r\n", None),
    "another host": ("GET / HTTP/1.1\r\nHost: evil.example.test\r\n\r\n",),
    "a space after the host": ("GET /mark.svg HTTP/1.1\r\nHost: localhost \r\n\r\n",),
    "a tab after the host": ("GET /mark.svg HTTP/1.1\r\nHost: localhost\t\r\n\r\n",),
    "a space and a line feed": ("GET /mark.svg HTTP/1.1\r\nHost: localhost \n\r\n\r\n",),
    "a header after a line feed": ("GET /mark.svg HTTP/1.1\r\nHost: localhost\t\nX-A: 1\r\n\r\n",),
    "two spaces before the host": ("GET /mark.svg HTTP/1.1\r\nHost:  localhost\r\n\r\n",),
    "no host": ("GET / HTTP/1.1\r\n\r\n",),
    "two hosts": (f"GET / HTTP/1.1\r\n{HOST}{HOST}\r\n",),
    "a host of another case": ("GET / HTTP/1.1\r\nHost: CHAT.example.test\r\n\r\n",),
    "lowercase header names": ("GET /mark.svg HTTP/1.1\r\nhost: localhost\r\n\r\n",),
    "head": (f"HEAD / HTTP/1.1\r\n{HOST}\r\n",),
    "put": (f"PUT / HTTP/1.1\r\n{HOST}\r\n",),
    "lowercase method": (f"get / HTTP/1.1\r\n{HOST}\r\n",),
    "options of another": (f"OPTIONS /api/me HTTP/1.1\r\n{HOST}Origin: {SITE}\r\n\r\n",),
    "http 1.0": (f"GET /mark.svg HTTP/1.0\r\n{HOST}\r\n",),
    "http 0.9": ("GET /mark.svg\r\n",),
    "http 2.0": (f"GET / HTTP/2.0\r\n{HOST}\r\n",),
    "no version number": (f"GET / HTTP/x\r\n{HOST}\r\n",),
    "words": ("hello there, how are you\r\n\r\n",),
    "bytes": (bytes(range(256)) + b"\r\n\r\n",),
    "an empty line": ("\r\n", None),
    "nothing": ("", None),
    "half a request line": ("GET /mark.s", None),
    "half a head": (f"GET /mark.svg HTTP/1.1\r\n{HOST}", None),
    "line ends of one byte": ("GET /mark.svg HTTP/1.1\nHost: localhost\n\n", None),
    "two slashes": (f"GET //mark.svg HTTP/1.1\r\n{HOST}\r\n",),
    "a whole address": (f"GET {SITE}/mark.svg HTTP/1.1\r\n{HOST}\r\n",),
    "a path up": (f"GET /../server.py HTTP/1.1\r\n{HOST}\r\n",),
    "an encoded path": (f"GET /%6dark.svg HTTP/1.1\r\n{HOST}\r\n",),
    "an unknown page": (f"GET /nothing HTTP/1.1\r\n{HOST}\r\n",),
    "a folded header": (f"GET / HTTP/1.1\r\n{HOST}X-A: 1\r\n 2\r\n\r\n",),
    "a header without a name": (f"GET / HTTP/1.1\r\n{HOST}: 1\r\n\r\n",),
    "a space before a colon": ("GET / HTTP/1.1\r\nHost : localhost\r\n\r\n",),
    "many headers": (f"GET / HTTP/1.1\r\n{HOST}{'X-A: 1\r\n' * 90}\r\n",),
    "too many headers": (f"GET / HTTP/1.1\r\n{HOST}{'X-A: 1\r\n' * 100}\r\n",),
    "a long address": (f"GET /?{'a' * 60_000} HTTP/1.1\r\n{HOST}\r\n",),
    "a long header": (f"GET / HTTP/1.1\r\n{HOST}X-A: {'a' * 60_000}\r\n\r\n",),
    "expecting to go on": (f"GET / HTTP/1.1\r\n{HOST}Expect: 100-continue\r\n\r\n",),
    "who am I": (f"GET /api/me?init=1 HTTP/1.1\r\n{HOST}\r\n",),
    "chats before the terms": (f"GET /api/chats HTTP/1.1\r\n{HOST}\r\n",),
    "consent from another site": (_post("/api/consent", origin="https://evil.example.test"),),
    "consent to old terms": (_post("/api/consent", json.dumps({"version": "old"})),),
    "consent as text": (_post("/api/consent").replace("application/json", "text/plain"),),
    "consent in two lengths": (_post("/api/consent", extra="Content-Length: 3\r\n"),),
    "consent in chunks": (_post("/api/consent", extra="Transfer-Encoding: chunked\r\n"),),
    "too large a body": (_post("/api/consent", "x" * (MAX_BODY + 1)),),
    "half a body": (_post("/api/consent")[:-5], None),
    "consent, slowly": (_post("/api/consent")[:-9], _post("/api/consent")[-9:]),
    "consent, again": (_post("/api/consent"),),
    "chats after the terms": (f"GET /api/chats HTTP/1.1\r\n{HOST}\r\n",),
    "an unknown action": (_post("/api/nothing"),),
}

# What each gets from the program where Python words it otherwise or is less strict. Zero is no
# answer: the head never ended.
OWN_WORDS = {
    "a space after the host": 200,
    "a tab after the host": 200,
    "a space and a line feed": 400,
    "a header after a line feed": 400,
    "head": 501,
    "put": 501,
    "lowercase method": 400,
    "http 0.9": 400,
    "http 2.0": 505,
    "no version number": 505,
    "words": 400,
    "bytes": 400,
    "an empty line": 400,
    "half a head": 0,
    "line ends of one byte": 400,
    "two slashes": 404,
    "a whole address": 400,
    "a folded header": 400,
    "a header without a name": 400,
    "a space before a colon": 400,
    "expecting to go on": 200,  # nothing is to come, so nobody is told to go on
    "too many headers": 431,
    "a long address": 431,
    "a long header": 431,
    "an unknown action": 404,
}


def _seen(port: int, name: str) -> bytes:
    pieces = [
        piece.replace("PORT", str(port)) if isinstance(piece, str) else piece
        for piece in REQUESTS[name]
        if piece is not None
    ]
    reply = _exchange(port, *pieces, stop=REQUESTS[name][-1] is None)
    return re.sub(rb"\r\nDate: [^\r]+", b"", reply)


@needs_program
def test_every_request_gets_the_same_bytes_from_both(tmp_path: Path) -> None:
    roots = tmp_path / "python", tmp_path / "rust"
    with _serving(roots[0], rust=False) as python, _serving(roots[1], rust=True) as rust:
        ports = python.server_address[1], rust.server_address[1]
        for name in REQUESTS:
            # In order: a later request sees what an earlier one changed.
            ours, theirs = _seen(ports[1], name), _seen(ports[0], name)
            if name not in OWN_WORDS:
                assert ours == theirs, name
                continue
            assert ours != theirs, name
            assert ours.startswith(f"HTTP/1.1 {OWN_WORDS[name]} ".encode() * bool(ours)), name
            assert bool(ours) == bool(OWN_WORDS[name]), name
        for path in ASSETS:
            ours, theirs = (_get(port, path) for port in reversed(ports))
            assert ours == theirs, path
            assert ours.startswith(b"HTTP/1.1 200 OK\r\n")
    kept = [{p.relative_to(root).as_posix() for p in root.rglob("*")} for root in roots]
    # The program makes the site's stores at its start, not at their first use.
    stores = ("artifacts", "devices", "sites", "usage")
    assert kept[1] - kept[0] == {f"{name}.sqlite3" for name in stores}
    assert kept[0] <= kept[1]
    for root in roots:
        with closing(sqlite3.connect(root / "consent.sqlite3")) as db:
            rows = db.execute("SELECT version FROM consent").fetchall()
            assert rows == [(TERMS_VERSION,)]


@pytest.mark.parametrize("line", ["GET /\r\n", "GET /api/me\r\n\r\n"])
def test_a_request_without_a_version_ends_without_an_answer_or_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    with _serving(tmp_path, rust=False) as python:
        assert _exchange(python.server_address[1], line, stop=True) == b""
    assert "Traceback" not in capsys.readouterr().err


@needs_program
@pytest.mark.parametrize(
    ("origin", "page"),
    [
        ("https://chat.example.test", ""),
        ("http://127.0.0.1.example.test", ""),
        ("http://192.168.1.2:8765", ""),
        (SITE, "https://page.example.test"),
    ],
)
def test_the_program_starts_no_site_without_accounts_that_others_can_reach(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, origin: str, page: str
) -> None:
    site = replace(_site(tmp_path), origin=origin, page=page)
    with pytest.raises(FrontError):
        front.serve_http(program(), 0, site)
    assert "Jarvis Web's program listens" not in caplog.text


@needs_program
def test_many_who_ask_for_the_status_cost_one_answer(
    rust: FrontServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[float] = []

    def slow(chat: ChatService, *, closed: bool) -> dict[str, object]:
        assert not closed
        asked.append(time.monotonic())
        time.sleep(0.2)
        return {"line": chat.line("")}

    monkeypatch.setattr(front, "public_status", slow)
    with ThreadPoolExecutor(24) as pool:
        replies = list(pool.map(_get, [rust.port] * 24))
    assert all(b'"running": 0' in reply for reply in replies)
    assert len(asked) <= 4


@needs_program
def test_the_status_says_when_only_the_owner_is_served(rust: FrontServer, tmp_path: Path) -> None:
    assert b'"maintenance": false' in _get(rust.port)
    maintenance.switch(tmp_path, closed=True)
    ends = time.monotonic() + 5  # the program may give an answer it was just told once more
    while b'"maintenance": true' not in (told := _get(rust.port)):
        assert time.monotonic() < ends, told
        time.sleep(0.05)


@needs_program
def test_a_status_the_program_was_not_told_ends_without_an_answer(
    rust: FrontServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_chat: ChatService, *, closed: bool) -> dict[str, object]:
        assert not closed
        raise OSError

    monkeypatch.setattr(front, "public_status", broken)
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    assert _get(rust.port) == b""


@needs_program
def test_a_program_that_is_killed_starts_again_and_refuses_no_one(rust: FrontServer) -> None:
    before = rust.pid
    os.kill(before, signal.SIGKILL)
    assert b'"online": true' in _get(rust.port)  # at once: it waits for the new one
    assert b"terms" in _get(rust.port, "/api/me")
    assert rust.pid != before


@needs_program
def test_after_too_many_crashes_the_python_server_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(front, "CRASHES", 2)
    with _serving(tmp_path, rust=True) as running:
        assert isinstance(running, FrontServer)
        for _ in range(2):
            pid = running.pid
            os.kill(pid, signal.SIGKILL)
            assert b'"online": true' in _get(running.port)
        time.sleep(0.1)
        assert not Path(f"/proc/{running.pid}").exists()
        assert b'"online": true' in _get(running.port)


@needs_program
def test_after_too_many_crashes_https_is_served_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis_host.webchat.transport import ensure_self_signed_cert  # ruff: ignore[import-outside-top-level] - this test alone needs it

    monkeypatch.setattr(front, "CRASHES", 1)
    cert, key = ensure_self_signed_cert(tmp_path / "tls")
    site = Site("", tmp_path, _site(tmp_path).chat)
    with front.serve_https(program(), 0, site, cert, key) as running:
        thread = threading.Thread(target=running.serve_forever, daemon=True)
        thread.start()
        os.kill(running.pid, signal.SIGKILL)
        thread.join(1)
        transport = httpx.HTTPTransport(verify=False, http2=True, retries=5)
        with httpx.Client(transport=transport, trust_env=False) as client:
            reply = client.get(f"https://127.0.0.1:{running.port}/api/status")
        assert reply.json()["online"] is True
        running.shutdown()
        thread.join(5)
        assert not thread.is_alive()


@needs_program
def test_a_program_that_no_socket_can_be_made_for_is_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object) -> None:
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    with _serving(tmp_path, rust=True) as running:
        assert isinstance(running, FrontServer)
        monkeypatch.setattr(front.socket, "socketpair", full)
        os.kill(running.pid, signal.SIGKILL)
        assert b'"online": true' in _get(running.port)


@needs_program
def test_a_status_without_a_thread_to_tell_it_keeps_nobody_waiting(
    rust: FrontServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = threading.Thread.start

    def none_left(thread: threading.Thread) -> None:
        if thread.name == "jarvis-web-answer":
            raise RuntimeError
        start(thread)

    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", none_left)
        for _ in range(2):
            assert _get(rust.port) == b""
    assert b'"online": true' in _get(rust.port)


@needs_program
def test_no_program_started_meanwhile_gets_a_request(
    rust: FrontServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept: list[bool] = []
    take = Server.process_request

    def note(self: Server, request: socket.socket, client: tuple[str, int]) -> None:
        kept.append(request.get_inheritable())
        take(self, request, client)

    monkeypatch.setattr(Server, "process_request", note)
    _get(rust.port, LEFT)
    assert kept == [False]


@needs_program
def test_a_request_has_one_id_in_the_program_and_behind_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))

    def told(name: str) -> list[dict[str, Any]]:
        said = [json.loads(line) for line in caplog.text.splitlines()]
        return [line for line in said if line.get("event") == name]

    page = "ab" * 16
    with (
        caplog.at_level(logging.DEBUG),
        _serving(tmp_path, rust=True) as running,
    ):
        port = running.server_address[1]
        _get(port, LEFT)
        _exchange(port, f"GET {LEFT} HTTP/1.1\r\n{HOST}Jarvis-Request: {page}\r\n\r\n")
        _get(port, "/mark.svg")
        assert wait_until(lambda: len(told("front.request.ended")) == 3)

    (started,) = told("program.started")
    assert (started["process"], started["log_level"]) == ("jarvis-web", "DEBUG")
    first, second, own = told("front.request.ended")
    assert {line["outcome"] for line in (first, second, own)} == {"ok"}
    behind, named = told("web.request.ended")
    assert behind["request"] == first["request"]
    assert "came_as" not in behind
    assert (named["request"], named["came_as"]) == (page, second["request"])


@needs_program
@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (b"", "no-reply"),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nabc", "reply-cut"),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc", None),
    ],
)
def test_a_reply_that_breaks_off_is_a_failure_in_the_programs_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    reply: bytes,
    error: str | None,
) -> None:
    class Broken(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.wfile.write(reply)

    monkeypatch.setattr(server, "Handler", Broken)
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    with caplog.at_level(logging.DEBUG), _serving(tmp_path, rust=True) as running:
        assert _get(running.server_address[1], LEFT) == reply  # as it came
        assert wait_until(lambda: "front.request.ended" in caplog.text)

    said = [json.loads(line) for line in caplog.text.splitlines()]
    (ended,) = (line for line in said if line.get("event") == "front.request.ended")
    level, outcome = ("WARNING", "failed") if error else ("DEBUG", "ok")
    assert (ended["level"], ended["outcome"], ended.get("error")) == (level, outcome, error)


@needs_program
def test_a_stop_signal_alone_does_not_end_the_program(rust: FrontServer) -> None:
    # systemd sends it to both at once, and the Python server still has pages to tell.
    pid = rust.pid
    for sent in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        os.kill(pid, sent)
    assert b'"online": true' in _get(rust.port)
    assert rust.pid == pid


@needs_program
def test_the_program_ends_when_the_python_server_is_killed(tmp_path: Path) -> None:
    script = (
        "import sys; from pathlib import Path; sys.path.insert(0, 'tests')\n"
        "import test_webchat_front as t\n"
        "with t._serving(Path(sys.argv[1]), rust=True) as running:\n"
        "    print(running.pid, flush=True); sys.stdin.read()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        cwd=Path(__file__).parents[1],
        env={**os.environ, "JARVIS_WEB_PROGRAM": str(program())},
    ) as python:
        assert python.stdout is not None
        pid = int(python.stdout.readline())
        assert Path(f"/proc/{pid}").exists()
        python.kill()
    deadline = time.monotonic() + 4
    while Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not Path(f"/proc/{pid}").exists()


@needs_program
def test_a_reply_already_written_still_arrives_after_a_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    size = 200_000  # what the sockets hold, so all of it is written before the stop
    written = threading.Event()

    class Body(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.wfile.write(b"x" * size)
            written.set()

    monkeypatch.setattr(server, "Handler", Body)
    with _serving(tmp_path, rust=True) as running:
        port = running.server_address[1]
        with socket.create_connection(("127.0.0.1", port), timeout=8) as client:
            client.sendall(f"GET {LEFT} HTTP/1.1\r\n{HOST}\r\n".encode())
            assert written.wait(5)
            threading.Thread(target=running.shutdown, daemon=True).start()
            time.sleep(0.2)
            taken = 0
            while part := client.recv(65536):
                taken += len(part)
        assert taken == size


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize(
    ("body", "why"),
    [
        (None, "there is no program at"),
        ("exit 1", "does not run"),
        ("echo jarvis-web 0.1.0 protocol 0", "built from another version"),
        ("echo something else", "built from another version"),
    ],
)
def test_without_a_usable_program_the_python_server_serves(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, body: str | None, why: str
) -> None:
    path = tmp_path / "jarvis-web"
    if body is not None:
        _script(path, body)
    assert why in front.problem(path)
    with pytest.raises(FrontError, match=why):
        front.serve_http(path, 0, _site(tmp_path))
    settings = WebchatConfig(program=str(path))
    with entry.listener(0, _site(tmp_path), None, settings) as running:
        assert isinstance(running, Server)
    said = caplog.text
    assert "The Python server holds the address" in said
    assert why in said
    assert str(tmp_path) not in said


def test_the_logs_a_worker_once_wrote_itself_are_kept_as_long_as_others(tmp_path: Path) -> None:
    (tmp_path / "disk").mkdir()
    (tmp_path / "profiles").symlink_to(tmp_path / "disk")
    logs = tmp_path / "disk" / "someone" / "state" / "jarvis" / "logs"
    today = datetime.now().astimezone().date()
    yesterday, old = ((today - timedelta(days)).isoformat() for days in (1, 8))
    for day in (old, yesterday):
        (logs / day).mkdir(parents=True)
        (logs / day / "00-00-00-web.jsonl").write_text("{}\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "2026-01-01").mkdir(parents=True)
    linked = tmp_path / "disk" / "other" / "state" / "jarvis"
    linked.mkdir(parents=True)
    (linked / "logs").symlink_to(elsewhere)

    entry.forget_worker_logs(tmp_path / "profiles", 7)

    assert [day.name for day in logs.iterdir()] == [yesterday]
    assert (elsewhere / "2026-01-01").exists()


def test_the_program_is_named_by_its_whole_path_and_told_nothing_of_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOMETHING_OF_THE_SERVER", "1")
    says = f'[ -z "$SOMETHING_OF_THE_SERVER" ] && echo jarvis-web 0.1.0 protocol {front.PROTOCOL}'
    path = _script(tmp_path / "jarvis-web", says)
    assert not front.problem(path)
    monkeypatch.chdir(tmp_path)
    for name in ("jarvis-web", "./jarvis-web", "~nobody-by-this-name/jarvis-web"):
        with pytest.raises(ValueError, match="whole path"):
            WebchatConfig(program=name)
    assert (
        front.program(WebchatConfig(program="~/bin/jarvis-web")) == Path.home() / "bin/jarvis-web"
    )


def test_the_python_server_serves_alone_when_it_is_chosen(tmp_path: Path) -> None:
    site = _site(tmp_path)
    with entry.listener(0, site, None, WebchatConfig(server="python")) as running:
        assert isinstance(running, Server)
        # From its start on, not from when somebody first asks for an artifact.
        with closing(sqlite3.connect(site.root / "artifacts.sqlite3")) as db:
            assert db.execute("SELECT count(*) FROM built_since").fetchone() == (1,)


def test_without_a_setting_the_program_is_the_one_of_the_checkout() -> None:
    assert front.program(WebchatConfig()) == front.BUILT
    assert front.BUILT.parents[2] == Path(__file__).parents[1] / "host-rs"


@needs_program
def test_the_program_holds_the_address_unless_python_is_chosen(tmp_path: Path) -> None:
    assert not front.problem(program())
    settings = WebchatConfig(program=str(program()))
    with entry.listener(0, _site(tmp_path), None, settings) as running:
        assert isinstance(running, FrontServer)


def test_doctor_says_whether_the_program_can_hold_the_address(tmp_path: Path) -> None:
    path = _script(tmp_path / "jarvis-web", f"echo jarvis-web 0.1.0 protocol {front.PROTOCOL}")
    cfg = Config(webchat=WebchatConfig(server="rust", start="python", program=str(path)))
    assert doctor.web_program_check(cfg) == ([(True, "Jarvis Web's Rust program", "")], [])
    _script(path, "echo jarvis-web 0.1.0 protocol 0")
    ((ok, what, fix),), notes = doctor.web_program_check(cfg)
    assert not ok
    assert "another version of Jarvis, so Jarvis Web answers no message" in what
    assert "run cargo build --release" in fix
    assert str(path) in fix  # where the new one goes, as it lies in no checkout
    assert not notes
    path.unlink()
    ((ok, what, _),), notes = doctor.web_program_check(cfg)
    assert not ok
    assert what.startswith("Jarvis Web's Rust program: there is no program at")
    assert what.endswith("so Jarvis Web answers no message")
    assert not notes
    alone = Config(webchat=WebchatConfig(server="python"))
    ((ok, what, fix),), notes = doctor.web_program_check(alone)
    assert not ok
    assert what == '`[webchat] server` is "python", so Jarvis Web answers no message'
    assert 'server = "rust"' in fix
    assert not notes


@needs_program
def test_a_request_that_came_without_its_socket_ends_nothing(
    rust: FrontServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    receive = socket.recv_fds
    lost: list[int] = []

    def none_left(*args: object, **more: object) -> tuple[bytes, list[int], int, object]:
        said, sockets, flags, address = receive(*args, **more)  # ty: ignore[invalid-argument-type] - as it was called
        if sockets and not lost:
            lost.extend(sockets)
            os.close(sockets.pop())
        return said, sockets, flags, address

    monkeypatch.setattr(front.socket, "recv_fds", none_left)
    replies = [_get(rust.port, LEFT) for _ in range(3)]
    assert lost
    assert replies.count(b"") == 1
    assert sum(b"Spotify" in reply for reply in replies) == 2
