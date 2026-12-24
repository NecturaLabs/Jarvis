"""Jarvis Web over TLS: HTTP/3 (QUIC), HTTP/2 and HTTP/1.1."""

import asyncio
import contextlib
import io
import json
import os
import socket
import sqlite3
import ssl
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, cast, override

import h2.config
import h2.connection
import h2.events
import h2.settings
import httpx
import pytest
from aioquic.asyncio.client import connect as quic_connect
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3_ALPN, ErrorCode, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import StreamReset
from front_server import Server, certificate, needs_program

from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis_host.webchat import workspace_api
from jarvis_host.webchat.auth import AuthStore, GoogleAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.images import MAX_IMAGE_BYTES
from jarvis_host.webchat.server import Site
from jarvis_host.webchat.terms import TERMS_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from contextlib import AbstractAsyncContextManager

    from aioquic.asyncio.protocol import QuicStreamHandler
    from aioquic.quic.connection import QuicConnection
    from aioquic.quic.events import QuicEvent

    from jarvis_host.webchat.engine import EngineSandbox

pytestmark = needs_program


def _model() -> StrataModel:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        piece = {"choices": [{"delta": {"content": "Hello over H3!"}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )


class _H3Client(QuicConnectionProtocol):
    def __init__(
        self, quic: QuicConnection, stream_handler: QuicStreamHandler | None = None
    ) -> None:
        super().__init__(quic, stream_handler)
        self._http = H3Connection(self._quic)
        self._events: dict[int, asyncio.Future[tuple[dict[str, str], bytes]]] = {}
        self._headers: dict[int, dict[str, str]] = {}
        self._chunks: dict[int, bytearray] = {}

    @override
    def quic_event_received(self, event: QuicEvent) -> None:
        for h3_event in self._http.handle_event(event):
            if isinstance(h3_event, HeadersReceived):
                self._headers[h3_event.stream_id] = {
                    k.decode("latin1").lower(): v.decode("latin1") for k, v in h3_event.headers
                }
                self._chunks.setdefault(h3_event.stream_id, bytearray())
                if h3_event.stream_ended:
                    self._finish(h3_event.stream_id)
            elif isinstance(h3_event, DataReceived):
                self._chunks.setdefault(h3_event.stream_id, bytearray()).extend(h3_event.data)
                if h3_event.stream_ended:
                    self._finish(h3_event.stream_id)

    def _finish(self, stream_id: int) -> None:
        fut = self._events.pop(stream_id, None)
        if fut is not None and not fut.done():
            fut.set_result(
                (self._headers.pop(stream_id, {}), bytes(self._chunks.pop(stream_id, b"")))
            )

    async def request(
        self,
        method: str,
        authority: str,
        path: str,
        *,
        headers: Sequence[tuple[bytes, bytes]] = (),
        body: bytes = b"",
    ) -> tuple[dict[str, str], bytes]:
        stream_id = self._quic.get_next_available_stream_id()
        fut: asyncio.Future[tuple[dict[str, str], bytes]] = (
            asyncio.get_running_loop().create_future()
        )
        self._events[stream_id] = fut
        req_headers = [
            (b":method", method.encode("ascii")),
            (b":scheme", b"https"),
            (b":authority", authority.encode("ascii")),
            (b":path", path.encode("ascii")),
            *headers,
        ]
        self._http.send_headers(stream_id, req_headers, end_stream=not body)
        if body:
            self._http.send_data(stream_id, body, end_stream=True)
        self.transmit()
        return await asyncio.wait_for(fut, timeout=10.0)


async def _h3_call(
    port: int,
    certfile: Path,
    method: str,
    path: str,
    *,
    headers: Sequence[tuple[bytes, bytes]] = (),
    body: bytes = b"",
) -> tuple[dict[str, str], bytes]:
    cfg = QuicConfiguration(is_client=True, alpn_protocols=list(H3_ALPN))
    cfg.load_verify_locations(cafile=str(certfile))
    async with quic_connect(
        "127.0.0.1", port, configuration=cfg, create_protocol=_H3Client
    ) as proto:
        client = proto
        assert isinstance(client, _H3Client)
        return await client.request(method, f"127.0.0.1:{port}", path, headers=headers, body=body)


@pytest.fixture
def h3_server(tmp_path: Path) -> Iterator[tuple[Server, Path, str]]:
    tls = certificate(tmp_path / "tls")
    cert, _key = tls
    site = Site("", tmp_path, ChatService(_model()))
    with Server(0, site, tls=tls).start() as srv:
        yield srv, cert, srv.origin


@pytest.fixture
def accounts_server(tmp_path: Path) -> Iterator[tuple[Server, Path, str, str]]:
    """A server with accounts, and the cookie of one that did not accept the terms yet."""
    tls = certificate(tmp_path / "accounts-tls")
    cert, _key = tls
    root = tmp_path / "accounts"
    store = AuthStore(root / "access.sqlite3")
    store.allow("someone@example.com", permitted=True)
    token = store.grant(Identity("google:1", "Someone", email="someone@example.com"))
    site = Site(
        "",
        root,
        ChatService(_model()),
        google=GoogleAuth("fixture.apps.googleusercontent.com", "s", "/", store),
    )
    with Server(0, site, tls=tls).start() as srv:
        yield srv, cert, srv.origin, f"__Host-jarvis-chat={token}"


def test_http3_serves_status_and_streams_ndjson_reply(
    h3_server: tuple[Server, Path, str],
) -> None:
    srv, cert, origin = h3_server
    headers, body = asyncio.run(_h3_call(srv.port, cert, "GET", "/api/status"))
    assert headers[":status"] == "200"
    assert "transfer-encoding" not in headers
    assert "connection" not in headers
    payload = json.loads(body)
    assert payload["online"] is True

    consent_body = json.dumps({"version": TERMS_VERSION}).encode()
    c_headers, _ = asyncio.run(
        _h3_call(
            srv.port,
            cert,
            "POST",
            "/api/consent",
            headers=[
                (b"origin", origin.encode()),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(consent_body)).encode()),
            ],
            body=consent_body,
        )
    )
    assert c_headers[":status"] == "200"

    send_body = json.dumps({"message": "Hi", "request": "a" * 32}).encode()
    s_headers, s_body = asyncio.run(
        _h3_call(
            srv.port,
            cert,
            "POST",
            "/api/send",
            headers=[
                (b"origin", origin.encode()),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(send_body)).encode()),
            ],
            body=send_body,
        )
    )
    assert s_headers[":status"] == "200"
    events = [json.loads(line) for line in s_body.decode().splitlines() if line.strip()]
    assert any(event.get("type") == "done" for event in events)
    assert "Hello over H3!" in s_body.decode()


