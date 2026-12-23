"""HTTPS transport for Jarvis Chat: native HTTP/3 (QUIC), HTTP/2, and HTTP/1.1 over TLS.

Serves UDP QUIC (`h3`) alongside TCP TLS (`h2` and `http/1.1`) on the same loopback port and
advertises `Alt-Svc` on TCP responses so HTTP/3-capable browsers and clients upgrade automatically.
Every stream is bridged over an in-kernel `socketpair` into the existing `Server`/`Handler`, so all
routing, origin, cookie, upload-deadline, and NDJSON streaming rules stay in one place.

A reply is read from the handler only as fast as its client takes it, and a reply the handler cuts
short resets the client's stream, so half a download never looks like a whole one.
"""

import asyncio
import contextlib
import datetime as dt
import ipaddress
import logging
import os
import re
import socket
import ssl
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, Self, override

import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.exceptions
import h2.settings
from aioquic.asyncio import serve as quic_serve
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3_ALPN, ErrorCode, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import (
    ConnectionTerminated,
    QuicEvent,
    StopSendingReceived,
    StreamReset,
)
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from jarvis import logfiles
from jarvis_host.webchat.images import MAX_IMAGE_BYTES
from jarvis_host.webchat.server import Server

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from types import TracebackType

    from aioquic.asyncio.protocol import QuicStreamHandler
    from aioquic.asyncio.server import QuicServer
    from aioquic.quic.connection import NetworkAddress, QuicConnection

    from jarvis_host.webchat.server import Site

log = logging.getLogger(__name__)

LOOPBACK = "127.0.0.1"
MAX_STREAMS_PER_CONN = 32
MAX_TCP_CONNS = 64
MAX_RESPONSE_HEAD = 32 * 1024
READ_CHUNK = 16 * 1024
STREAM_BUFFER = 1024 * 1024  # of one reply kept for a client that has not taken it yet
MAX_PENDING_H2_BYTES = 2 * STREAM_BUFFER  # a last guard: the wait for room keeps a stream below it
TCP_IDLE_S = 60
_MAX_LENGTH_DIGITS = 10
_DECLARED_LENGTH = re.compile(rb"\r\ncontent-length: (\d+)\r\n")
_VISIBLE_ASCII = re.compile(rb"[!-~]+")
CERT_VALID_DAYS = 365
CERT_RENEW_DAYS = 7
_METHOD_RE = re.compile(rb"^[A-Z]{3,16}$")
_HEADER_NAME_RE = re.compile(rb"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_HOP_HEADERS = frozenset(
    {b"connection", b"keep-alive", b"proxy-connection", b"te", b"transfer-encoding", b"upgrade"}
)


def alt_svc(port: int) -> str:
    """Return the `Alt-Svc` header that tells a client of HTTP/3 on `port`."""
    return f'h3=":{port}"; ma=86400'


def san_entries(hostnames: Sequence[str]) -> list[x509.GeneralName]:
    """Build Subject Alternative Names for loopback plus any extra valid hostnames."""
    entries: list[x509.GeneralName] = [
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        x509.IPAddress(ipaddress.ip_address("::1")),
        x509.DNSName("localhost"),
    ]
    seen_dns = {"localhost"}
    seen_ip = {"127.0.0.1", "::1"}
    for raw in hostnames:
        name = raw.strip().lower().strip("[]")
        if not name:
            continue
        try:
            addr = ipaddress.ip_address(name)
        except ValueError:
            if name not in seen_dns and "\r" not in name and "\n" not in name:
                seen_dns.add(name)
                entries.append(x509.DNSName(name))
        else:
            text = str(addr)
            if text not in seen_ip:
                seen_ip.add(text)
                entries.append(x509.IPAddress(addr))
    return entries


def _cert_still_valid(cert_path: Path, key_path: Path, names: list[x509.GeneralName]) -> bool:
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except OSError, ValueError, x509.ExtensionNotFound:
        return False
    now = dt.datetime.now(dt.UTC)
    renew_before = now + dt.timedelta(days=CERT_RENEW_DAYS)
    return (
        key.public_key() == cert.public_key()
        and all(name in san for name in names)
        and cert.not_valid_before_utc <= now
        and cert.not_valid_after_utc > renew_before
    )


