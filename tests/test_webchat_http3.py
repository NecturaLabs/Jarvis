"""Native HTTPS transport for Jarvis Chat: HTTP/3 (QUIC), HTTP/2, and HTTP/1.1 over TLS."""

import asyncio
import json
import socket
import ssl
import stat
from typing import TYPE_CHECKING, cast, override

import h2.events
import httpx
import pytest
from aioquic.asyncio.client import connect as quic_connect
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration

from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.images import MAX_IMAGE_BYTES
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
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    from aioquic.asyncio.protocol import QuicStreamHandler
    from aioquic.quic.connection import QuicConnection
    from aioquic.quic.events import QuicEvent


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
def h3_server(tmp_path: Path) -> Iterator[tuple[TlsHttp3Server, Path, str]]:
    cert, key = ensure_self_signed_cert(tmp_path / "tls", ("chat.example.test",))
    site = Site("", tmp_path, ChatService(_model()))
    with TlsHttp3Server(0, site, cert, key) as srv:
        yield srv, cert, srv.site.origin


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
    h3_server: tuple[TlsHttp3Server, Path, str],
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
    h3_server: tuple[TlsHttp3Server, Path, str],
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
    h3_server: tuple[TlsHttp3Server, Path, str],
    tmp_path: Path,
) -> None:
    srv, cert, _origin = h3_server

    bad_headers, _ = asyncio.run(_h3_call(srv.port, cert, "GET", "relative-no-slash"))
    assert bad_headers[":status"] == "400"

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