def test_http2_and_http1_tls_serve_and_advertise_alt_svc(
    h3_server: tuple[Server, Path, str],
) -> None:
    srv, cert, origin = h3_server
    ssl_ctx = ssl.create_default_context(cafile=str(cert))

    with httpx.Client(http2=True, verify=ssl_ctx, trust_env=False) as h2_client:
        resp = h2_client.get(f"{origin}/api/status")
        assert resp.status_code == 200
        assert resp.http_version == "HTTP/2"
        assert resp.headers["alt-svc"] == f'h3=":{srv.port}"; ma=86400'
        assert resp.json()["online"] is True

        consent = h2_client.post(
            f"{origin}/api/consent",
            headers={"Origin": origin},
            json={"version": TERMS_VERSION},
        )
        assert consent.status_code == 200
        stream = h2_client.post(
            f"{origin}/api/send",
            headers={"Origin": origin},
            json={"message": "Hi over H2", "request": "b" * 32},
        )
        assert stream.status_code == 200
        assert stream.http_version == "HTTP/2"
        events = [json.loads(line) for line in stream.text.splitlines() if line.strip()]
        assert any(event.get("type") == "done" for event in events)

    with httpx.Client(http2=False, verify=ssl_ctx, trust_env=False) as h1_client:
        resp1 = h1_client.get(f"{origin}/api/status")
        assert resp1.status_code == 200
        assert resp1.http_version == "HTTP/1.1"
        assert resp1.headers["alt-svc"] == f'h3=":{srv.port}"; ma=86400'
        assert resp1.json()["online"] is True
        assert srv.server_address == ("127.0.0.1", srv.port)


