"""Jarvis Web at its address: what requests of every kind get, and which program serves them."""

import json
import re
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
from front_server import Server, needs_program
from frozen import held

from jarvis.config import Config, ModelConfig
from jarvis.config_webchat import WebchatConfig
from jarvis.model import StrataModel
from jarvis_host.cli import doctor
from jarvis_host.webchat import front, maintenance
from jarvis_host.webchat import program as web
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.pagefiles import ASSETS
from jarvis_host.webchat.server import MAX_BODY, Site
from jarvis_host.webchat.terms import TERMS_VERSION

if TYPE_CHECKING:
    from collections.abc import Iterator

# `_exchange` says for PORT where the server is.
SITE = "http://127.0.0.1:PORT"
HOST = "Host: 127.0.0.1:PORT\r\n"
JSON = "Content-Type: application/json\r\n"
CONSENT = json.dumps({"version": TERMS_VERSION})


def _site(root: Path) -> Site:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "m", "status": {"value": "loaded"}}]})

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "k",
        transport=httpx.MockTransport(respond),
    )
    return Site("", root, ChatService(model))


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    with Server(0, _site(tmp_path)) as running:
        yield running.start()


def _exchange(port: int, *pieces: str | bytes, stop: bool = False) -> bytes:
    """Send a request as it is, piece by piece, and return the reply as it came."""
    reply = bytearray()
    with socket.create_connection(("127.0.0.1", port), timeout=8) as client:
        for number, piece in enumerate(pieces):
            if number:
                time.sleep(0.05)
            sent = piece if isinstance(piece, bytes) else piece.encode()
            client.sendall(sent.replace(b"PORT", str(port).encode()))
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
    "a space after the host": ("GET /mark.svg HTTP/1.1\r\nHost: 127.0.0.1:PORT \r\n\r\n",),
    "a tab after the host": ("GET /mark.svg HTTP/1.1\r\nHost: 127.0.0.1:PORT\t\r\n\r\n",),
    "a space and a line feed": ("GET /mark.svg HTTP/1.1\r\nHost: 127.0.0.1:PORT \n\r\n\r\n",),
    "a header after a line feed": (
        "GET /mark.svg HTTP/1.1\r\nHost: 127.0.0.1:PORT\t\nX-A: 1\r\n\r\n",
    ),
    "two spaces before the host": ("GET /mark.svg HTTP/1.1\r\nHost:  127.0.0.1:PORT\r\n\r\n",),
    "no host": ("GET / HTTP/1.1\r\n\r\n",),
    "two hosts": (f"GET / HTTP/1.1\r\n{HOST}{HOST}\r\n",),
    "a host of another case": ("GET / HTTP/1.1\r\nHost: CHAT.example.test\r\n\r\n",),
    "lowercase header names": ("GET /mark.svg HTTP/1.1\r\nhost: 127.0.0.1:PORT\r\n\r\n",),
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
    "line ends of one byte": ("GET /mark.svg HTTP/1.1\nHost: 127.0.0.1:PORT\n\n", None),
    "two slashes": (f"GET //mark.svg HTTP/1.1\r\n{HOST}\r\n",),
    "a whole address": (f"GET {SITE}/mark.svg HTTP/1.1\r\n{HOST}\r\n",),
    "a path up": (f"GET /../server.py HTTP/1.1\r\n{HOST}\r\n",),
    "an encoded path": (f"GET /%6dark.svg HTTP/1.1\r\n{HOST}\r\n",),
    "an unknown page": (f"GET /nothing HTTP/1.1\r\n{HOST}\r\n",),
    "a folded header": (f"GET / HTTP/1.1\r\n{HOST}X-A: 1\r\n 2\r\n\r\n",),
    "a header without a name": (f"GET / HTTP/1.1\r\n{HOST}: 1\r\n\r\n",),
    "a space before a colon": ("GET / HTTP/1.1\r\nHost : 127.0.0.1:PORT\r\n\r\n",),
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
    pieces = [piece for piece in REQUESTS[name] if piece is not None]
    reply = _exchange(port, *pieces, stop=REQUESTS[name][-1] is None)
    reply = re.sub(rb"\r\nDate: [^\r]+", b"", reply)
    return reply.replace(b"127.0.0.1:%d" % port, b"127.0.0.1:PORT")


