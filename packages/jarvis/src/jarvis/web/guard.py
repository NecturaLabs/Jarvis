"""An HTTP client that reaches only public internet addresses, checked at every connection.

Which page Jarvis opens is decided by text from outside (a search result), so a URL must never
reach this PC, the home network or a cloud metadata address. Before a connection is opened the
host name is resolved here, every address it resolves to must be a public one, and the
connection goes to the address that was checked: a name cannot pass the check with a public
address and then connect to a private one. A public address on one of this PC's own networks (its
own, or the home network's global IPv6 prefix, reached without a router) counts as private too.
Only ports 80 and 443 are reached. Each redirect is a
new request (the client never follows them itself), checked the same way. TLS still verifies the
certificate against the host name in the URL.
"""

import ipaddress
import socket
import sys
import threading
import time
import zlib
from collections import OrderedDict
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

import httpcore
import httpx

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator

_LIMITS = contract.WEB["limits"]
ALLOWED_PORTS = frozenset({80, 443})
DNS_TIMEOUT_S: float = _LIMITS["name_s"]
MAX_ANSWER_BYTES: int = _LIMITS["answer_bytes"]
# The whole of one answer from a fixed service, however slowly it arrives (`TIMEOUT` is per read).
ANSWER_LIMIT_S: float = _LIMITS["answer_s"]
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")  # IPv4-translated (SIIT), RFC 2765
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
# Deprecated (RFC 3879), and Python calls it global, but a network may still route it as its own.
_SITE_LOCAL = ipaddress.ip_network("fec0::/10")
# Special-purpose addresses Python 3.14 takes for global ones: segment routing's (RFC 9602) and the
# dummy prefix (RFC 9780).
_NOT_ROUTED = (ipaddress.ip_network("5f00::/16"), ipaddress.ip_network("100:0:0:1::/64"))
# Linux's routing tables and addresses: which networks this PC reaches without a router.
NET_FILES = Path("/proc/net")
_RTF_GATEWAY = 0x2
_RTF_REJECT = 0x200
# The widest route without a router taken as a network of this PC's own; a wider one (`0.0.0.0/1`,
# `2000::/3`) is a VPN's share of the internet.
_WIDEST_LINK: dict[int, int] = {4: _LIMITS["widest_link_v4"], 6: _LIMITS["widest_link_v6"]}
_LOW_32_BITS = 0xFFFFFFFF
# Generic on purpose: no request names the owner, this machine or the project.
USER_AGENT: str = contract.WEB["user_agent"]
TIMEOUT = httpx.Timeout(_LIMITS["read_s"], connect=_LIMITS["connect_s"])
PLAIN_HOSTS: int = _LIMITS["plain_hosts"]  # sites remembered as answering only over HTTP/1.1
# A request extension: the seconds the whole answer, headers included, may take. `TIMEOUT` is per
# read, so a server that sends a byte every few seconds would otherwise hold a request for hours.
WITHIN = "within"

type Resolver = Callable[..., list[tuple[Any, ...]]]
type _Network = ipaddress.IPv4Network | ipaddress.IPv6Network

# httpcore's errors as the httpx errors of the same meaning, most specific first.
_ERRORS: tuple[tuple[type[Exception], type[httpx.TransportError]], ...] = (
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
    (httpcore.LocalProtocolError, httpx.LocalProtocolError),
    (httpcore.UnsupportedProtocol, httpx.UnsupportedProtocol),
    (httpcore.ProtocolError, httpx.ProtocolError),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.TimeoutException, httpx.TimeoutException),
)


class BlockedDestinationError(httpcore.ConnectError):
    """The destination is not a public internet address on an allowed port."""