def test_a_body_past_the_limit_is_refused_and_one_within_it_is_passed_on(tmp_path: Path) -> None:
    tls = certificate(tmp_path / "tls")
    cert, _key = tls
    context = ssl.create_default_context(cafile=str(cert))
    with (
        Server(0, Site("", tmp_path, ChatService(_model())), tls=tls).start() as srv,
        httpx.Client(http2=True, verify=context, trust_env=False) as client,
    ):
        # The server reads this body to its end before it answers, so only the size decides.
        for size, status in ((MAX_IMAGE_BYTES, 400), (MAX_IMAGE_BYTES + 1, 413)):  # it is no JSON
            sent = {"Origin": srv.origin, "Content-Type": "application/json"}
            pieces = iter((b"x" * (size - 1), b"x"))  # so that no length is said before
            reply = client.post(f"{srv.origin}/api/consent", headers=sent, content=pieces)
            assert reply.status_code == status


def test_a_body_said_to_be_past_the_limit_is_refused_before_anything_else(tmp_path: Path) -> None:
    tls = certificate(tmp_path / "tls")
    cert, _key = tls
    context = ssl.create_default_context(cafile=str(cert))
    size = MAX_IMAGE_BYTES + 1
    raw = [(b"content-length", str(size).encode())]
    with (
        Server(0, Site("", tmp_path, ChatService(_model())), tls=tls).start() as srv,
        httpx.Client(http2=True, verify=context, trust_env=False) as client,
    ):
        for _ in range(3):  # it names no origin of the site either, which only a head shows
            reply = client.post(f"{srv.origin}/api/image", content=b"x" * size)
            assert reply.status_code == 413
        headers, _ = asyncio.run(
            _h3_call(srv.port, cert, "POST", "/api/image", headers=raw, body=b"x" * 1001)
        )
        assert headers[":status"] == "413"


