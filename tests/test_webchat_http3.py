"""Native HTTPS transport for Jarvis Chat: HTTP/3 (QUIC), HTTP/2, and HTTP/1.1 over TLS."""

import asyncio
import json
import ssl
import stat
from typing import TYPE_CHECKING, override

import httpx
import pytest
from aioquic.asyncio.client import connect as quic_connect
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration

from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis.webchat.chat import ChatService
from jarvis.webchat.server import Site
from jarvis.webchat.terms import TERMS_VERSION
from jarvis.webchat.transport import (
    TlsHttp3Server,
    encode_http1_request,
    ensure_self_signed_cert,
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