def is_public(address: str) -> bool:
    """Return whether an IP address is a public (global unicast) one.

    An IPv4 address carried in IPv6 is judged as that IPv4 address: mapped (`::ffff:10.0.0.1`,
    which Python does itself), NAT64 (`64:ff9b::a00:1`) and IPv4-translated (`::ffff:0:a00:1`).
    The deprecated IPv4-compatible form
    (`::10.0.0.1`) is refused outright.
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _IPV4_COMPATIBLE or ip in _SITE_LOCAL or any(ip in net for net in _NOT_ROUTED):
            return False
        if ip in _NAT64 or ip in _TRANSLATED:
            return is_public(str(ipaddress.IPv4Address(int(ip) & _LOW_32_BITS)))
    return ip.is_global and not ip.is_multicast


def _lines(name: str) -> list[list[str]]:
    """Return the fields of each line of one of `NET_FILES`."""
    text = (NET_FILES / name).read_text(encoding="ascii", errors="replace")
    return [line.split() for line in text.splitlines()]


def _optional_lines(name: str) -> list[list[str]] | None:
    """Return IPv6 data, or None if the kernel does not expose this file."""
    try:
        return _lines(name)
    except FileNotFoundError:
        return None


def _ipv4(field: str) -> ipaddress.IPv4Address:
    """Return an address `/proc/net/route` writes: the hex of the bytes in the machine's order."""
    return ipaddress.IPv4Address(int(field, 16).to_bytes(4, sys.byteorder))


def _links_v4() -> list[_Network]:
    found: list[_Network] = []
    for fields in _lines("route")[1:]:
        try:
            if int(fields[3], 16) & (_RTF_GATEWAY | _RTF_REJECT) or int(fields[2], 16):
                continue
            net = ipaddress.IPv4Network(f"{_ipv4(fields[1])}/{_ipv4(fields[7])}", strict=False)
        except IndexError, ValueError:
            continue
        if net.prefixlen >= _WIDEST_LINK[4]:
            found.append(net)
    return found


def _own_v4() -> list[_Network]:
    """Read the /32 host LOCAL entries from the IPv4 forwarding tables."""
    found: set[ipaddress.IPv4Network] = set()
    leaf = ""
    for fields in _lines("fib_trie"):
        if fields and fields[0] == "|--":
            _, leaf = fields
        elif leaf and fields == ["/32", "host", "LOCAL"]:
            found.add(ipaddress.IPv4Network(leaf))
    return list(found)


def _links_v6(lines: list[list[str]]) -> list[_Network]:
    found: list[_Network] = []
    for fields in lines:
        try:
            if int(fields[8], 16) & (_RTF_GATEWAY | _RTF_REJECT) or int(fields[4], 16):
                continue
            net = ipaddress.IPv6Network((int(fields[0], 16), int(fields[1], 16)))
        except IndexError, ValueError:
            continue
        if net.prefixlen >= _WIDEST_LINK[6]:
            found.append(net)
    return found


def _own_v6(lines: list[list[str]]) -> list[_Network]:
    found: list[_Network] = []
    for fields in lines:
        try:
            found.append(ipaddress.IPv6Network((int(fields[0], 16), 128)))
        except IndexError, ValueError:
            continue
    return found


def own_networks() -> list[_Network]:
    """Return the networks this PC reaches without a router, and each address of its own.

    Read from the routing tables at each call. A route with no router (gateway 0) is a
    network the PC is on, unless it is wider than `_WIDEST_LINK`.

    Raises:
        BlockedDestinationError: IPv4 data or either file on an IPv6-enabled system is unavailable.
    """
    msg = "couldn't check this PC's own networks"
    try:
        ipv4 = [*_links_v4(), *_own_v4()]
        routes = _optional_lines("ipv6_route")
        addresses = _optional_lines("if_inet6")
    except (OSError, ValueError) as exc:
        raise BlockedDestinationError(msg) from exc
    if routes is None and addresses is None:
        return ipv4
    if routes is None or addresses is None:
        raise BlockedDestinationError(msg)
    return [*ipv4, *_links_v6(routes), *_own_v6(addresses)]