@pytest.mark.parametrize("extra", [50, -1])
@pytest.mark.parametrize("has_accounts", [False, True])
def test_http3_does_not_act_on_a_body_of_another_length_than_it_says(
    h3_server: tuple[Server, Path, str],
    accounts_server: tuple[Server, Path, str, str],
    extra: int,
    *,
    has_accounts: bool,
) -> None:
    srv, cert, origin, cookie = accounts_server if has_accounts else (*h3_server, "")
    body = json.dumps({"version": TERMS_VERSION}).encode()
    headers = [
        (b"origin", origin.encode()),
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    sent = body + b" " * extra if extra > 0 else body[:extra]

    async def refusal() -> dict[str, str]:
        async with _h3_connect(srv.port, cert) as client:
            assert isinstance(client, _HeldH3Client)
            asked = asyncio.create_task(
                client.request(
                    "POST", f"127.0.0.1:{srv.port}", "/api/consent", headers=headers, body=sent
                )
            )
            closed = asyncio.create_task(client.wait_closed())
            await asyncio.wait({asked, closed}, return_when=asyncio.FIRST_COMPLETED)
            if asked.done():
                return asked.result()[0]
            asked.cancel()
            return {}

    malformed = {":reset": str(int(ErrorCode.H3_MESSAGE_ERROR))}
    assert asyncio.run(refusal()) == malformed
    consent = srv.site.root / "consent.sqlite3"
    if consent.exists():
        with contextlib.closing(sqlite3.connect(consent)) as db:
            assert db.execute("SELECT count(*) FROM consent").fetchone() == (0,)


@pytest.mark.parametrize("protocol", ["h2", "h3"])
def test_an_account_changes_and_signs_out_over_a_stream(
    accounts_server: tuple[Server, Path, str, str], protocol: str
) -> None:
    srv, cert, origin, cookie = accounts_server
    context = ssl.create_default_context(cafile=str(cert))

    def ask(path: str, body: object = None) -> tuple[int, str, str]:
        words = b"" if body is None else json.dumps(body).encode()
        headers = {"cookie": cookie, "origin": origin}
        if words:
            headers |= {"content-type": "application/json", "content-length": str(len(words))}
        method = "POST" if words else "GET"
        if protocol == "h2":
            with httpx.Client(http2=True, verify=context, trust_env=False) as client:
                reply = client.request(method, f"{origin}{path}", headers=headers, content=words)
            assert reply.http_version == "HTTP/2"
            return reply.status_code, reply.headers.get("set-cookie", ""), reply.text
        pairs = [(name.encode(), value.encode()) for name, value in headers.items()]
        got, text = asyncio.run(_h3_call(srv.port, cert, method, path, headers=pairs, body=words))
        return int(got[":status"]), got.get("set-cookie", ""), text.decode()

    status, _, me = ask("/api/me")
    assert (status, json.loads(me)["consented"]) == (200, False)
    assert ask("/api/usage")[0] == 403
    assert ask("/api/consent", {"version": "old"})[0] == 409
    assert ask("/api/consent", {"version": TERMS_VERSION}) == (200, "", "{}")
    assert '"tier": "T1"' in ask("/api/usage")[2]
    status, cleared, text = ask("/auth/logout", {})
    assert (status, text) == (204, "")
    assert cleared.startswith("__Host-jarvis-chat=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
    assert json.loads(ask("/api/me")[2])["name"] is None


@pytest.mark.parametrize("protocol", ["h2", "h3"])
def test_cookies_in_fields_of_their_own_are_one_header(
    accounts_server: tuple[Server, Path, str, str], protocol: str
) -> None:
    """Browsers split them so that each compresses well (RFC 9113 section 8.2.3)."""
    srv, cert, origin, cookie = accounts_server
    fields = [("cookie", "a=b"), ("cookie", cookie), ("cookie", "c=d"), ("origin", origin)]
    fields += [("content-type", "application/json"), ("content-length", "2")]

    def ask(method: str, path: str, body: bytes = b"") -> tuple[int, str]:
        sent = fields if body else fields[:4]
        if protocol == "h2":
            context = ssl.create_default_context(cafile=str(cert))
            with httpx.Client(http2=True, verify=context, trust_env=False) as client:
                reply = client.request(method, f"{origin}{path}", headers=sent, content=body)
            return reply.status_code, reply.text
        pairs = [(name.encode(), value.encode()) for name, value in sent]
        got, text = asyncio.run(_h3_call(srv.port, cert, method, path, headers=pairs, body=body))
        return int(got[":status"]), text.decode()

    for path in ("/api/me", "/api/me?init=1"):
        assert json.loads(ask("GET", path)[1])["name"] == "Someone"
    assert ask("POST", "/auth/logout", b"{}") == (204, "")
    store = srv.site.auth_store
    assert store is not None
    assert store.session(cookie.partition("=")[2]) is None


def test_http2_an_upload_refused_early_hears_why(h3_server: tuple[Server, Path, str]) -> None:
    _, cert, origin = h3_server
    context = ssl.create_default_context(cafile=str(cert))
    with httpx.Client(http2=True, verify=context, trust_env=False) as client:
        reply = client.post(
            f"{origin}/api/consent",
            content=b"x" * 5_000_000,
            headers={"Origin": origin, "Content-Type": "application/json"},
        )
        assert reply.status_code == 400
        assert client.get(f"{origin}/api/status").json()["online"] is True


LARGEST_FILE = "/wake-engine.wasm.gz"  # 3.8 MB
READERS = 4 * 32  # who take nothing of it


def _resident_mib(pid: int) -> int:
    status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    return int(status.partition("VmRSS:")[2].split()[0]) // 1024


def _ask_h2(port: int, cert: Path) -> ssl.SSLSocket:
    context = ssl.create_default_context(cafile=str(cert))
    context.set_alpn_protocols(["h2"])
    sock = context.wrap_socket(
        socket.create_connection(("127.0.0.1", port), timeout=10), server_hostname="127.0.0.1"
    )
    conn = h2.connection.H2Connection()
    conn.initiate_connection()
    conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 0})
    for number in range(32):
        conn.send_headers(1 + 2 * number, _get_headers(port), end_stream=True)
    sock.sendall(conn.data_to_send())
    return sock


def _get_headers(port: int) -> list[tuple[str, str]]:
    authority = f"127.0.0.1:{port}"
    return [
        (":method", "GET"),
        (":scheme", "https"),
        (":authority", authority),
        (":path", LARGEST_FILE),
    ]