def _write_private(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        Path(name).replace(path)
    finally:
        Path(name).unlink(missing_ok=True)


def ensure_self_signed_cert(directory: Path, hostnames: Sequence[str] = ()) -> tuple[Path, Path]:
    """Create or reuse a private self-signed ECDSA P-256 certificate in `directory`."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    names = san_entries(hostnames)
    if _cert_still_valid(cert_path, key_path, names):
        return cert_path, key_path
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "jarvis-webchat")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=CERT_VALID_DAYS))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    _write_private(key_path, key_pem)
    _write_private(cert_path, cert_pem)
    return cert_path, key_path


def _clean_header_value(value: bytes) -> bytes:
    """Validate an HTTP header value against CR/LF/NUL injection.

    Raises:
        ValueError: the value contains forbidden control characters.
    """
    if b"\r" in value or b"\n" in value or b"\x00" in value:
        msg = "invalid header value"
        raise ValueError(msg)
    return value


def encode_http1_request(headers: Sequence[tuple[bytes, bytes]]) -> bytes:
    """Translate HTTP/2 or HTTP/3 headers into a validated HTTP/1.1 request head.

    Raises:
        ValueError: duplicate or invalid framing, request line or header.
    """
    pseudo: dict[bytes, bytes] = {}
    regular: list[tuple[bytes, bytes]] = []
    for raw_name, raw_value in headers:
        name = raw_name.lower()
        value = _clean_header_value(raw_value)
        if name.startswith(b":"):
            if name in pseudo:
                msg = "duplicate pseudo-header"
                raise ValueError(msg)
            pseudo[name] = value
        elif not _HEADER_NAME_RE.fullmatch(name) or name in {b"transfer-encoding", b"expect"}:
            msg = "invalid request header"
            raise ValueError(msg)
        elif name not in _HOP_HEADERS:
            regular.append((name, value))

    method = pseudo.get(b":method", b"")
    target = pseudo.get(b":path", b"")
    if not _METHOD_RE.fullmatch(method) or not (
        target.startswith(b"/") and _VISIBLE_ASCII.fullmatch(target)
    ):
        msg = "invalid request line"
        raise ValueError(msg)

    hosts = [value for name, value in regular if name == b"host"]
    authority = pseudo.get(b":authority", hosts[0] if hosts else b"")
    if not authority or (hosts and hosts != [authority]) or not _VISIBLE_ASCII.fullmatch(authority):
        msg = "invalid request authority"
        raise ValueError(msg)

    lengths = [value for name, value in regular if name == b"content-length"]
    if lengths and (
        len(lengths) != 1 or not lengths[0].isdigit() or len(lengths[0]) > _MAX_LENGTH_DIGITS
    ):
        msg = "invalid Content-Length"
        raise ValueError(msg)

    lines = [b" ".join((method, target, b"HTTP/1.1")), b"host: " + authority]
    lines.extend(
        name + b": " + value for name, value in regular if name not in {b"host", b"cookie"}
    )
    # Browsers send each cookie in a field of its own (RFC 9113 section 8.2.3).
    if cookies := [value for name, value in regular if name == b"cookie"]:
        lines.append(b"cookie: " + b"; ".join(cookies))
    lines.append(b"connection: close")
    return b"\r\n".join(lines) + b"\r\n\r\n"


def parse_http1_response_head(
    head: bytes,
) -> tuple[list[tuple[bytes, bytes]], bool]:
    """Parse an HTTP/1.1 response head into H2/H3 header tuples and a chunked flag."""
    lines = head.split(b"\r\n")
    _, _, tail = lines[0].partition(b" ")
    status = tail.partition(b" ")[0]
    status = status if status.isdigit() else b"502"
    headers: list[tuple[bytes, bytes]] = [(b":status", status)]
    chunked = False
    for line in lines[1:]:
        if b":" not in line:
            continue
        raw_name, raw_value = line.split(b":", 1)
        name = raw_name.strip().lower()
        value = raw_value.strip()
        if name == b"transfer-encoding" and b"chunked" in value.lower():
            chunked = True
        if name in _HOP_HEADERS or not name:
            continue
        headers.append((name, value))
    return headers, chunked


async def _no_wait() -> None:
    """Take the next piece at once: nobody is behind."""


class _Signal:
    """Wake every waiting stream at once, and each looks at its own room again."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def wake(self) -> None:
        self._event.set()
        self._event = asyncio.Event()

    async def wait(self) -> None:
        await self._event.wait()


class ResponseReader:
    """Read an HTTP/1.1 response incrementally from one end of a `socketpair`."""

    def __init__(
        self,
        sock: socket.socket,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        """Read from `sock` asynchronously on `loop`."""
        self._sock = sock
        self._loop = loop
        self._buf = bytearray()

    async def read_head(self) -> bytes:
        """Read until the HTTP/1.1 header terminator.

        Raises:
            ValueError: the response head exceeded `MAX_RESPONSE_HEAD`.
            EOFError: the handler closed before sending headers.
        """
        sep = b"\r\n\r\n"
        while True:
            idx = self._buf.find(sep)
            if idx != -1:
                head = bytes(self._buf[:idx])
                del self._buf[: idx + len(sep)]
                return head
            if len(self._buf) >= MAX_RESPONSE_HEAD:
                msg = "response head too large"
                raise ValueError(msg)
            chunk = await self._loop.sock_recv(self._sock, READ_CHUNK)
            if not chunk:
                msg = "empty response from handler"
                raise EOFError(msg)
            self._buf.extend(chunk)

    async def _read_line(self) -> bytes:
        while True:
            idx = self._buf.find(b"\r\n")
            if idx != -1:
                line = bytes(self._buf[:idx])
                del self._buf[: idx + 2]
                return line
            chunk = await self._loop.sock_recv(self._sock, READ_CHUNK)
            if not chunk:
                return b""
            self._buf.extend(chunk)

    async def _read_exact(self, size: int) -> bytes:
        while len(self._buf) < size:
            chunk = await self._loop.sock_recv(self._sock, max(READ_CHUNK, size - len(self._buf)))
            if not chunk:
                break
            self._buf.extend(chunk)
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    async def _read_some(self, limit: int) -> bytes:
        if not self._buf:
            self._buf.extend(await self._loop.sock_recv(self._sock, READ_CHUNK))
        out = bytes(self._buf[:limit])
        del self._buf[:limit]
        return out

    async def stream_chunked(
        self, emit: Callable[[bytes], None], room: Callable[[], Awaitable[None]] = _no_wait
    ) -> bool:
        """Decode RFC 9112 chunked transfer encoding and pass the payload to `emit` as it comes.

        Each read of the payload waits for `room`. Returns whether the last chunk arrived.
        """
        while True:
            line = await self._read_line()
            if not line:
                return False
            size_hex = line.split(b";", 1)[0].strip()
            try:
                size = int(size_hex, 16)
            except ValueError:
                return False
            if size <= 0:
                return size == 0
            while size:
                await room()
                data = await self._read_some(size)
                if not data:
                    return False
                emit(data)
                size -= len(data)
            await self._read_exact(2)  # trailing CRLF

    async def stream_raw(
        self,
        emit: Callable[[bytes], None],
        room: Callable[[], Awaitable[None]] = _no_wait,
        *,
        length: int | None = None,
    ) -> bool:
        """Forward remaining unchunked response bytes to `emit` until EOF.

        Each read waits for `room`. Returns whether the `length` the handler gave arrived; without
        one, EOF is the only end there is.

        Raises:
            OSError: the socket failed before `length` bytes arrived.
        """
        sent = len(self._buf)
        if self._buf:
            emit(bytes(self._buf))
            self._buf.clear()
        while True:
            await room()
            try:
                chunk = await self._loop.sock_recv(self._sock, READ_CHUNK)
            except OSError:
                if length is not None and sent >= length:  # a handler that left the request unread
                    return True
                raise
            if not chunk:
                return length is None or sent >= length
            sent += len(chunk)
            emit(chunk)


class _StreamOutput[T](Protocol):
    def __call__(self, value: T, /, *, end: bool) -> None: ...


class StreamBridge:
    """One active H3 or H2 stream bridged over a `socketpair` into `Server`."""

    def __init__(
        self,
        backend: Server,
        loop: asyncio.AbstractEventLoop,
        client_addr: tuple[str, int],
        *,
        on_headers: _StreamOutput[list[tuple[bytes, bytes]]],
        on_data: _StreamOutput[bytes],
    ) -> None:
        """Create a socketpair bridge into `backend` for one H2/H3 stream."""
        self._loop = loop
        self._on_headers = on_headers
        self._on_data = on_data
        # A front end sets these two before `start`: `room` returns once its stream can take
        # more of the reply, and `on_reset` ends one whose reply the handler cut short.
        self.room: Callable[[], Awaitable[None]] = _no_wait
        self.on_reset: Callable[[], None] = lambda: None
        self._head_only = False
        self._closed = False
        self._body_ended = False
        self._body_bytes = 0
        self._write_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        handler_sock, bridge_sock = socket.socketpair()
        handler_sock.settimeout(10)
        bridge_sock.settimeout(0)
        self._sock = bridge_sock
        self._backend = backend
        self._handler_sock = handler_sock
        self._client_addr = client_addr
        self._writer_task: asyncio.Task[None] | None = None
        self._reader_task: asyncio.Task[None] | None = None

        self._started = False

    def start(self, head_bytes: bytes, *, end_stream: bool) -> None:
        """Hand the backend socket to `Server` and begin pumping request and response."""
        declared = _DECLARED_LENGTH.search(head_bytes)
        if declared and int(declared[1]) > MAX_IMAGE_BYTES:
            self._refuse_body()  # The handler may answer the head before the body is counted.
            return
        self._started = True
        self._head_only = head_bytes.startswith(b"HEAD ")
        self._backend.process_request(self._handler_sock, self._client_addr)
        self._write_queue.put_nowait(head_bytes)
        self.feed(b"", end_stream=end_stream)
        self._writer_task = self._loop.create_task(self._pump_request())
        self._reader_task = self._loop.create_task(self._pump_response())

    def feed(self, data: bytes, *, end_stream: bool) -> None:
        """Queue request body bytes up to `MAX_IMAGE_BYTES`, returning 413 if exceeded."""
        if self._closed or self._body_ended:
            return
        self._body_bytes += len(data)
        if self._body_bytes > MAX_IMAGE_BYTES:
            self._refuse_body()
            return
        if data:
            self._write_queue.put_nowait(data)
        if end_stream:
            self._body_ended = True
            self._write_queue.put_nowait(None)

    def _refuse_body(self) -> None:
        self._on_headers([(b":status", b"413"), (b"content-length", b"0")], end=True)
        self.abort()

    def abort(self) -> None:
        """Cancel bridge tasks and close the underlying sockets."""
        if self._closed:
            return
        self._closed = True
        for task in (self._writer_task, self._reader_task):
            if task is not None and not task.done():
                task.cancel()
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self._sock.close()
        if not self._started:
            with contextlib.suppress(OSError):
                self._handler_sock.close()

    async def _pump_request(self) -> None:
        try:
            while not self._closed:
                chunk = await self._write_queue.get()
                if chunk is None:
                    # Its end is not told: it would read as the client leaving, and the handler
                    # knows from the length how much comes.
                    return
                await self._loop.sock_sendall(self._sock, chunk)
        except OSError, asyncio.CancelledError:
            pass

    async def _pump_response(self) -> None:
        reader = ResponseReader(self._sock, self._loop)
        headers_sent = False
        try:  # ruff: ignore[too-many-statements-in-try-clause] - one response and its error path
            raw_head = await reader.read_head()
            headers, chunked = parse_http1_response_head(raw_head)
            if self._closed:
                return
            self._on_headers(headers, end=False)
            headers_sent = True
            if await self._pump_body(reader, dict(headers), chunked=chunked):
                self._emit_chunk(b"", end=True)
            else:
                self._cut_short()
        except OSError, ValueError, EOFError:
            if not self._closed:
                if not headers_sent:
                    self._on_headers([(b":status", b"502"), (b"content-length", b"0")], end=True)
                else:
                    self.on_reset()
        except asyncio.CancelledError:
            pass
        finally:
            self._closed = True
            if self._writer_task is not None and not self._writer_task.done():
                self._writer_task.cancel()
            with contextlib.suppress(OSError):
                self._sock.close()

    def _cut_short(self) -> None:
        """Reset the client's stream, unless it ended meanwhile."""
        if not self._closed:
            self.on_reset()

    async def _pump_body(
        self, reader: ResponseReader, headers: dict[bytes, bytes], *, chunked: bool
    ) -> bool:
        bodiless = self._head_only or headers[b":status"] in {b"204", b"304"}
        if chunked and not bodiless:
            return await reader.stream_chunked(self._emit_chunk, self.room)
        given = headers.get(b"content-length", b"")
        length = 0 if bodiless else int(given) if given.isdigit() else None
        return await reader.stream_raw(self._emit_chunk, self.room, length=length)

    def _emit_chunk(self, data: bytes, *, end: bool = False) -> None:
        if not self._closed and (data or end):
            self._on_data(data, end=end)


class _H3Protocol(QuicConnectionProtocol):
    """Serve HTTP/3 over QUIC for Jarvis Chat."""

    def __init__(
        self,
        quic: QuicConnection,
        stream_handler: QuicStreamHandler | None = None,
        *,
        backend: Server,
    ) -> None:
        super().__init__(quic, stream_handler)
        self._backend = backend
        self._http = H3Connection(self._quic)
        self._streams: dict[int, StreamBridge] = {}
        self._loop = asyncio.get_running_loop()
        self._progress = _Signal()

    @override
    def datagram_received(self, data: bytes | str, addr: NetworkAddress) -> None:
        super().datagram_received(data, addr)
        self._progress.wake()  # it may have acknowledged what a stream was holding

    async def _room(self, stream_id: int) -> None:
        while self._unacknowledged(stream_id) >= STREAM_BUFFER:
            await self._progress.wait()

    def _unacknowledged(self, stream_id: int) -> int:
        # aioquic has no public count of what a stream still holds. Its sender keeps every byte
        # written until the peer acknowledges it, and drops the stream once all of them are.
        stream = self._quic._streams.get(stream_id)  # ruff: ignore[private-member-access]
        if stream is None:
            return 0
        return len(stream.sender._buffer)  # ruff: ignore[private-member-access]

    @override
    def quic_event_received(self, event: QuicEvent) -> None:
        # A client that stops a download sends STOP_SENDING: what it was sent is never acknowledged.
        if isinstance(event, StreamReset | StopSendingReceived):
            bridge = self._streams.pop(event.stream_id, None)
            if bridge is not None:
                bridge.abort()
        elif isinstance(event, ConnectionTerminated):
            self._abort_all()
        for h3_event in self._http.handle_event(event):
            if isinstance(h3_event, HeadersReceived):
                self._handle_headers(h3_event)
            elif isinstance(h3_event, DataReceived):
                self._handle_data(h3_event)

    def _handle_headers(self, event: HeadersReceived) -> None:
        if event.stream_id in self._streams:
            return
        if len(self._streams) >= MAX_STREAMS_PER_CONN:
            self._send_error(event.stream_id, b"503")
            return
        try:
            head = encode_http1_request(event.headers)
        except ValueError:
            self._send_error(event.stream_id, b"400")
            return
        stream_id = event.stream_id

        def send_headers(headers: list[tuple[bytes, bytes]], *, end: bool) -> None:
            with contextlib.suppress(Exception):
                self._http.send_headers(stream_id, headers, end_stream=end)
                self.transmit()
            if end:
                self._streams.pop(stream_id, None)

        def send_data(data: bytes, *, end: bool) -> None:
            with contextlib.suppress(Exception):
                self._http.send_data(stream_id, data, end_stream=end)
                self.transmit()
            if end:
                self._streams.pop(stream_id, None)

        def reset_response() -> None:
            with contextlib.suppress(Exception):
                self._quic.reset_stream(stream_id, ErrorCode.H3_INTERNAL_ERROR)
                self.transmit()
            self._streams.pop(stream_id, None)

        bridge = StreamBridge(
            self._backend,
            self._loop,
            (LOOPBACK, 0),
            on_headers=send_headers,
            on_data=send_data,
        )
        bridge.on_reset = reset_response
        bridge.room = lambda: self._room(stream_id)
        self._streams[stream_id] = bridge
        bridge.start(head, end_stream=event.stream_ended)

    def _handle_data(self, event: DataReceived) -> None:
        bridge = self._streams.get(event.stream_id)
        if bridge is not None:
            bridge.feed(event.data, end_stream=event.stream_ended)

    def _send_error(self, stream_id: int, status: bytes) -> None:
        with contextlib.suppress(Exception):
            self._http.send_headers(
                stream_id, [(b":status", status), (b"content-length", b"0")], end_stream=True
            )
            self.transmit()

    def _abort_all(self) -> None:
        for bridge in list(self._streams.values()):
            bridge.abort()
        self._streams.clear()

    @override
    def connection_lost(self, exc: Exception | None) -> None:
        self._abort_all()
        super().connection_lost(exc)


class H2Session:
    """Translate one TCP client's HTTP/2 streams into requests to the handler."""

    def __init__(self, writer: asyncio.StreamWriter, backend: Server) -> None:
        """Initialize an HTTP/2 server state machine bound to `writer` and `backend`."""
        self.writer = writer
        self.backend = backend
        self.loop = asyncio.get_running_loop()
        self.conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding=None)
        )
        self.streams: dict[int, StreamBridge] = {}
        self.pending: dict[int, bytearray] = {}
        self.ended: set[int] = set()
        self.progress = _Signal()
        self.written_at = self.loop.time()

    def flush(self) -> None:
        """Write any queued HTTP/2 frames to the TLS stream."""
        if data := self.conn.data_to_send():
            self.writer.write(data)
            self.written_at = self.loop.time()

    async def room(self, stream: int) -> None:
        """Wait until the connection and `stream` can take more of its reply."""
        while True:
            await self.writer.drain()
            if len(self.pending.get(stream, b"")) < STREAM_BUFFER:
                return
            await self.progress.wait()

    def reset(self, stream: int) -> None:
        """Drop pending buffers and abort the bridge for `stream`."""
        self.pending.pop(stream, None)
        self.ended.discard(stream)
        if bridge := self.streams.pop(stream, None):
            bridge.abort()
        self.progress.wake()

    def cut_short(self, stream: int) -> None:
        """Reset `stream`: the handler stopped before the reply was whole."""
        with contextlib.suppress(h2.exceptions.H2Error):
            self.conn.reset_stream(stream, h2.errors.ErrorCodes.INTERNAL_ERROR)
            self.flush()
        self.reset(stream)

    def drain(self, stream: int) -> None:
        """Send buffered body chunks for `stream` within the flow-control window."""
        try:
            self._send_pending(stream)
        except h2.exceptions.H2Error:  # reset by the client, in the same read as its window
            self.reset(stream)

    def _send_pending(self, stream: int) -> None:
        buf = self.pending.get(stream)
        while buf:
            size = min(
                len(buf),
                self.conn.local_flow_control_window(stream),
                self.conn.max_outbound_frame_size,
            )
            if size <= 0:
                return
            self.conn.send_data(stream, bytes(buf[:size]))
            del buf[:size]
            self.progress.wake()
        self.pending.pop(stream, None)
        if stream in self.ended:
            self.conn.end_stream(stream)
            self.reset(stream)

    def headers(self, stream: int, headers: list[tuple[bytes, bytes]], *, end: bool) -> None:
        """Send response headers for `stream`, resetting on protocol error."""
        try:
            self.conn.send_headers(stream, headers, end_stream=end)
            self.flush()
        except h2.exceptions.H2Error:
            self.reset(stream)
        if end:
            self.reset(stream)

    def data(self, stream: int, data: bytes, *, end: bool) -> None:
        """Buffer and send response body data for `stream`, resetting if backpressure overflows."""
        try:  # ruff: ignore[too-many-statements-in-try-clause] - one stream update
            if data:
                self.pending.setdefault(stream, bytearray()).extend(data)
            if end:
                self.ended.add(stream)
            if len(self.pending.get(stream, b"")) > MAX_PENDING_H2_BYTES:
                self.conn.reset_stream(stream)
                self.reset(stream)
            else:
                self.drain(stream)
            self.flush()
        except h2.exceptions.H2Error:
            self.reset(stream)

    def request(self, event: h2.events.RequestReceived) -> None:
        """Start a bridged request for an incoming HTTP/2 `RequestReceived` event."""
        stream = event.stream_id
        try:
            head = encode_http1_request([(bytes(k), bytes(v)) for k, v in event.headers])
        except ValueError:
            self.headers(stream, [(b":status", b"400"), (b"content-length", b"0")], end=True)
            return
        bridge = StreamBridge(
            self.backend,
            self.loop,
            (LOOPBACK, 0),
            on_headers=lambda headers, end: self.headers(stream, headers, end=end),
            on_data=lambda data, end: self.data(stream, data, end=end),
        )
        bridge.on_reset = lambda: self.cut_short(stream)
        bridge.room = lambda: self.room(stream)
        self.streams[stream] = bridge
        bridge.start(head, end_stream=event.stream_ended is not None)

    def event(self, event: h2.events.Event) -> None:
        """Dispatch one decoded HTTP/2 event."""
        if isinstance(event, h2.events.RequestReceived):
            self.request(event)
        elif isinstance(event, h2.events.DataReceived):
            self.conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
            if bridge := self.streams.get(event.stream_id):
                bridge.feed(event.data, end_stream=event.stream_ended is not None)
        elif isinstance(event, h2.events.StreamEnded):
            if bridge := self.streams.get(event.stream_id):
                bridge.feed(b"", end_stream=True)
        elif isinstance(event, h2.events.WindowUpdated):
            self.resume(event.stream_id)
        elif isinstance(event, h2.events.RemoteSettingsChanged):
            self.resume(0)  # a larger initial window sends no WindowUpdated
        elif isinstance(event, h2.events.StreamReset):
            self.reset(event.stream_id)

    def resume(self, stream: int | None) -> None:
        """Send what waited for window: on `stream`, or on every stream for 0."""
        for waiting in [stream] if stream else list(self.pending):
            if waiting in self.pending or waiting in self.ended:
                self.drain(waiting)

    async def _receive(self, reader: asyncio.StreamReader) -> bytes:
        """Read from the client, which may stay silent for long while it takes a reply.

        Raises:
            TimeoutError: nothing was read or written for `TCP_IDLE_S`.
        """
        while True:
            try:
                return await asyncio.wait_for(reader.read(READ_CHUNK), TCP_IDLE_S)
            except TimeoutError:
                if self.loop.time() - self.written_at >= TCP_IDLE_S:
                    raise

    async def run(self, reader: asyncio.StreamReader) -> None:
        """Run the HTTP/2 read/write loop until EOF, idle timeout, or connection termination."""
        self.conn.initiate_connection()
        self.conn.update_settings(
            {
                h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: MAX_STREAMS_PER_CONN,
            }
        )
        self.flush()
        try:  # ruff: ignore[too-many-statements-in-try-clause] - one read loop
            await self.writer.drain()
            while raw := await self._receive(reader):
                for event in self.conn.receive_data(raw):
                    if isinstance(event, h2.events.ConnectionTerminated):
                        return
                    self.event(event)
                self.flush()
                await self.writer.drain()
        except OSError, h2.exceptions.H2Error:
            pass
        finally:
            for stream in list(self.streams):
                self.reset(stream)