def on_own_network(address: str, networks: list[_Network]) -> bool:
    """Return whether an address is on one of `networks`, in IPv6 also the IPv4 one it carries."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    embedded = None
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = (
            ipaddress.IPv4Address(int(ip) & _LOW_32_BITS)
            if ip in _NAT64 or ip in _TRANSLATED
            else ip.ipv4_mapped or ip.sixtofour
        )
    return any(ip in net or (embedded is not None and embedded in net) for net in networks)


def _lookup_within(lookup: Resolver, host: str, port: int) -> list[tuple[Any, ...]]:
    """Resolve on a helper thread and give up after `DNS_TIMEOUT_S`: the system call has no timeout.

    Raises:
        BlockedDestinationError: the name took too long to resolve.
    """
    answer: list[list[tuple[Any, ...]]] = []
    failure: list[BaseException] = []

    def work() -> None:
        try:
            answer.append(lookup(host, port, type=socket.SOCK_STREAM))
        except BaseException as exc:  # ruff: ignore[catch-exception-or-base-exception] - re-raised on the caller's thread
            failure.append(exc)

    worker = threading.Thread(target=work, name="jarvis-dns", daemon=True)
    worker.start()
    worker.join(DNS_TIMEOUT_S)
    if worker.is_alive():
        msg = f"{host!r} took too long to resolve"
        raise BlockedDestinationError(msg)
    if failure:
        raise failure[0]
    return answer[0]


def public_addresses(host: str, port: int, resolve: Resolver | None = None) -> list[str]:
    """Return the addresses `host` resolves to, when every one of them is public.

    Raises:
        BlockedDestinationError: the port is not 80 or 443, the name does not resolve, or any
            address it resolves to is not public (one private answer is enough to refuse), or
            is on one of this PC's own networks (`own_networks`).
    """
    if port not in ALLOWED_PORTS:
        msg = f"port {port} is not allowed (only 80 and 443)"
        raise BlockedDestinationError(msg)
    lookup = resolve or socket.getaddrinfo
    try:
        infos = _lookup_within(lookup, host, port)
    except (OSError, UnicodeError) as exc:
        msg = f"{host!r} does not resolve"
        raise BlockedDestinationError(msg) from exc
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses or not all(is_public(a) for a in addresses):
        msg = f"{host!r} is not a public internet address"
        raise BlockedDestinationError(msg)
    networks = own_networks()
    if any(on_own_network(a, networks) for a in addresses):
        msg = f"{host!r} is on this PC's own network, not out on the internet"
        raise BlockedDestinationError(msg)
    return addresses


# When the request this thread is working on must be done (a `time.monotonic` time), or None.
_ENDS = threading.local()


@contextmanager
def _ending_at(end: float | None) -> Generator[None]:
    before = getattr(_ENDS, "at", None)
    _ENDS.at = end
    try:
        yield
    finally:
        _ENDS.at = before


def _left(timeout: float | None, late: type[httpcore.TimeoutException]) -> float | None:
    """Return `timeout` cut to the time this thread's request has left; none left raises `late`."""
    end: float | None = getattr(_ENDS, "at", None)
    if end is None:
        return timeout
    left = end - time.monotonic()
    if left <= 0:
        msg = "the answer took too long to arrive"
        raise late(msg)
    return left if timeout is None else min(timeout, left)