@needs_program
def test_every_request_gets_the_same_bytes_from_both(server: Server, tmp_path: Path) -> None:
    for name in REQUESTS:
        # In order: a later request sees what an earlier one changed.
        reply = _seen(server.port, name)
        held(name, reply)
        if name in OWN_WORDS:
            assert reply.startswith(f"HTTP/1.1 {OWN_WORDS[name]} ".encode() * bool(reply)), name
            assert bool(reply) == bool(OWN_WORDS[name]), name
    for path in ASSETS:
        assert _get(server.port, path).startswith(b"HTTP/1.1 200 OK\r\n")
    # The program makes the site's stores at its start, not at their first use.
    stores = ("artifacts", "consent", "devices", "sites", "usage")
    assert {p.name for p in tmp_path.glob("*.sqlite3")} >= {f"{name}.sqlite3" for name in stores}
    with closing(sqlite3.connect(tmp_path / "consent.sqlite3")) as db:
        rows = db.execute("SELECT version FROM consent").fetchall()
        assert rows == [(TERMS_VERSION,)]


@needs_program
def test_many_who_ask_for_the_status_cost_one_answer(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[float] = []

    def slow(chat: ChatService, *, closed: bool) -> dict[str, object]:
        assert not closed
        asked.append(time.monotonic())
        time.sleep(0.2)
        return {"line": chat.line("")}

    monkeypatch.setattr(front, "public_status", slow)
    with ThreadPoolExecutor(24) as pool:
        replies = list(pool.map(_get, [server.port] * 24))
    assert all(b'"running": 0' in reply for reply in replies)
    assert len(asked) <= 4


@needs_program
def test_the_status_says_when_only_the_owner_is_served(server: Server, tmp_path: Path) -> None:
    assert b'"maintenance": false' in _get(server.port)
    maintenance.switch(tmp_path, closed=True)
    ends = time.monotonic() + 5  # the program may give an answer it was just told once more
    while b'"maintenance": true' not in (told := _get(server.port)):
        assert time.monotonic() < ends, told
        time.sleep(0.05)


@needs_program
def test_a_status_the_program_was_not_told_ends_without_an_answer(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_chat: ChatService, *, closed: bool) -> dict[str, object]:
        assert not closed
        raise OSError

    monkeypatch.setattr(front, "public_status", broken)
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    assert _get(server.port) == b""


@needs_program
def test_a_status_without_a_thread_to_tell_it_keeps_nobody_waiting(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = threading.Thread.start

    def none_left(thread: threading.Thread) -> None:
        if thread.name == "jarvis-web-answer":
            raise RuntimeError
        start(thread)

    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", none_left)
        for _ in range(2):
            assert _get(server.port) == b""
    assert b'"online": true' in _get(server.port)


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_the_program_is_named_by_its_whole_path_and_told_nothing_of_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOMETHING_OF_THE_SERVER", "1")
    says = f'[ -z "$SOMETHING_OF_THE_SERVER" ] && echo jarvis-web 0.1.0 protocol {web.PROTOCOL}'
    path = _script(tmp_path / "jarvis-web", says)
    assert not web.problem(path)
    monkeypatch.chdir(tmp_path)
    for name in ("jarvis-web", "./jarvis-web", "~nobody-by-this-name/jarvis-web"):
        with pytest.raises(ValueError, match="whole path"):
            WebchatConfig(program=name)
    assert web.program(WebchatConfig(program="~/bin/jarvis-web")) == Path.home() / "bin/jarvis-web"


def test_without_a_setting_the_program_is_the_one_of_the_checkout() -> None:
    assert web.program(WebchatConfig()) == web.BUILT
    assert web.BUILT.parents[2] == Path(__file__).parents[1] / "host-rs"


def test_doctor_says_whether_the_program_can_serve(tmp_path: Path) -> None:
    path = _script(tmp_path / "jarvis-web", f"echo jarvis-web 0.1.0 protocol {web.PROTOCOL}")
    cfg = Config(webchat=WebchatConfig(program=str(path)))
    assert doctor.web_program_check(cfg) == ([(True, "Jarvis Web's Rust program", "")], [])
    _script(path, "echo jarvis-web 0.1.0 protocol 0")
    ((ok, what, fix),), notes = doctor.web_program_check(cfg)
    assert not ok
    assert "another version of Jarvis, so Jarvis Web does not start" in what
    assert "run cargo build --release" in fix
    assert str(path) in fix  # where the new one goes, as it lies in no checkout
    assert not notes
    path.unlink()
    ((ok, what, _),), notes = doctor.web_program_check(cfg)
    assert not ok
    assert what.startswith("Jarvis Web's Rust program: there is no program at")
    assert what.endswith("so Jarvis Web does not start")
    assert not notes