async def serve_http1(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, backend: Server
) -> None:
    """Serve HTTP/1.1 over TLS using the loopback handler."""
    loop = asyncio.get_running_loop()
    handler_sock, bridge_sock = socket.socketpair()
    handler_sock.settimeout(10)
    bridge_sock.settimeout(0)
    backend.process_request(handler_sock, (LOOPBACK, 0))

    async def upload() -> None:
        try:
            while data := await reader.read(READ_CHUNK):
                await loop.sock_sendall(bridge_sock, data)
        finally:
            with contextlib.suppress(OSError):
                bridge_sock.shutdown(socket.SHUT_WR)

    task = asyncio.create_task(upload())
    try:
        while chunk := await loop.sock_recv(bridge_sock, READ_CHUNK):
            writer.write(chunk)
            await writer.drain()
    finally:
        try:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:  # the server may stop in the middle of this wait
            bridge_sock.close()


_LOUD = logfiles.Pace(20, 60.0)  # anybody can make a connection fail


def _failed_alone(_loop: asyncio.AbstractEventLoop, context: dict[str, object]) -> None:
    """Log an exception nobody waited for; the loop's own report repeats its message."""
    if not _LOUD.allows():
        return
    exc = context.get("exception")
    log.warning(
        "a connection failed: %s", exc if isinstance(exc, Exception) else "without an exception"
    )