class _TimedStream(httpcore.NetworkStream):
    """A connection whose every read, write and handshake stops at its request's end."""

    def __init__(self, inner: httpcore.NetworkStream) -> None:
        super().__init__()
        self._inner = inner

    @override
    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, _left(timeout, httpcore.ReadTimeout))

    @override
    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, _left(timeout, httpcore.WriteTimeout))

    @override
    def close(self) -> None:
        self._inner.close()

    @override
    def start_tls(
        self,
        ssl_context: Any,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        secured = self._inner.start_tls(
            ssl_context, server_hostname, _left(timeout, httpcore.ConnectTimeout)
        )
        return _TimedStream(secured)

    @override
    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _TimedBackend(httpcore.NetworkBackend):
    """Gives each connection of `inner` a `_TimedStream`."""

    def __init__(self, inner: httpcore.NetworkBackend) -> None:
        super().__init__()
        self._inner = inner

    @override
    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        stream = self._inner.connect_tcp(
            host,
            port,
            timeout=_left(timeout, httpcore.ConnectTimeout),
            local_address=local_address,
            socket_options=socket_options,
        )
        return _TimedStream(stream)

    @override
    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        return _TimedStream(self._inner.connect_unix_socket(path, timeout, socket_options))

    @override
    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class PublicOnlyBackend(httpcore.NetworkBackend):
    """Opens TCP connections only to checked public addresses; never a Unix socket."""

    def __init__(
        self, inner: httpcore.NetworkBackend | None = None, resolve: Resolver | None = None
    ) -> None:
        """Connect through `inner` (the real sockets by default); `resolve` is for tests."""
        super().__init__()
        self._inner = inner or httpcore.SyncBackend()
        self._resolve = resolve

    @override
    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        """Resolve and check `host`, then connect to the first checked address that answers."""
        failure: httpcore.ConnectError | None = None
        for address in public_addresses(host, port, self._resolve):
            try:
                return self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except httpcore.ConnectError as exc:
                failure = exc
        raise failure or httpcore.ConnectError(f"could not connect to {host!r}")

    @override
    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        """Refuse: a web request never reaches a local socket.

        Raises:
            BlockedDestinationError: always.
        """
        msg = "a Unix socket is not a public internet address"
        raise BlockedDestinationError(msg)

    @override
    def sleep(self, seconds: float) -> None:
        """Sleep as the inner backend does."""
        self._inner.sleep(seconds)


@contextmanager
def _as_httpx_errors(request: httpx.Request) -> Generator[None]:
    try:
        yield
    except BlockedDestinationError as exc:
        raise httpx.ConnectError(str(exc), request=request) from exc
    except Exception as exc:
        for theirs, ours in _ERRORS:
            if isinstance(exc, theirs):
                raise ours(str(exc), request=request) from exc
        raise


class _Body(httpx.SyncByteStream):
    def __init__(self, stream: Iterable[bytes], request: httpx.Request, end: float | None) -> None:
        super().__init__()
        self._stream = stream
        self._request = request
        self._end = end

    @override
    def __iter__(self) -> Iterator[bytes]:
        with _as_httpx_errors(self._request):
            chunks = iter(self._stream)
            while True:
                with _ending_at(self._end):  # only while reading: the caller's thread goes on
                    chunk = next(chunks, None)
                if chunk is None:
                    return
                yield chunk

    @override
    def close(self) -> None:
        close = getattr(self._stream, "close", None)
        if callable(close):
            close()


class PublicOnlyTransport(httpx.BaseTransport):
    """An httpx transport over a connection pool whose every connection is checked."""

    def __init__(self, backend: httpcore.NetworkBackend | None = None) -> None:
        """Use `backend` for connections (a `PublicOnlyBackend` over real sockets by default)."""
        super().__init__()
        timed = _TimedBackend(backend or PublicOnlyBackend())
        self._pool, self._plain = (
            httpcore.ConnectionPool(
                ssl_context=httpx.create_ssl_context(trust_env=False),
                http2=http2,
                max_connections=8,
                max_keepalive_connections=4,
                keepalive_expiry=30.0,
                network_backend=timed,
            )
            for http2 in (True, False)
        )
        # Sites that refused HTTP/2 but answered HTTP/1.1, asked over HTTP/1.1 from then on.
        self._plain_hosts: OrderedDict[bytes, None] = OrderedDict()
        self._hosts_lock = threading.Lock()

    @override
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Send one request (no redirects are followed here).

        Raises:
            UnsupportedProtocol: the URL is not http or https.
        """
        if request.url.scheme not in {"http", "https"}:
            msg = f"the {request.url.scheme!r} scheme is not allowed"
            raise httpx.UnsupportedProtocol(msg, request=request)
        core = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        within = request.extensions.get(WITHIN)
        end = None if within is None else time.monotonic() + float(within)
        host = request.url.raw_host
        with self._hosts_lock:
            plain = host in self._plain_hosts
        with _as_httpx_errors(request), _ending_at(end):
            response = (self._plain if plain else self._pool).handle_request(core)
            if (
                response.status == HTTPStatus.FORBIDDEN
                and not plain
                and request.method == "GET"
                and request.url.scheme == "https"  # HTTP/2 is offered only over TLS
            ):
                # Offering HTTP/2 from this client draws a bot challenge (403) from sites behind
                # some firewalls that answer the same request over HTTP/1.1 (measured 2026-12-09).
                response.close()
                response = self._plain.handle_request(core)
                if response.status != HTTPStatus.FORBIDDEN:
                    self._remember_plain(host)
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_Body(cast("Iterable[bytes]", response.stream), request, end),
        )

    def _remember_plain(self, host: bytes) -> None:
        """Ask `host` over HTTP/1.1 from now on, remembering the newest `PLAIN_HOSTS` such."""
        with self._hosts_lock:
            self._plain_hosts[host] = None
            self._plain_hosts.move_to_end(host)
            while len(self._plain_hosts) > PLAIN_HOSTS:
                self._plain_hosts.popitem(last=False)

    @override
    def close(self) -> None:
        """Close every pooled connection."""
        self._pool.close()
        self._plain.close()


class UnknownCompressionError(ValueError):
    """A body is compressed in a way other than gzip or deflate."""


_GZIP_BITS = zlib.MAX_WBITS | 16


class _Gunzip:
    """Inflates a gzip body member after member: one file may be several joined together."""

    def __init__(self) -> None:
        super().__init__()
        self._member = zlib.decompressobj(wbits=_GZIP_BITS)
        self._begun = False

    @property
    def cut(self) -> bool:
        """Whether the body ended within a file of it."""
        return self._begun and not self._member.eof

    def __call__(self, data: bytes, max_length: int) -> bytes:
        """Return at most `max_length` bytes inflated from `data` and what came before it.

        A body that is not gzip, or is broken, raises zlib's own error.
        """
        out = b""
        while data and len(out) < max_length:
            if self._member.eof:
                if not data.strip(b"\0"):
                    break  # zeros padding the end of the file
                self._member = zlib.decompressobj(wbits=_GZIP_BITS)
            self._begun = True
            out += self._member.decompress(data, max_length - len(out))
            data = self._member.unused_data if self._member.eof else b""
        return out


class _Deflated:
    """Inflates a body that `deflate` made."""

    def __init__(self) -> None:
        super().__init__()
        self._body = zlib.decompressobj()
        self._begun = False

    @property
    def cut(self) -> bool:
        """Whether the body ended before what it holds did."""
        return self._begun and not self._body.eof

    def __call__(self, data: bytes, max_length: int) -> bytes:
        """Return at most `max_length` bytes inflated from `data`; zlib's own error if broken."""
        self._begun = self._begun or bool(data)
        return self._body.decompress(data, max_length)


def inflater(encoding: str) -> _Gunzip | _Deflated | None:
    """Return the inflate step for a body's `Content-Encoding`, or None when it is not compressed.

    The step takes compressed bytes and the most bytes it may return.

    Raises:
        UnknownCompressionError: a compression other than gzip or deflate.
    """
    name = encoding.strip().lower()
    if name in {"", "identity"}:
        return None
    if name in {"gzip", "x-gzip"}:
        return _Gunzip()
    if name == "deflate":
        return _Deflated()
    msg = f"{name!r} is not a compression that is read here"
    raise UnknownCompressionError(msg)


def read_capped(
    response: httpx.Response,
    limit: int = MAX_ANSWER_BYTES,
    *,
    whole: bool = False,
    clock: Callable[[], float] = time.monotonic,
) -> bytes:
    """Return an answer's body, reading no more than `limit` decoded bytes, in `ANSWER_LIMIT_S`.

    The network's bytes are inflated here, never to more than the cap allows: a small compressed
    body can hold gigabytes. With `whole` one that ends before its compression does is broken.

    Raises:
        ValueError: the body is larger than `limit`.
        httpx.ReadTimeout: the whole body did not arrive in time.
        httpx.DecodingError: the body is broken, or compressed in a way not read here.
    """
    deadline = clock() + ANSWER_LIMIT_S
    try:
        inflate = (
            None
            if response.is_stream_consumed
            else inflater(response.headers.get("content-encoding", ""))
        )
    except UnknownCompressionError as exc:
        raise httpx.DecodingError(str(exc)) from exc
    chunks: list[bytes] = []
    size = 0
    # A stream already read whole (a canned answer) is in memory, decoded; one on the wire is
    # taken raw and inflated here.
    for raw in response.iter_bytes() if response.is_stream_consumed else response.iter_raw():
        try:
            chunk = inflate(raw, limit - size + 1) if inflate else raw
        except zlib.error as exc:
            msg = "the answer's compressed text is broken"
            raise httpx.DecodingError(msg) from exc
        size += len(chunk)
        if size > limit:
            msg = "the answer is too large"
            raise ValueError(msg)
        chunks.append(chunk)
        if clock() > deadline:
            msg = "the answer took too long to arrive"
            raise httpx.ReadTimeout(msg)
    if whole and inflate and inflate.cut:
        msg = "the answer's compressed text has no end"
        raise httpx.DecodingError(msg)
    return b"".join(chunks)


def public_client(backend: httpcore.NetworkBackend | None = None) -> httpx.Client:
    """Return a client that reaches only public addresses and never follows a redirect itself."""
    return httpx.Client(
        transport=PublicOnlyTransport(backend),
        timeout=TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": USER_AGENT},
    )
