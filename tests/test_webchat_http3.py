"""Native HTTPS transport for Jarvis Chat: HTTP/3 (QUIC), HTTP/2, and HTTP/1.1 over TLS."""

import asyncio
import contextlib
import io
import json
import os
import socket
import sqlite3
import ssl
import stat
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast, override

import h2.config
import h2.connection
import h2.errors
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
from front_program import needs_program, program

from jarvis.config import ModelConfig
from jarvis.config_tools import ToolsConfig
from jarvis.model import StrataModel
from jarvis_host.webchat import front, server, transport, workspace_api
from jarvis_host.webchat.auth import AuthStore, GoogleAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.gateway import Exchange
from jarvis_host.webchat.images import MAX_IMAGE_BYTES
from jarvis_host.webchat.profile import SpotifyLink
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.transport import (
    MAX_PENDING_H2_BYTES,
    MAX_RESPONSE_HEAD,
    H2Session,
    ResponseReader,
    StreamBridge,
    TlsHttp3Server,
    encode_http1_request,
    ensure_self_signed_cert,
    parse_http1_response_head,
    san_entries,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Sequence
    from contextlib import AbstractAsyncContextManager, AbstractContextManager

    from aioquic.asyncio.protocol import QuicStreamHandler
    from aioquic.quic.connection import QuicConnection
    from aioquic.quic.events import QuicEvent

    from jarvis_host.webchat.engine import EngineSandbox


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


type Secure = TlsHttp3Server | front.FrontServer


@contextlib.contextmanager
def _through_rust(site: Site, cert: Path, key: Path) -> Generator[front.FrontServer]:
    with front.serve_https(program(), 0, site, cert, key) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield srv


@pytest.fixture(params=["python", pytest.param("rust", marks=needs_program)])
def serve(
    request: pytest.FixtureRequest,
) -> Callable[[Site, Path, Path], AbstractContextManager[Secure]]:
    """Start either HTTPS server: both must pass every test that takes one."""
    if request.param == "rust":
        return _through_rust
    return lambda site, cert, key: TlsHttp3Server(0, site, cert, key)


@pytest.fixture
def h3_server(
    tmp_path: Path, serve: Callable[[Site, Path, Path], AbstractContextManager[Secure]]
) -> Iterator[tuple[Secure, Path, str]]:
    cert, key = ensure_self_signed_cert(tmp_path / "tls", ("chat.example.test",))
    site = Site("", tmp_path, ChatService(_model()))
    with serve(site, cert, key) as srv:
        yield srv, cert, srv.site.origin


@pytest.fixture
def accounts_server(
    tmp_path: Path, serve: Callable[[Site, Path, Path], AbstractContextManager[Secure]]
) -> Iterator[tuple[Secure, Path, str, str]]:
    """A server with accounts, and the cookie of one that did not accept the terms yet."""
    cert, key = ensure_self_signed_cert(tmp_path / "accounts-tls")
    root = tmp_path / "accounts"
    store = AuthStore(root / "access.sqlite3")
    store.allow("someone@example.com", permitted=True)
    token = store.grant(Identity("google:1", "Someone", email="someone@example.com"))
    site = Site("", root, ChatService(_model()), google=GoogleAuth("c", "s", "/", store))
    with serve(site, cert, key) as srv:
        yield srv, cert, srv.site.origin, f"__Host-jarvis-chat={token}"


def test_self_signed_cert_is_private_and_reused(tmp_path: Path) -> None:
    tls_dir = tmp_path / "tls"
    cert, key = ensure_self_signed_cert(tls_dir, ("chat.example.test", "127.0.0.1"))
    assert stat.S_IMODE(cert.stat().st_mode) == 0o600
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    first_pem = cert.read_bytes()
    cert2, key2 = ensure_self_signed_cert(tls_dir, ("chat.example.test",))
    assert (cert2, key2) == (cert, key)
    assert cert2.read_bytes() == first_pem

    renewed, _ = ensure_self_signed_cert(tls_dir, ("another.example.test",))
    assert renewed.read_bytes() != first_pem


@pytest.mark.parametrize(
    "bad_headers",
    [
        [(b":method", b"GET"), (b":path", b"/\r\nEvil: 1")],
        [(b":method", b"GET"), (b":path", b"/"), (b"x-bad", b"ok\r\ninjected: 1")],
        [(b":method", b"BAD METHOD"), (b":path", b"/")],
        [(b":method", b"GET"), (b":path", b"relative")],
        [(b":method", b"GET"), (b":method", b"POST"), (b":path", b"/")],
        [(b":method", b"GET"), (b":path", b"/"), (b"bad name", b"v")],
    ],
)
def test_encode_http1_request_rejects_smuggling(bad_headers: list[tuple[bytes, bytes]]) -> None:
    with pytest.raises(ValueError, match=r"invalid|duplicate"):
        encode_http1_request(bad_headers)


def test_http3_serves_status_and_streams_ndjson_reply(
    h3_server: tuple[Secure, Path, str],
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
    h3_server: tuple[Secure, Path, str],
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


def test_a_body_past_the_limit_is_refused_and_one_within_it_is_passed_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    serve: Callable[[Site, Path, Path], AbstractContextManager[Secure]],
) -> None:
    for module in (transport, front):
        monkeypatch.setattr(module, "MAX_IMAGE_BYTES", 1000)
    cert, key = ensure_self_signed_cert(tmp_path / "tls")
    context = ssl.create_default_context(cafile=str(cert))
    with (
        serve(Site("", tmp_path, ChatService(_model())), cert, key) as srv,
        httpx.Client(http2=True, verify=context, trust_env=False) as client,
    ):
        # The server reads this body to its end before it answers, so only the size decides.
        for size, status in ((1000, 400), (1001, 413)):  # 400: these bytes are no JSON
            sent = {"Origin": srv.site.origin, "Content-Type": "application/json"}
            reply = client.post(f"{srv.site.origin}/api/consent", headers=sent, content=b"x" * size)
            assert reply.status_code == status
            raw = [(name.lower().encode(), value.encode()) for name, value in sent.items()]
            headers, _ = asyncio.run(
                _h3_call(srv.port, cert, "POST", "/api/consent", headers=raw, body=b"x" * size)
            )
            assert headers[":status"] == str(status)


def test_a_body_said_to_be_past_the_limit_is_refused_before_anything_else(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    serve: Callable[[Site, Path, Path], AbstractContextManager[Secure]],
) -> None:
    for module in (transport, front):
        monkeypatch.setattr(module, "MAX_IMAGE_BYTES", 1000)
    cert, key = ensure_self_signed_cert(tmp_path / "tls")
    context = ssl.create_default_context(cafile=str(cert))
    raw = [(b"content-length", b"1001")]
    with (
        serve(Site("", tmp_path, ChatService(_model())), cert, key) as srv,
        httpx.Client(http2=True, verify=context, trust_env=False) as client,
    ):
        for _ in range(30):  # it names no origin of the site either, which only a head shows
            reply = client.post(f"{srv.site.origin}/api/image", content=b"x" * 1001)
            assert reply.status_code == 413
        headers, _ = asyncio.run(
            _h3_call(srv.port, cert, "POST", "/api/image", headers=raw, body=b"x" * 1001)
        )
        assert headers[":status"] == "413"


@pytest.mark.parametrize("extra", [50, -1])
@pytest.mark.parametrize("has_accounts", [False, True])
def test_http3_does_not_act_on_a_body_of_another_length_than_it_says(
    h3_server: tuple[Secure, Path, str],
    accounts_server: tuple[Secure, Path, str, str],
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

    # One ends the stream, the other the whole connection: neither answers.
    malformed = {":reset": str(int(ErrorCode.H3_MESSAGE_ERROR))}
    assert asyncio.run(refusal()) == (malformed if isinstance(srv, front.FrontServer) else {})
    consent = srv.site.root / "consent.sqlite3"
    if consent.exists():
        with contextlib.closing(sqlite3.connect(consent)) as db:
            assert db.execute("SELECT count(*) FROM consent").fetchone() == (0,)


@pytest.mark.parametrize("protocol", ["h2", "h3"])
def test_an_account_changes_and_signs_out_over_a_stream(
    accounts_server: tuple[Secure, Path, str, str], protocol: str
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
    accounts_server: tuple[Secure, Path, str, str], protocol: str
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

    for path in ("/api/me", "/api/me?init=1"):  # the second is always the Python server's
        assert json.loads(ask("GET", path)[1])["name"] == "Someone"
    assert ask("POST", "/auth/logout", b"{}") == (204, "")
    store = srv.site.auth_store
    assert store is not None
    assert store.session(cookie.partition("=")[2]) is None


def test_http2_an_upload_refused_early_hears_why(h3_server: tuple[Secure, Path, str]) -> None:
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


@needs_program
@pytest.mark.parametrize("protocol", ["h2", "h3"])
def test_readers_who_take_nothing_share_one_copy_of_a_file(tmp_path: Path, protocol: str) -> None:
    cert, key = ensure_self_signed_cert(tmp_path / "tls")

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

    with _through_rust(Site("", tmp_path, ChatService(_model())), cert, key) as srv:
        before = _resident_mib(srv.pid)
        after = asyncio.run(ask_all(srv.port, srv.pid))
    assert after - before < 48  # a copy each would be 480


@needs_program
def test_past_64_http3_connections_the_next_is_turned_to_tcp(tmp_path: Path) -> None:
    cert, key = ensure_self_signed_cert(tmp_path / "tls")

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

    with _through_rust(Site("", tmp_path, ChatService(_model())), cert, key) as srv:
        assert asyncio.run(fill(srv.port)) == 200


def test_a_request_the_server_drops_is_a_bad_gateway(
    replies_server: tuple[Secure, Path, _Replies], monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, cert, _ = replies_server

    def drop(_self: Server, request: socket.socket, _address: tuple[str, int]) -> None:
        request.close()

    monkeypatch.setattr(Server, "process_request", drop)
    context = ssl.create_default_context(cafile=str(cert))
    with httpx.Client(http2=True, verify=context, trust_env=False) as client:
        assert client.get(f"{srv.site.origin}{LEFT}").status_code == 502
    headers, _ = asyncio.run(_h3_call(srv.port, cert, "GET", LEFT))
    assert headers[":status"] == "502"


def test_a_client_that_names_only_unknown_protocols_gets_http1(
    h3_server: tuple[Secure, Path, str],
) -> None:
    srv, cert, _origin = h3_server
    context = ssl.create_default_context(cafile=str(cert))
    context.set_alpn_protocols(["spdy/1"])
    raw = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
    with context.wrap_socket(raw, server_hostname="127.0.0.1") as client:
        assert client.selected_alpn_protocol() is None
        client.sendall(f"GET /mark.svg HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\n\r\n".encode())
        assert client.recv(4096).startswith(b"HTTP/1.1 200 OK\r\n")


def test_a_server_that_stops_as_a_client_leaves_keeps_no_socket_open() -> None:
    async def exercise() -> None:
        theirs: list[socket.socket] = []
        leaving, gone = asyncio.Event(), asyncio.Event()

        class Backend:
            @staticmethod
            def process_request(handler: socket.socket, _address: tuple[str, int]) -> None:
                theirs.append(handler)

        class Reader:
            @staticmethod
            async def read(_most: int) -> bytes:
                theirs[0].shutdown(socket.SHUT_WR)  # the reply is over
                try:
                    await asyncio.Event().wait()
                finally:
                    leaving.set()
                    await gone.wait()  # its end takes a moment
                return b""

        served = transport.serve_http1(
            cast("asyncio.StreamReader", Reader()),
            cast("Any", None),  # nothing is written
            cast("Server", Backend()),
        )
        serving = asyncio.create_task(served)
        await asyncio.wait_for(leaving.wait(), 5)
        serving.cancel()  # the server stops now
        gone.set()
        with pytest.raises(asyncio.CancelledError):
            await serving
        with theirs[0], pytest.raises(BrokenPipeError):
            theirs[0].sendall(b"x")

    asyncio.run(exercise())


def test_san_entries_and_header_validation_cover_edge_cases() -> None:
    entries = san_entries(
        ["", "  ", "localhost", "127.0.0.1", "10.0.0.2", "bad\r\nhost", "a.test", "a.test"]
    )
    rendered = [str(e.value) for e in entries]
    assert "10.0.0.2" in rendered
    assert "a.test" in rendered
    assert not any("\r" in value for value in rendered)

    encoded = encode_http1_request(
        [
            (b":method", b"GET"),
            (b":path", b"/api/status"),
            (b":authority", b"chat.example.test"),
            (b"connection", b"keep-alive"),
            (b"keep-alive", b"timeout=5"),
            (b"x-ok", b"1"),
        ]
    )
    assert b"keep-alive" not in encoded
    assert b"x-ok: 1" in encoded

    for bad in (
        [(b":method", b"GET"), (b":path", b"/")],
        [
            (b":method", b"GET"),
            (b":path", b"/"),
            (b":authority", b"a.test"),
            (b"host", b"b.test"),
        ],
        [
            (b":method", b"POST"),
            (b":path", b"/"),
            (b":authority", b"a.test"),
            (b"content-length", b"abc"),
        ],
        [
            (b":method", b"POST"),
            (b":path", b"/"),
            (b":authority", b"a.test"),
            (b"content-length", b"1"),
            (b"content-length", b"2"),
        ],
        [
            (b":method", b"POST"),
            (b":path", b"/"),
            (b":authority", b"a.test"),
            (b"transfer-encoding", b"chunked"),
        ],
        [
            (b":method", b"POST"),
            (b":path", b"/"),
            (b":authority", b"a.test"),
            (b"expect", b"100-continue"),
        ],
    ):
        with pytest.raises(ValueError, match="invalid"):
            encode_http1_request(bad)

    parsed, chunked = parse_http1_response_head(
        b"HTTP/1.1 badstatus Err\r\nMalformedLine\r\n"
        b"Transfer-Encoding: chunked\r\nX-Test: ok\r\nConnection: close"
    )
    assert chunked is True
    assert parsed == [(b":status", b"502"), (b"x-test", b"ok")]


def test_response_reader_rejects_oversize_and_eof() -> None:
    async def exercise() -> None:
        loop = asyncio.get_running_loop()

        a, b = socket.socketpair()
        a.setblocking(False)
        b.sendall(b"A" * (MAX_RESPONSE_HEAD + 16))
        b.close()
        try:
            with pytest.raises(ValueError, match="too large"):
                await ResponseReader(a, loop).read_head()
        finally:
            a.close()

        a, b = socket.socketpair()
        a.setblocking(False)
        b.close()
        try:
            with pytest.raises(EOFError, match="empty"):
                await ResponseReader(a, loop).read_head()
        finally:
            a.close()

    asyncio.run(exercise())


def test_response_reader_streams_chunked_and_raw() -> None:
    async def exercise() -> None:
        loop = asyncio.get_running_loop()

        a, b = socket.socketpair()
        a.setblocking(False)
        b.sendall(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5;ext=1\r\nhello\r\nZZ\r\n"
        )
        b.close()
        chunks: list[bytes] = []
        try:
            reader = ResponseReader(a, loop)
            await reader.read_head()
            await reader.stream_chunked(chunks.append)
        finally:
            a.close()
        assert chunks == [b"hello"]

        a, b = socket.socketpair()
        a.setblocking(False)
        b.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        b.close()
        chunks2: list[bytes] = []
        try:
            reader = ResponseReader(a, loop)
            await reader.read_head()
            await reader.stream_chunked(chunks2.append)
        finally:
            a.close()
        assert chunks2 == []

        a, b = socket.socketpair()
        a.setblocking(False)
        b.sendall(b"HTTP/1.1 200 OK\r\n\r\npart1")
        reader = ResponseReader(a, loop)
        await reader.read_head()
        raw_out: list[bytes] = []

        async def send_more() -> None:
            await asyncio.sleep(0.01)
            b.sendall(b"part2")
            b.close()

        try:
            await asyncio.gather(reader.stream_raw(raw_out.append), send_more())
        finally:
            a.close()
        assert b"".join(raw_out) == b"part1part2"

    asyncio.run(exercise())


def test_stream_bridge_oversize_413_and_backend_disconnect_502(tmp_path: Path) -> None:
    class _SilentBackend(Server):
        @override
        def process_request(
            self,
            request: socket.socket | tuple[bytes, socket.socket],
            client_address: tuple[str, int],
        ) -> None:
            del client_address
            assert isinstance(request, socket.socket)
            request.close()

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        site = Site("", tmp_path, ChatService(_model()))
        backend = _SilentBackend(0, site, bind=False)
        try:
            got_headers: list[tuple[list[tuple[bytes, bytes]], bool]] = []
            got_data: list[tuple[bytes, bool]] = []
            bridge = StreamBridge(
                backend,
                loop,
                ("127.0.0.1", 0),
                on_headers=lambda h, *, end: got_headers.append((h, end)),
                on_data=lambda d, *, end: got_data.append((d, end)),
            )
            bridge.start(b"GET / HTTP/1.1\r\nhost: x\r\n\r\n", end_stream=True)
            await asyncio.sleep(0.05)
            assert got_headers
            assert got_headers[0][0][0] == (b":status", b"502")
            bridge.abort()

            def _ignore_data(_d: bytes, *, end: bool) -> None:
                del end

            oversize_headers: list[tuple[list[tuple[bytes, bytes]], bool]] = []
            bridge2 = StreamBridge(
                backend,
                loop,
                ("127.0.0.1", 0),
                on_headers=lambda h, *, end: oversize_headers.append((h, end)),
                on_data=_ignore_data,
            )
            bridge2.feed(b"x" * (MAX_IMAGE_BYTES + 1), end_stream=False)
            assert oversize_headers == [([(b":status", b"413"), (b"content-length", b"0")], True)]
            bridge2.feed(b"ignored", end_stream=True)

            # The handler would answer the head before the body is counted.
            declared: list[tuple[list[tuple[bytes, bytes]], bool]] = []
            bridge3 = StreamBridge(
                backend,
                loop,
                ("127.0.0.1", 0),
                on_headers=lambda h, *, end: declared.append((h, end)),
                on_data=_ignore_data,
            )
            head = f"POST / HTTP/1.1\r\nhost: x\r\ncontent-length: {MAX_IMAGE_BYTES + 1}\r\n\r\n"
            bridge3.start(head.encode(), end_stream=False)
            assert declared == oversize_headers
        finally:
            backend.server_close()

    asyncio.run(exercise())


class _FakeTransport:
    def __init__(self, buf_size: int = 0) -> None:
        self.buf_size = buf_size

    def get_write_buffer_size(self) -> int:
        return self.buf_size


class _FakeWriter:
    def __init__(self) -> None:
        self.written = bytearray()
        self.transport = _FakeTransport()

    def write(self, data: bytes) -> None:
        self.written.extend(data)


def test_h3_and_h2_error_paths_and_server_close(
    h3_server: tuple[Secure, Path, str],
    tmp_path: Path,
) -> None:
    srv, cert, _origin = h3_server

    bad_headers = asyncio.run(_h3_refusal(srv.port, cert, "relative-no-slash"))
    # RFC 9114, 4.1.2: a malformed request is a stream error; Python's library left it to us.
    malformed = {":reset": str(int(ErrorCode.H3_MESSAGE_ERROR))}
    assert bad_headers == malformed or bad_headers[":status"] == "400"
    assert (bad_headers == malformed) == isinstance(srv, front.FrontServer)

    def exercise_h2(backend: Server) -> None:
        writer = _FakeWriter()
        sess = H2Session(cast("asyncio.StreamWriter", writer), backend)
        sess.conn.initiate_connection()
        sess.conn.data_to_send()

        bad_req = h2.events.RequestReceived(
            stream_id=1,
            headers=[(b":method", b"GET"), (b":path", b"bad")],
        )
        sess.event(bad_req)
        sess.event(h2.events.StreamReset(stream_id=1))

        sess.pending[3] = bytearray(b"a" * (MAX_PENDING_H2_BYTES + 1))
        sess.data(3, b"b", end=True)
        assert 3 not in sess.pending

        sess.pending[5] = bytearray()
        sess.event(h2.events.WindowUpdated(stream_id=0))

    async def run_h2() -> None:
        await asyncio.sleep(0)
        site = Site("", tmp_path, ChatService(_model()))
        backend = Server(0, site, bind=False)
        try:
            exercise_h2(backend)
        finally:
            backend.server_close()

    asyncio.run(run_h2())

    srv.server_close()
    srv.server_close()

    bad_site = Site("", tmp_path, ChatService(_model()))
    with pytest.raises(FileNotFoundError):
        TlsHttp3Server(0, bad_site, tmp_path / "missing.pem", tmp_path / "missing.key")


BIG = 20 * 1024 * 1024
H3_BIG = 6 * 1024 * 1024
# What the handler may get rid of while nobody reads: the bridge's and the sockets' buffers.
HELD_AT_MOST = 4 * 1024 * 1024


LEFT = "/spotify/start"


class _Replies:
    """What the handler behind `replies_server` has done."""

    def __init__(self) -> None:
        self.written = 0
        self.released = threading.Event()
        self.waiting = threading.Event()


@pytest.fixture
def replies_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    serve: Callable[[Site, Path, Path], AbstractContextManager[Secure]],
) -> Iterator[tuple[Secure, Path, _Replies]]:
    replies = _Replies()

    class _Bodies(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            kind, _, size = self.path.partition("?")[2].partition("/")
            self.connection.settimeout(30)
            self.send_response_only(200)
            self.send_header("Connection", "close")
            if kind == "big":
                self.send_header("Content-Length", size)
                self.end_headers()
                piece = b"x" * (64 * 1024)
                with contextlib.suppress(OSError):  # the client left mid-body
                    for start in range(0, int(size), len(piece)):
                        part = piece[: int(size) - start]
                        self.wfile.write(part)
                        replies.written += len(part)
                replies.released.set()
            elif kind in {"line", "mute"}:
                # As a call waits in the model's line, before its reply or in the middle of it.
                if kind == "mute":
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"5\r\nhello\r\n")
                call = Exchange("GET", self.path, self.headers, self.rfile, self.connection)
                replies.waiting.set()
                while not call.gone():
                    time.sleep(0.02)
                replies.released.set()
            elif kind == "short":
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"hello")
            else:
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"5\r\nhello\r\n")
                if kind == "drip":
                    for _ in range(8):
                        time.sleep(0.2)
                        self.wfile.write(b"5\r\nhello\r\n")
                    self.wfile.write(b"0\r\n\r\n")

    monkeypatch.setattr(server, "Handler", _Bodies)
    cert, key = ensure_self_signed_cert(tmp_path / "tls")
    # With this setting the program leaves Spotify to the Python server, and nothing else.
    store = AuthStore(tmp_path / "access.sqlite3")
    spotify = SpotifyLink("a client", store, ToolsConfig(spotify="python"))
    site = Site("", tmp_path, ChatService(_model()), spotify=spotify)
    with serve(site, cert, key) as srv:
        yield srv, cert, replies


class _H2Client:
    """One HTTP/2 GET that grants no more window until told to."""

    def __init__(self, port: int, cert: Path, path: str) -> None:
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

    def stall(self, replies: _Replies) -> None:
        """Read without granting window until the handler can write no more."""
        self.sock.settimeout(0.05)
        deadline = time.monotonic() + 3
        written, since = -1, time.monotonic()
        while time.monotonic() < deadline and time.monotonic() - since < 0.3:
            with contextlib.suppress(TimeoutError):
                self.read()
            if replies.written != written:
                written, since = replies.written, time.monotonic()
        self.sock.settimeout(4)


def _bridge_tasks(srv: Secure) -> int:
    """Count what the Python server still has under way: the Rust one keeps no task here."""
    if isinstance(srv, front.FrontServer):
        return 0

    async def count() -> int:
        await asyncio.sleep(0)
        return sum(
            getattr(task.get_coro(), "__qualname__", "").startswith("StreamBridge.")
            for task in asyncio.all_tasks()
        )

    loop = srv.loop
    assert loop is not None
    return asyncio.run_coroutine_threadsafe(count(), loop).result(2)


def _eventually(done: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + 3
    while not done() and time.monotonic() < deadline:
        time.sleep(0.02)
    return done()


def test_http2_slow_reader_gets_a_large_body_whole_with_bounded_buffers(
    replies_server: tuple[Secure, Path, _Replies],
) -> None:
    srv, cert, replies = replies_server
    client = _H2Client(srv.port, cert, f"{LEFT}?big/{BIG}")
    with client.sock:
        client.stall(replies)
        assert client.reset_code is None
        assert replies.written < HELD_AT_MOST
        client.release()
        client.read_until_over()
    assert (client.body, client.ended, client.reset_code) == (BIG, True, None)


def test_http2_slow_stream_leaves_another_stream_on_the_connection_alone(
    replies_server: tuple[Secure, Path, _Replies],
) -> None:
    srv, cert, replies = replies_server
    client = _H2Client(srv.port, cert, f"{LEFT}?big/{BIG}")
    with client.sock:
        client.stall(replies)
        client.conn.increment_flow_control_window(2**20)
        client.conn.send_headers(
            3,
            [
                (b":method", b"GET"),
                (b":scheme", b"https"),
                (b":authority", f"127.0.0.1:{srv.port}".encode()),
                (b":path", f"{LEFT}?drip".encode()),
            ],
            end_stream=True,
        )
        client.sock.sendall(client.conn.data_to_send())
        other, over = bytearray(), False
        while not over:
            for event in client.conn.receive_data(client.sock.recv(65536)):
                if isinstance(event, h2.events.DataReceived) and event.stream_id == 3:
                    other.extend(event.data)
                elif isinstance(event, h2.events.StreamEnded) and event.stream_id == 3:
                    over = True
            client.sock.sendall(client.conn.data_to_send())
    assert bytes(other) == b"hello" * 9


@pytest.mark.parametrize("path", ["chunked", "short"])
def test_http2_resets_a_reply_cut_short(
    replies_server: tuple[Secure, Path, _Replies], path: str
) -> None:
    srv, cert, _replies = replies_server
    client = _H2Client(srv.port, cert, f"{LEFT}?{path}")
    with client.sock:
        client.holding = False
        client.read_until_over()
    assert (client.ended, client.reset_code) == (False, h2.errors.ErrorCodes.INTERNAL_ERROR)


@pytest.mark.parametrize("how", ["reset", "disconnect"])
def test_http2_abort_mid_body_leaves_nothing_waiting(
    replies_server: tuple[Secure, Path, _Replies], how: str
) -> None:
    srv, cert, replies = replies_server
    client = _H2Client(srv.port, cert, f"{LEFT}?big/{BIG}")
    with client.sock:
        client.stall(replies)
        assert client.reset_code is None
        assert not replies.released.is_set()
        if how == "reset":
            client.conn.reset_stream(1)
            client.sock.sendall(client.conn.data_to_send())
            assert replies.released.wait(3)
            assert _eventually(lambda: _bridge_tasks(srv) == 0)
    assert replies.released.wait(3)
    assert _eventually(lambda: _bridge_tasks(srv) == 0)


def test_http2_connection_stays_while_a_reply_is_still_being_sent(
    replies_server: tuple[Secure, Path, _Replies], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport, "TCP_IDLE_S", 0.5)
    srv, cert, _replies = replies_server
    client = _H2Client(srv.port, cert, f"{LEFT}?drip")
    with client.sock:
        client.read_until_over()
    assert (client.body, client.ended) == (45, True)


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


async def _h3_stall(replies: _Replies) -> None:
    """Wait until the handler can write no more."""
    deadline = time.monotonic() + 3
    written, since = -1, time.monotonic()
    while time.monotonic() < deadline and time.monotonic() - since < 0.3:
        await asyncio.sleep(0.05)
        if replies.written != written:
            written, since = replies.written, time.monotonic()


def _h3_connect(port: int, certfile: Path) -> AbstractAsyncContextManager[QuicConnectionProtocol]:
    cfg = QuicConfiguration(is_client=True, alpn_protocols=list(H3_ALPN))
    cfg.load_verify_locations(cafile=str(certfile))
    return quic_connect("127.0.0.1", port, configuration=cfg, create_protocol=_HeldH3Client)


def test_http3_slow_reader_gets_a_large_body_whole_with_bounded_buffers(
    replies_server: tuple[Secure, Path, _Replies],
) -> None:
    srv, cert, replies = replies_server

    async def exercise() -> tuple[dict[str, str], bytes]:
        async with _h3_connect(srv.port, cert) as client:
            assert isinstance(client, _HeldH3Client)
            client.held = []
            download = asyncio.create_task(
                client.request("GET", f"127.0.0.1:{srv.port}", f"{LEFT}?big/{H3_BIG}")
            )
            await _h3_stall(replies)
            assert replies.written < HELD_AT_MOST
            client.release()
            return await download

    headers, body = asyncio.run(exercise())
    assert headers[":status"] == "200"
    assert len(body) == H3_BIG


@pytest.mark.parametrize("path", ["chunked", "short"])
def test_http3_resets_a_reply_cut_short(
    replies_server: tuple[Secure, Path, _Replies], path: str
) -> None:
    srv, cert, _replies = replies_server

    async def exercise() -> dict[str, str]:
        async with _h3_connect(srv.port, cert) as client:
            assert isinstance(client, _HeldH3Client)
            headers, _ = await client.request("GET", f"127.0.0.1:{srv.port}", f"{LEFT}?{path}")
            return headers

    assert asyncio.run(exercise()) == {":reset": str(int(ErrorCode.H3_INTERNAL_ERROR))}


@pytest.mark.parametrize("path", ["line", "mute"])
def test_http3_a_waiting_call_is_dropped_when_its_client_cancels_and_no_sooner(
    replies_server: tuple[Secure, Path, _Replies], path: str
) -> None:
    srv, cert, replies = replies_server

    async def exercise() -> None:
        async with _h3_connect(srv.port, cert) as client:
            assert isinstance(client, _HeldH3Client)
            call = asyncio.create_task(
                client.request("GET", f"127.0.0.1:{srv.port}", f"{LEFT}?{path}")
            )
            assert await asyncio.to_thread(replies.waiting.wait, 3)
            assert not await asyncio.to_thread(replies.released.wait, 0.4)
            client.cancel_download()
            assert await asyncio.to_thread(replies.released.wait, 2)
            call.cancel()

    asyncio.run(exercise())


@pytest.mark.parametrize("path", ["line", "mute"])
def test_http2_a_waiting_call_is_dropped_when_its_client_cancels_and_no_sooner(
    replies_server: tuple[Secure, Path, _Replies], path: str
) -> None:
    srv, cert, replies = replies_server
    client = _H2Client(srv.port, cert, f"{LEFT}?{path}")
    with client.sock:
        assert replies.waiting.wait(3)
        assert not replies.released.wait(0.4)
        client.conn.reset_stream(1)
        client.sock.sendall(client.conn.data_to_send())
        assert replies.released.wait(2)


def test_http3_cancelled_download_leaves_nothing_waiting(
    replies_server: tuple[Secure, Path, _Replies],
) -> None:
    srv, cert, replies = replies_server

    async def exercise() -> None:
        async with _h3_connect(srv.port, cert) as client:
            assert isinstance(client, _HeldH3Client)
            client.held = []
            download = asyncio.create_task(
                client.request("GET", f"127.0.0.1:{srv.port}", f"{LEFT}?big/{H3_BIG}")
            )
            await _h3_stall(replies)
            assert not replies.released.is_set()
            client.cancel_download()
            assert await asyncio.to_thread(replies.released.wait, 3)
            assert await asyncio.to_thread(_eventually, lambda: _bridge_tasks(srv) == 0)
            download.cancel()

    asyncio.run(exercise())


CUT: Final = 40_000_000
LARGE_FILE, ALL_FILES = "/api/download?path=large", "/api/download?path=Sub&format=zip"


@pytest.fixture
def files_server(
    accounts_server: tuple[Secure, Path, str, str], tmp_path: Path
) -> tuple[Secure, Path, dict[str, str]]:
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


def _free(srv: Secure, headers: dict[str, str]) -> bool:
    """Whether the account may start a large download."""
    asked = "/api/download?path=huge&check=1"
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    with httpx.Client(verify=context, trust_env=False) as client:
        return client.get(f"https://127.0.0.1:{srv.port}{asked}", headers=headers).is_success


@pytest.mark.parametrize("protocol", ["h2", "h3"])
def test_a_folder_comes_whole_over_a_stream_whose_length_nobody_knows(
    files_server: tuple[Secure, Path, dict[str, str]], protocol: str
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


def test_http2_resets_a_download_that_cannot_end(
    files_server: tuple[Secure, Path, dict[str, str]], tmp_path: Path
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
    files_server: tuple[Secure, Path, dict[str, str]], tmp_path: Path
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
    files_server: tuple[Secure, Path, dict[str, str]],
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