async def _ask_h3(port: int, cert: Path, held: contextlib.AsyncExitStack) -> None:
    cfg = QuicConfiguration(is_client=True, alpn_protocols=list(H3_ALPN), max_stream_data=1)
    cfg.load_verify_locations(cafile=str(cert))
    client = await held.enter_async_context(
        quic_connect("127.0.0.1", port, configuration=cfg, create_protocol=_H3Client)
    )
    assert isinstance(client, _H3Client)
    for _ in range(32):
        asked = client.request("GET", f"127.0.0.1:{port}", LARGEST_FILE)
        held.push_async_callback(_dropped, asyncio.create_task(asked))


async def _dropped(task: asyncio.Task[object]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("protocol", ["h2", "h3"])
def test_readers_who_take_nothing_share_one_copy_of_a_file(tmp_path: Path, protocol: str) -> None:
    tls = certificate(tmp_path / "tls")
    cert, _key = tls

    async def ask_all(port: int, pid: int) -> int:
        async with contextlib.AsyncExitStack() as held:
            for _ in range(READERS // 32):
                if protocol == "h3":
                    await _ask_h3(port, cert, held)
                else:
                    held.callback((await asyncio.to_thread(_ask_h2, port, cert)).close)
            most = 0
            for _ in range(10):
                await asyncio.sleep(0.1)
                most = max(most, _resident_mib(pid))
            return most

    with Server(0, Site("", tmp_path, ChatService(_model())), tls=tls).start() as srv:
        before = _resident_mib(srv.pid)
        after = asyncio.run(ask_all(srv.port, srv.pid))
    assert after - before < 48  # a copy each would be 480


def test_past_64_http3_connections_the_next_is_turned_to_tcp(tmp_path: Path) -> None:
    tls = certificate(tmp_path / "tls")
    cert, _key = tls

    async def fill(port: int) -> int:
        async with contextlib.AsyncExitStack() as held:
            for _ in range(64):
                await held.enter_async_context(_h3_connect(port, cert))
            with pytest.raises(ConnectionError):
                await held.enter_async_context(_h3_connect(port, cert))
            context = ssl.create_default_context(cafile=str(cert))
            async with httpx.AsyncClient(http2=True, verify=context, trust_env=False) as client:
                reply = await client.get(f"https://127.0.0.1:{port}/api/status")
                return reply.status_code

    with Server(0, Site("", tmp_path, ChatService(_model())), tls=tls).start() as srv:
        assert asyncio.run(fill(srv.port)) == 200


def test_a_client_that_names_only_unknown_protocols_gets_http1(
    h3_server: tuple[Server, Path, str],
) -> None:
    srv, cert, _origin = h3_server
    context = ssl.create_default_context(cafile=str(cert))
    context.set_alpn_protocols(["spdy/1"])
    raw = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
    with context.wrap_socket(raw, server_hostname="127.0.0.1") as client:
        assert client.selected_alpn_protocol() is None
        client.sendall(f"GET /mark.svg HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\n\r\n".encode())
        assert client.recv(4096).startswith(b"HTTP/1.1 200 OK\r\n")


class _H2Client:
    """One HTTP/2 GET that grants no more window until told to."""

    def __init__(self, port: int, cert: Path, path: str, headers: dict[str, str]) -> None:
        context = ssl.create_default_context(cafile=str(cert))
        context.set_alpn_protocols(["h2"])
        raw = socket.create_connection(("127.0.0.1", port), timeout=4)
        self.sock = context.wrap_socket(raw, server_hostname="127.0.0.1")
        self.conn = h2.connection.H2Connection(
            h2.config.H2Configuration(client_side=True, header_encoding=None)
        )
        self.conn.initiate_connection()
        self.conn.send_headers(
            1,
            [
                (b":method", b"GET"),
                (b":scheme", b"https"),
                (b":authority", f"127.0.0.1:{port}".encode()),
                (b":path", path.encode()),
                *_pairs(headers),
            ],
            end_stream=True,
        )
        self._flush()
        self.body = 0
        self.unacknowledged = 0
        self.holding = True
        self.ended = False
        self.reset_code: int | None = None

    def _flush(self) -> None:
        self.sock.sendall(self.conn.data_to_send())

    def read(self) -> None:
        data = self.sock.recv(65536)
        assert data, "the server closed the connection"
        for event in self.conn.receive_data(data):
            if isinstance(event, h2.events.DataReceived):
                self.body += len(event.data)
                if self.holding:
                    self.unacknowledged += event.flow_controlled_length
                else:
                    self.conn.acknowledge_received_data(event.flow_controlled_length, 1)
            elif isinstance(event, h2.events.StreamEnded):
                self.ended = True
            elif isinstance(event, h2.events.StreamReset):
                self.reset_code = event.error_code
        self._flush()

    def release(self) -> None:
        self.holding = False
        self.conn.increment_flow_control_window(2**23)
        self.conn.increment_flow_control_window(2**23, 1)
        self.conn.acknowledge_received_data(self.unacknowledged, 1)
        self._flush()

    def read_until_over(self) -> None:
        while not self.ended and self.reset_code is None:
            self.read()

    def stall(self) -> None:
        """Read without granting window until nothing more comes."""
        self.sock.settimeout(0.3)
        with contextlib.suppress(TimeoutError):
            while True:
                self.read()
        self.sock.settimeout(4)


def _eventually(done: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + 3
    while not done() and time.monotonic() < deadline:
        time.sleep(0.02)
    return done()


class _HeldH3Client(_H3Client):
    """An HTTP/3 client that can stop taking datagrams, so it acknowledges nothing."""

    held: list[tuple[bytes, tuple[str, int]]] | None = None
    _begun: asyncio.Event | None = None

    async def hold_from_first_bytes(self) -> None:
        """Wait until a body begins, and take nothing more from there on."""
        self._begun = asyncio.Event()
        await asyncio.wait_for(self._begun.wait(), timeout=10.0)

    @override
    def datagram_received(self, data: bytes | str, addr: tuple[str, int]) -> None:
        assert isinstance(data, bytes)
        if self.held is None:
            super().datagram_received(data, addr)
        else:
            self.held.append((data, addr))

    @override
    def quic_event_received(self, event: QuicEvent) -> None:
        if isinstance(event, StreamReset):
            self._headers[event.stream_id] = {":reset": str(event.error_code)}
            self._finish(event.stream_id)
        super().quic_event_received(event)
        if self._begun and not self._begun.is_set() and any(self._chunks.values()):
            self.held = []
            self._begun.set()

    def release(self) -> None:
        held, self.held = self.held or [], None
        for data, addr in held:
            super().datagram_received(data, addr)

    def cancel_download(self) -> None:
        self._quic.stop_stream(0, ErrorCode.H3_REQUEST_CANCELLED)
        self.transmit()


async def _h3_refusal(port: int, cert: Path, path: str) -> dict[str, str]:
    async with _h3_connect(port, cert) as client:
        assert isinstance(client, _HeldH3Client)
        headers, _ = await client.request("GET", f"127.0.0.1:{port}", path)
        return headers


def _h3_connect(port: int, certfile: Path) -> AbstractAsyncContextManager[QuicConnectionProtocol]:
    cfg = QuicConfiguration(is_client=True, alpn_protocols=list(H3_ALPN))
    cfg.load_verify_locations(cafile=str(certfile))
    return quic_connect("127.0.0.1", port, configuration=cfg, create_protocol=_HeldH3Client)


CUT, H3_BIG = 40_000_000, 12 * 1024 * 1024
LARGE_FILE, ALL_FILES = "/api/download?path=large", "/api/download?path=Sub&format=zip"


@pytest.fixture
def files_server(
    accounts_server: tuple[Server, Path, str, str], tmp_path: Path
) -> tuple[Server, Path, dict[str, str]]:
    """A server with an account that has a workspace, and what its browser sends."""
    srv, cert, origin, cookie = accounts_server
    folder = tmp_path / "workspace"
    (folder / "Sub").mkdir(parents=True)
    (folder / "Sub" / "notes.txt").write_text("hello\n", encoding="utf-8")
    for name, size in (("large", CUT), ("huge", workspace_api.MAX_DOWNLOAD_BYTES + 1)):
        with (folder / name).open("wb") as file:
            file.truncate(size)

    class Workspaces:
        @staticmethod
        def mount(_profile: str) -> Path:
            return folder

    class Box:
        workspaces = Workspaces()

    srv.site.chat.sandbox = cast("EngineSandbox", Box())
    user = Identity("google:1", "Someone", email="someone@example.com")
    srv.site.terms().accept(user.profile, TERMS_VERSION)
    return srv, cert, {"cookie": cookie, "origin": origin}


def _pairs(headers: dict[str, str]) -> list[tuple[bytes, bytes]]:
    return [(name.encode(), value.encode()) for name, value in headers.items()]


def _free(srv: Server, headers: dict[str, str]) -> bool:
    """Whether the account may start a large download."""
    asked = "/api/download?path=huge&check=1"
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    with httpx.Client(verify=context, trust_env=False) as client:
        return client.get(f"https://127.0.0.1:{srv.port}{asked}", headers=headers).is_success


@pytest.mark.parametrize("protocol", ["h2", "h3"])
def test_a_folder_comes_whole_over_a_stream_whose_length_nobody_knows(
    files_server: tuple[Server, Path, dict[str, str]], protocol: str
) -> None:
    srv, cert, headers = files_server
    if protocol == "h2":
        context = ssl.create_default_context(cafile=str(cert))
        with httpx.Client(http2=True, verify=context, trust_env=False) as client:
            reply = client.get(f"{headers['origin']}{ALL_FILES}", headers=headers)
        got, body = {**reply.headers, ":status": str(reply.status_code)}, reply.content
    else:
        call = _h3_call(srv.port, cert, "GET", ALL_FILES, headers=_pairs(headers))
        got, body = asyncio.run(call)
    assert (got[":status"], got["content-type"]) == ("200", "application/zip")
    assert "transfer-encoding" not in got
    assert "content-length" not in got
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        assert archive.read("notes.txt") == b"hello\n"


HELD_AT_MOST = 8  # MiB of a download of 38 that nobody reads


def test_http2_slow_reader_gets_a_large_body_whole_with_bounded_buffers(
    files_server: tuple[Server, Path, dict[str, str]],
) -> None:
    srv, cert, headers = files_server
    before = _resident_mib(srv.pid)
    client = _H2Client(srv.port, cert, LARGE_FILE, headers)
    with client.sock:
        client.stall()
        assert 0 < client.body < CUT
        assert client.reset_code is None
        assert _resident_mib(srv.pid) - before < HELD_AT_MOST
        client.release()
        client.read_until_over()
    assert (client.body, client.ended, client.reset_code) == (CUT, True, None)


def test_http2_slow_stream_leaves_another_stream_on_the_connection_alone(
    files_server: tuple[Server, Path, dict[str, str]],
) -> None:
    srv, cert, headers = files_server
    client = _H2Client(srv.port, cert, LARGE_FILE, headers)
    with client.sock:
        client.stall()
        client.conn.increment_flow_control_window(2**20)
        head = _get_headers(srv.port)
        client.conn.send_headers(3, [*head[:3], (":path", "/api/status")], end_stream=True)
        client.sock.sendall(client.conn.data_to_send())
        other, over = bytearray(), False
        while not over:
            for event in client.conn.receive_data(client.sock.recv(65536)):
                if isinstance(event, h2.events.DataReceived) and event.stream_id == 3:
                    other.extend(event.data)
                elif isinstance(event, h2.events.StreamEnded) and event.stream_id == 3:
                    over = True
            client.sock.sendall(client.conn.data_to_send())
    assert json.loads(other)["online"] is True


@pytest.mark.parametrize("how", ["reset", "disconnect"])
def test_http2_abort_mid_body_leaves_nothing_waiting(
    files_server: tuple[Server, Path, dict[str, str]], how: str
) -> None:
    srv, cert, headers = files_server
    client = _H2Client(srv.port, cert, "/api/download?path=huge", headers)
    with client.sock:
        client.stall()
        assert client.reset_code is None
        assert not _free(srv, headers)
        if how == "reset":
            client.conn.reset_stream(1)
            client.sock.sendall(client.conn.data_to_send())
            assert _eventually(lambda: _free(srv, headers))
    assert _eventually(lambda: _free(srv, headers))


def test_http3_slow_reader_gets_a_large_body_whole_with_bounded_buffers(
    files_server: tuple[Server, Path, dict[str, str]], tmp_path: Path
) -> None:
    srv, cert, headers = files_server
    os.truncate(tmp_path / "workspace" / "large", H3_BIG)

    async def exercise() -> tuple[dict[str, str], bytes]:
        async with _h3_connect(srv.port, cert) as client:
            assert isinstance(client, _HeldH3Client)
            before = _resident_mib(srv.pid)
            asked = client.request(
                "GET", f"127.0.0.1:{srv.port}", LARGE_FILE, headers=_pairs(headers)
            )
            download = asyncio.create_task(asked)
            await client.hold_from_first_bytes()
            await asyncio.sleep(0.5)
            assert _resident_mib(srv.pid) - before < HELD_AT_MOST
            client.release()
            return await download

    got, body = asyncio.run(exercise())
    assert got[":status"] == "200"
    assert len(body) == H3_BIG


def test_http3_refuses_an_address_that_is_no_path(h3_server: tuple[Server, Path, str]) -> None:
    srv, cert, _origin = h3_server

    async def refusal() -> dict[str, str]:
        async with _h3_connect(srv.port, cert) as client:
            assert isinstance(client, _HeldH3Client)
            authority = f"127.0.0.1:{srv.port}"
            return (await client.request("GET", authority, "relative-no-slash"))[0]

    # RFC 9114, 4.1.2: a malformed request is a stream error.
    assert asyncio.run(refusal()) == {":reset": str(int(ErrorCode.H3_MESSAGE_ERROR))}


def test_http2_resets_a_download_that_cannot_end(
    files_server: tuple[Server, Path, dict[str, str]], tmp_path: Path
) -> None:
    srv, cert, headers = files_server
    context = ssl.create_default_context(cafile=str(cert))
    url = f"https://127.0.0.1:{srv.port}{LARGE_FILE}"
    with (
        httpx.Client(http2=True, verify=context, trust_env=False) as client,
        client.stream("GET", url, headers=headers) as reply,
    ):
        assert reply.headers["content-length"] == str(CUT)
        pieces = reply.iter_raw()
        next(pieces)
        os.truncate(tmp_path / "workspace" / "large", 1000)
        with pytest.raises(httpx.RemoteProtocolError, match=r"INTERNAL_ERROR|error_code:2"):
            for _piece in pieces:
                pass


def test_http3_resets_a_download_that_cannot_end(
    files_server: tuple[Server, Path, dict[str, str]], tmp_path: Path
) -> None:
    srv, cert, headers = files_server

    async def exercise() -> dict[str, str]:
        async with _h3_connect(srv.port, cert) as client:
            assert isinstance(client, _HeldH3Client)
            download = asyncio.create_task(
                client.request("GET", f"127.0.0.1:{srv.port}", LARGE_FILE, headers=_pairs(headers))
            )
            await client.hold_from_first_bytes()
            os.truncate(tmp_path / "workspace" / "large", 1000)
            client.release()
            return (await download)[0]

    assert asyncio.run(exercise()) == {":reset": str(int(ErrorCode.H3_INTERNAL_ERROR))}


def test_a_cancelled_download_leaves_its_place_to_the_next(
    files_server: tuple[Server, Path, dict[str, str]],
) -> None:
    srv, cert, headers = files_server

    async def exercise() -> None:
        async with _h3_connect(srv.port, cert) as client:
            assert isinstance(client, _HeldH3Client)
            path = "/api/download?path=huge"
            asked = client.request("GET", f"127.0.0.1:{srv.port}", path, headers=_pairs(headers))
            download = asyncio.create_task(asked)
            await client.hold_from_first_bytes()
            assert not await asyncio.to_thread(_free, srv, headers)
            client.cancel_download()
            assert await asyncio.to_thread(_eventually, lambda: _free(srv, headers))
            download.cancel()

    asyncio.run(exercise())