class TlsHttp3Server:
    """Loopback HTTPS server speaking HTTP/3 (QUIC/UDP), HTTP/2 (TLS/TCP), and HTTP/1.1."""

    def __init__(
        self,
        port: int,
        site: Site,
        certfile: Path,
        keyfile: Path,
        *,
        host: str = LOOPBACK,
    ) -> None:
        """Start the loopback TLS and QUIC listeners."""
        self._host = host
        self._requested_port = port
        self._certfile = certfile
        self._keyfile = keyfile
        self._backend = Server(0, site, bind=False)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop_event: asyncio.Event | None = None
        self._start_error: BaseException | None = None
        self._bound_port = port
        self._closed = False
        self._start_background()

    @property
    def site(self) -> Site:
        """The site served on TCP and UDP."""
        return self._backend.site

    @property
    def server_address(self) -> tuple[str, int]:
        """The bound `(host, port)` pair served over both TCP TLS and UDP QUIC."""
        return (self._host, self._bound_port)

    @property
    def port(self) -> int:
        """The bound TCP/UDP port."""
        return self._bound_port

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """The event loop both listeners run on."""
        return self._loop

    def _start_background(self) -> None:
        self._thread = threading.Thread(target=self._run_loop, name="jarvis-h3", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=10.0)
        if self._start_error is not None:
            raise self._start_error
        if not self._ready.is_set():
            msg = "HTTPS/HTTP3 listener failed to start in time"
            raise TimeoutError(msg)

    def _run_loop(self) -> None:
        try:
            asyncio.run(self._serve())
        except Exception as exc:
            if self._ready.is_set():
                raise
            self._start_error = exc
            self._ready.set()

    def _ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=str(self._certfile), keyfile=str(self._keyfile))
        ctx.set_alpn_protocols(["h2", "http/1.1"])
        return ctx

    def _quic_config(self) -> QuicConfiguration:
        cfg = QuicConfiguration(
            is_client=False,
            alpn_protocols=list(H3_ALPN),
            idle_timeout=60.0,
        )
        cfg.load_cert_chain(str(self._certfile), str(self._keyfile))
        return cfg

    async def _serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._loop.set_exception_handler(_failed_alone)
        ssl_ctx = self._ssl_context()
        quic_cfg = self._quic_config()
        tcp_sem = asyncio.Semaphore(MAX_TCP_CONNS)

        async def on_tcp(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            if tcp_sem.locked():
                writer.close()
                return
            async with tcp_sem:
                ssl_obj = writer.get_extra_info("ssl_object")
                alpn = ssl_obj.selected_alpn_protocol() if ssl_obj is not None else None
                try:
                    if alpn == "h2":
                        await H2Session(writer, self._backend).run(reader)
                    else:
                        await serve_http1(reader, writer, self._backend)
                except OSError:
                    pass
                finally:
                    writer.close()

        tcp_server, quic_server, bound_port = await self._bind_both(on_tcp, ssl_ctx, quic_cfg)
        self._bound_port = bound_port
        if not self.site.origin:
            origin = f"https://{self._host}:{bound_port}"
            self._backend.site = replace(self.site, origin=origin, loopback=origin)
        self._backend.alt_svc = alt_svc(bound_port)
        self._stop_event = asyncio.Event()
        self._ready.set()
        try:
            await self._stop_event.wait()
        finally:
            quic_server.close()
            tcp_server.close()
            await tcp_server.wait_closed()

    async def _bind_both(
        self,
        on_tcp: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
        ssl_ctx: ssl.SSLContext,
        quic_cfg: QuicConfiguration,
    ) -> tuple[asyncio.Server, QuicServer, int]:
        attempts = 1 if self._requested_port != 0 else 8
        last_err: OSError | None = None
        for _ in range(attempts):
            tcp_server = await asyncio.start_server(
                on_tcp,
                host=self._host,
                port=self._requested_port,
                ssl=ssl_ctx,
            )
            sockets = tcp_server.sockets
            if not sockets:
                msg = "HTTPS listener has no socket"
                raise OSError(msg)
            bound_port = int(sockets[0].getsockname()[1])
            try:
                quic_server = await quic_serve(
                    self._host,
                    bound_port,
                    configuration=quic_cfg,
                    create_protocol=lambda quic, stream_handler=None: _H3Protocol(
                        quic, stream_handler, backend=self._backend
                    ),
                    retry=True,
                )
            except OSError as exc:
                tcp_server.close()
                await tcp_server.wait_closed()
                last_err = exc
                continue
            return tcp_server, quic_server, bound_port
        raise last_err or OSError("could not bind TCP and UDP on the same port")

    def serve_forever(self) -> None:
        """Block until `shutdown()` is called or the process receives Ctrl+C."""
        if self._thread is None:
            return
        try:
            while self._thread.is_alive():
                self._thread.join(timeout=0.5)
        except KeyboardInterrupt:
            self.shutdown()

    def shutdown(self) -> None:
        """Stop accepting new HTTP/3, HTTP/2, and HTTP/1.1 connections."""
        if self._loop is not None and self._stop_event is not None and not self._loop.is_closed():
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._stop_event.set)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5.0)

    def server_close(self) -> None:
        """Ensure the background loop and internal handler pool are closed."""
        if self._closed:
            return
        self._closed = True
        self.shutdown()
        self._backend.server_close()

    def __enter__(self) -> Self:
        """Return the running listener."""
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        """Stop the listeners and request handlers."""
        self.server_close()
