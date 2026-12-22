"""A local proxy the headless browser must send every connection through: public addresses only.

Which addresses a page reaches is decided by the page (its scripts, frames, redirects and links),
so the browser cannot be trusted to stay off this PC, the home network or a cloud metadata
address. Chrome is started with this proxy as its only way out, loopback included
(`<-loopback>`), and with every name unresolvable on its own (`--host-resolver-rules`), so each
connection a page makes arrives here first. Here, as in `jarvis.web.guard`, the host is resolved,
every address it resolves to must be public, only ports 80 and 443 are reached, and the
connection goes to the address that was checked: a name that resolves to a public address for the
check cannot then connect to a private one.

Only the session's own browser may use it: each proxy has a random credential, which the browser
sends (`Proxy-Authorization`, after a `407`) and which no other program on this PC knows.

HTTPS and secure WebSockets come as `CONNECT host:port` and are tunnelled unread (TLS runs between
the browser and the site). Plain HTTP comes as an absolute address and is sent on with
`Connection: close`, one request per connection. Anything else is refused. All the traffic of one
browser session together is capped (`MAX_BYTES`), so a page cannot fill the disk with a download.
"""

import base64
import contextlib
import hmac
import logging
import operator
import re
import secrets
import selectors
import socket
import socketserver
import ssl
import sys
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Final, Protocol, override
from urllib.parse import urlsplit

from jarvis import contract
from jarvis.web.guard import BlockedDestinationError, public_addresses

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.web.guard import Resolver

log = logging.getLogger(__name__)

# What the Rust proxy of the downloads goes by as well.
_LIMITS: Final[dict[str, Any]] = contract.WEB["proxy"]
_SAID: Final[dict[str, str]] = contract.WEB["said"]["proxy"]
LOOPBACK = "127.0.0.1"
USER = "jarvis"  # the credential's user name; its password is each proxy's own
MAX_HEAD: Final[int] = _LIMITS["head_bytes"]  # a request line and its headers
MAX_BYTES = 200_000_000  # every byte of one browser session, both ways
REFUSED_KEPT = (
    64  # hosts and ports last refused, so a page refused at its own address is told apart
)
MAX_CONNECTIONS: Final[int] = _LIMITS["connections"]  # at once; Chrome opens about six per site
MAX_PENDING: Final[int] = _LIMITS["pending"]  # connections still waiting to authenticate
LINGER_S: float = _LIMITS["linger_s"]  # how long one turned away stays open, to read the answer
MAX_LINGERING: Final[int] = _LIMITS["lingering"]
# Name lookups at once, those the system never answered (each outlives its caller) included.
MAX_LOOKUPS: Final[int] = _LIMITS["lookups"]
HEAD_TIMEOUT_S: float = _LIMITS["head_s"]  # for a whole request head, however it trickles in
CONNECT_TIMEOUT_S = 5.0
# a tunnel with no byte either way for this long is closed
IDLE_TIMEOUT_S: float = _LIMITS["idle_s"]
# At the cap, a tunnel quiet this long is closed to let a new connection in: Chrome keeps a site's
# connections open for reuse, and opens a new one when it needs it again.
EVICT_QUIET_S: float = _LIMITS["evict_quiet_s"]
_CHUNK = 64 * 1024
_REQUEST_LINE_WORDS = 3  # method, target, version
_HOP_HEADERS = frozenset(
    {b"connection", b"keep-alive", b"proxy-connection", b"proxy-authorization", b"te", b"upgrade"}
)

type Connector = Callable[[str, int, float], socket.socket]
# A CONNECT target: a host name or an IP literal, and a port, nothing else (no path or query).
_AUTHORITY = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[^\s/?#@\[\]:]+):([0-9]{1,5})")
_MAX_PORT = 65535


MAX_HOST = 253  # a DNS name is never longer
_TLS_GREETING = b"\x16"  # its first byte; OpenSSL also reads SSL 2's, which names no site
_ONLY_TLS = "only TLS goes through a tunnel here"


class RefusedError(Exception):
    """A request the proxy does not pass on; the message is the reason, for the refusal line."""


class _SiteAsked:
    """Holds a tunnel's first bytes back until its TLS greeting shows which site it asks for.

    A shared server picks the site by that name, not by the address the tunnel was opened to. What
    OpenSSL cannot read as a greeting, unencrypted HTTP included, is refused: a plain request goes
    through `_forwarded_head` instead. A name inside the encrypted request is not seen here.
    """

    def __init__(self, refuse: Callable[[str], str]) -> None:
        super().__init__()
        self._held = bytearray()
        self._greeted = False
        self._site = ""
        self._refuse = refuse
        self._incoming = ssl.MemoryBIO()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.sni_callback = self._greeting
        self._tls = context.wrap_bio(self._incoming, ssl.MemoryBIO(), server_side=True)

    def _greeting(self, _tls: object, name: str | None, _context: object) -> None:
        self._greeted = True
        self._site = name or ""

    def take(self, data: bytes) -> bytes:
        """Return what may be sent on: b"" until the site is known, then everything held.

        Raises:
            RefusedError: the site is one `refuse` gives a reason for, or this is no greeting.
        """
        self._held += data
        if not self._held.startswith(_TLS_GREETING):
            raise RefusedError(_ONLY_TLS)
        self._incoming.write(data)
        waits = False
        try:
            self._tls.do_handshake()  # it has no certificate, so it stops after the greeting
        except ssl.SSLWantReadError:
            waits = True
        except ssl.SSLError:
            pass
        if self._greeted:
            if self._site and (reason := self._refuse(self._site)):
                raise RefusedError(reason)
            return bytes(self._held)
        if waits and len(self._held) <= MAX_HEAD:
            return b""
        raise RefusedError(_ONLY_TLS)


def _connect(address: str, port: int, timeout: float) -> socket.socket:
    """Open a TCP connection to a checked address."""
    return socket.create_connection((address, port), timeout=timeout)


def _split_target(target: str, default_port: int) -> tuple[str, int]:
    """Return the host and port of an absolute address's `host[:port]` or `[v6][:port]`.

    Raises:
        RefusedError: not a host and port, or port 0.
    """
    try:
        parts = urlsplit(f"//{target}")
        port = parts.port if parts.port is not None else default_port
    except ValueError as exc:
        msg = "not a host and port"
        raise RefusedError(msg) from exc
    if not parts.hostname or parts.username is not None or parts.password is not None:
        msg = "not a host and port"
        raise RefusedError(msg)
    if port == 0 or parts.path or parts.query or parts.fragment:
        msg = "not a host and port"
        raise RefusedError(msg)
    return parts.hostname, port


def _authority(target: str) -> tuple[str, int]:
    """Return the host and port of a CONNECT target, which must name both and nothing else.

    Raises:
        RefusedError: no port, port 0 or past 65535, or anything but a host and port.
    """
    found = _AUTHORITY.fullmatch(target)
    if found is None or not 0 < int(found.group(2)) <= _MAX_PORT:
        msg = "not a host and port"
        raise RefusedError(msg)
    return _split_target(target, 0)


def _head(sock: socket.socket) -> tuple[bytes, bytes]:
    """Read a request's head (up to its blank line) and whatever arrived after it.

    The whole head must arrive within `HEAD_TIMEOUT_S`, however slowly it trickles in.

    Raises:
        RefusedError: the head is too long, took too long, or the connection closed first.
    """
    deadline = time.monotonic() + HEAD_TIMEOUT_S
    data = bytearray()
    separator = b"\r\n\r\n"
    while len(data) < MAX_HEAD:
        left = deadline - time.monotonic()
        if left <= 0:
            raise RefusedError(_SAID["slow"])
        sock.settimeout(left)
        try:
            chunk = sock.recv(_CHUNK)
        except TimeoutError as exc:
            raise RefusedError(_SAID["slow"]) from exc
        if not chunk:
            raise RefusedError(_SAID["closed"])
        scan_from = max(0, len(data) - len(separator) + 1)
        data.extend(chunk)
        end = data.find(separator, scan_from)
        if end == -1:
            continue
        after = end + len(separator)
        if after <= MAX_HEAD:
            sock.settimeout(CONNECT_TIMEOUT_S)
            return bytes(data[:end]), bytes(data[after:])
        break
    msg = "the request head is too long"
    raise RefusedError(msg)


def _forwarded_head(
    lines: list[bytes],
    path: str,
    site: str,
    extra: tuple[str, str] | None = None,
) -> bytes:
    """Return a plain-HTTP request head for the site: origin-form, no proxy or hop headers.

    `Host` is `site`, the address asked for, whatever the client wrote there (RFC 9112, 3.2.2).
    `extra` (a name and a value) is added, and any header of that name the browser sent dropped.
    """
    method, _target, version = lines[0].split(b" ")
    out = [b" ".join((method, path.encode("ascii", "strict"), version)), f"Host: {site}".encode()]
    dropped = {b"host", *_HOP_HEADERS, *([extra[0].lower().encode()] if extra else [])}
    for line in lines[1:]:
        name = line.split(b":", 1)[0].strip().lower()
        if name not in dropped:
            out.append(line)
    if extra is not None:
        out.append(f"{extra[0]}: {extra[1]}".encode("ascii"))
    out.append(b"Connection: close")
    return b"\r\n".join(out) + b"\r\n\r\n"


class _Slots(Protocol):
    """The server's side of a connection's slot."""

    def authenticated(self, client: socket.socket, /) -> None: ...
    def moved(self, client: socket.socket, /) -> None: ...


class _Budget:
    """The bytes the session may still move, shared by every connection."""

    def __init__(self, total: int) -> None:
        super().__init__()
        self._left = total
        self._lock = threading.Lock()

    def take(self, count: int) -> bool:
        """Spend `count` bytes; False once the budget is used up."""
        with self._lock:
            self._left -= count
            return self._left >= 0


class _AdmittedServer(socketserver.ThreadingMixIn, socketserver.BaseServer):
    """Takes a pending slot and a total slot before making a connection thread.

    At the cap, the tunnel quiet the longest (`EVICT_QUIET_S` at least) gives up its slot.
    """

    daemon_threads = True

    def _init_admission(self, max_connections: int) -> None:
        self._limit = max_connections
        self._pending: set[socket.socket] = set()
        self._authenticated: set[socket.socket] = set()
        self._moved: dict[socket.socket, float] = {}  # relaying ones: when each last moved a byte
        self._lock = threading.Lock()
        self._turned_away: deque[tuple[socket.socket, float]] = deque()  # and when each is closed

    def _admit(self, client: socket.socket) -> bool:
        with self._lock:
            if len(self._pending) >= MAX_PENDING:
                return False
            if (
                len(self._pending) + len(self._authenticated) >= self._limit
                and not self._close_quietest()
            ):
                return False
            self._pending.add(client)
            return True

    def _close_quietest(self) -> bool:
        """End the tunnel quiet the longest, if quiet `EVICT_QUIET_S`; the lock is held.

        Its slot is free at once; its thread is woken by the end of the stream and closes it.
        """
        quietest = min(self._moved.items(), key=operator.itemgetter(1), default=None)
        if quietest is None or time.monotonic() - quietest[1] < EVICT_QUIET_S:
            return False
        sock = quietest[0]
        del self._moved[sock]
        self._authenticated.discard(sock)
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        return True

    def moved(self, client: socket.socket) -> None:
        """Note that a relaying connection moved a byte (or began to relay)."""
        with self._lock:
            if client in self._authenticated:
                self._moved[client] = time.monotonic()

    def authenticated(self, client: socket.socket) -> None:
        """Release the pending slot once the credential has been checked."""
        with self._lock:
            self._pending.remove(client)
            self._authenticated.add(client)

    def _release(self, client: socket.socket) -> None:
        with self._lock:
            self._pending.discard(client)
            self._authenticated.discard(client)
            self._moved.pop(client, None)

    def _close_turned_away(self, *, keep: int) -> None:
        while self._turned_away and (
            len(self._turned_away) > keep or self._turned_away[0][1] <= time.monotonic()
        ):
            self._turned_away.popleft()[0].close()

    @override
    def service_actions(self) -> None:
        """Close the connections turned away a while ago, on the listening thread."""
        super().service_actions()
        self._close_turned_away(keep=MAX_LINGERING)

    @override
    def server_close(self) -> None:
        super().server_close()
        self._close_turned_away(keep=0)

    @override
    def process_request(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: object
    ) -> None:
        if not isinstance(request, socket.socket):
            return
        if not self._admit(request):
            _turn_away(request)
            self._turned_away.append((request, time.monotonic() + LINGER_S))
            self._close_turned_away(keep=MAX_LINGERING)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(request)
            raise

    @override
    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: object
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            if isinstance(request, socket.socket):
                self._release(request)


class QuietErrors(socketserver.BaseServer):
    """A server that logs what went wrong with a connection, never its address or its words."""

    @override
    def handle_error(self, request: object, client_address: object) -> None:
        """Log the exception being handled; the standard one prints it whole."""
        log.warning("a connection of %s failed", type(self).__name__, exc_info=sys.exception())


class _Server(QuietErrors, _AdmittedServer, socketserver.ThreadingTCPServer):
    """TCP loopback server with bounded pending and total connections."""

    def __init__(
        self,
        handler: type[socketserver.BaseRequestHandler],
        max_connections: int,
    ) -> None:
        self._init_admission(max_connections)
        super().__init__((LOOPBACK, 0), handler)


class _UnixServer(QuietErrors, _AdmittedServer, socketserver.ThreadingUnixStreamServer):
    """Private Unix-socket server with the same bounded admission control."""

    def __init__(
        self,
        socket_path: Path,
        handler: type[socketserver.BaseRequestHandler],
        max_connections: int,
    ) -> None:
        self._init_admission(max_connections)
        super().__init__(str(socket_path), handler)
        socket_path.chmod(0o600)


class EgressProxy:
    """An HTTP proxy on 127.0.0.1 (or a private Unix socket) reaching only public 80/443.

    With `local_port` it is a preview's proxy instead: it reaches `127.0.0.1` on that one port (a
    server Jarvis started over the owner's own project) and nothing else, not the internet either.
    """

    def __init__(  # ruff: ignore[too-many-parameters] - fakes for tests, preview port/header, and unix socket
        self,
        *,
        resolve: Resolver | None = None,
        connect: Connector = _connect,
        max_bytes: int = MAX_BYTES,
        max_connections: int = MAX_CONNECTIONS,
        local_port: int | None = None,
        local_header: tuple[str, str] | None = None,
        unix_socket: Path | None = None,
        refuse: Callable[[str], str] | None = None,
    ) -> None:
        """Resolve with `resolve` and connect with `connect` (both real by default; for tests).

        With `local_port`, `local_header` (a name and a value) is put on every request sent on to
        that port, in place of any the browser sent: the preview's server answers only those.
        With `unix_socket`, the proxy listens on that private `0600` Unix domain socket instead
        of a TCP port so an `--unshare-net` sandbox can reach it through a bind mount.
        `refuse` is asked about each host before it is looked up, and about the site a tunnel asks
        for inside it. It returns why that stays shut, or "".
        """
        super().__init__()
        self._local_port = local_port
        self._local_header = local_header
        self._unix_socket = unix_socket
        self._refuse = refuse
        self._resolve = resolve
        self._connect = connect
        self._budget = _Budget(max_bytes)
        self._max_connections = max_connections
        self._lookups = threading.BoundedSemaphore(MAX_LOOKUPS)
        self._server: _Server | _UnixServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._refused = 0
        self._refused_hosts: deque[tuple[str, int]] = deque(maxlen=REFUSED_KEPT)
        self._stopped = False
        self._open_sockets: set[socket.socket] = set()  # both ends of every connection served
        self._clients: set[socket.socket] = set()  # the browser's ends of them
        self._password = secrets.token_urlsafe(24)
        self.credential = f"{USER}:{self._password}"
        token = base64.b64encode(self.credential.encode()).decode("ascii")
        self.authorization = f"Basic {token}"  # the browser's `Proxy-Authorization`

    def url(self, port: int) -> str:
        """Return the proxy's address with its credential, for the browser (never put in argv)."""
        return f"http://{self.credential}@{LOOPBACK}:{port}"

    @property
    def connections(self) -> int:
        """How many connections are being served now."""
        with self._lock:
            return len(self._open_sockets & self._clients)

    @property
    def refused(self) -> int:
        """How many connections were refused (a private address, a port, a malformed request)."""
        with self._lock:
            return self._refused

    def was_refused(self, host: str, port: int) -> bool:
        """Return whether a connection to `host` on `port` was refused lately."""
        with self._lock:
            return (host.lower(), port) in self._refused_hosts

    @property
    def port(self) -> int:
        """The port the proxy listens on, on 127.0.0.1 (0 for a Unix-socket proxy).

        Raises:
            RuntimeError: it is not started.
        """
        if self._server is None:
            msg = "the proxy is not started"
            raise RuntimeError(msg)
        if isinstance(self._server, _UnixServer):
            return 0
        return int(self._server.server_address[1])

    def start(self) -> int:
        """Start the loopback or Unix listener and return its TCP port (0 for Unix)."""
        proxy = self

        class Handler(socketserver.BaseRequestHandler):
            @override
            def handle(self) -> None:
                proxy.serve(self.request, server)

        server: _Server | _UnixServer = (
            _UnixServer(self._unix_socket, Handler, self._max_connections)
            if self._unix_socket is not None
            else _Server(Handler, self._max_connections)
        )
        thread = threading.Thread(
            target=server.serve_forever, args=(0.1,), name="jarvis-proxy", daemon=True
        )
        with self._lock:
            self._stopped = False
        self._server, self._thread = server, thread
        thread.start()
        return self.port

    def stop(self) -> None:
        """Stop listening and end every connection still open, tunnels included.

        A browser whose own close failed is then left with no way out, rather than keeping its
        tunnels until it goes.
        """
        server, thread = self._server, self._thread
        self._server = self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if self._unix_socket is not None:
            with contextlib.suppress(OSError):
                self._unix_socket.unlink(missing_ok=True)
        with self._lock:
            self._stopped = True
            still_open = list(self._open_sockets)
        for sock in still_open:
            # Its serving thread is woken by the end of the stream, and closes it itself.
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        if thread is not None:
            thread.join(timeout=5.0)

    def _track(self, sock: socket.socket) -> bool:
        """Note a connection as open, so `stop` can end it; False once the proxy is stopped."""
        with self._lock:
            if self._stopped:
                return False
            self._open_sockets.add(sock)
            return True

    def _untrack(self, sock: socket.socket) -> None:
        with self._lock:
            self._open_sockets.discard(sock)
            self._clients.discard(sock)

    def serve(self, client: socket.socket, slots: _Slots) -> None:
        """Handle one connection from the browser (its slot already taken): check, then pass on."""
        try:
            if self._track(client):
                with self._lock:
                    self._clients.add(client)
                self._serve(client, slots)
        except OSError:
            pass  # either side went away; nothing is left to tell
        finally:
            self._untrack(client)
            with contextlib.suppress(OSError):
                client.close()

    def _serve(self, client: socket.socket, slots: _Slots) -> None:
        """Read and check the request, then pass it on; a refused one is answered `403`.

        An `OSError` from either side comes through.
        """
        try:
            head, rest = _head(client)
        except RefusedError as exc:
            _reply(client, b"403 Forbidden", str(exc))
            return
        if not self._signed(head):
            _reply(client, b"407 Proxy Authentication Required", headers=_CHALLENGE)
            return
        slots.authenticated(client)
        try:
            upstream, first = self._open(head, rest)
        except (RefusedError, BlockedDestinationError) as exc:
            with self._lock:
                self._refused += 1
            _reply(client, b"403 Forbidden", str(exc))
            return
        except OSError:
            _reply(client, b"502 Bad Gateway")
            return
        with upstream:
            if not self._track(upstream):
                return
            try:
                self._pass_on(client, upstream, first, rest, slots.moved)
            except RefusedError:  # told by `refuse`: the tunnel's answer was sent already
                with self._lock:
                    self._refused += 1
            finally:
                self._untrack(upstream)

    def _signed(self, head: bytes) -> bool:
        """Return whether a request head carries this proxy's credential (in constant time)."""
        expected = self.authorization.encode("ascii")
        signed = False
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"proxy-authorization":
                signed |= hmac.compare_digest(value.strip(), expected)
        return signed

    def _pass_on(
        self,
        client: socket.socket,
        upstream: socket.socket,
        first: bytes | None,
        rest: bytes,
        moved: Callable[[socket.socket], None],
    ) -> None:
        """Answer a tunnel `200` (or send a plain request on), then relay both ways.

        A `RefusedError` says that the tunnel asks for a site that `refuse` keeps shut.
        """
        asked: _SiteAsked | None = None
        if first is None:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            first = rest
            if self._refuse is not None:
                asked = _SiteAsked(self._refuse)
                if first and (first := asked.take(first)):
                    asked = None
        if first and self._budget.take(len(first)):
            upstream.sendall(first)
        self._relay(client, upstream, moved, asked)

    def _open(self, head: bytes, rest: bytes) -> tuple[socket.socket, bytes | None]:
        """Connect to the checked destination of a request head.

        Returns the connection and, for plain HTTP, the bytes to send first (the rewritten head
        and any body that came with it); None for a tunnel, which is answered `200` first.

        A `BlockedDestinationError` says the destination is not public or not on port 80 or 443.

        Raises:
            RefusedError: a malformed request, another method or scheme, or no address answered.
        """
        lines = head.split(b"\r\n")
        if any(line[:1] in b" \t" or b"\r" in line or b"\n" in line for line in lines):
            # two servers may read it two ways
            raise RefusedError(_SAID["folded"])
        words = lines[0].split(b" ")
        if len(words) != _REQUEST_LINE_WORDS or not words[2].startswith(b"HTTP/1."):
            msg = "not an HTTP/1 request"
            raise RefusedError(msg)
        method, target, _version = words
        try:
            text = target.decode("ascii", "strict")
        except UnicodeDecodeError as exc:
            msg = "the address is not ASCII"
            raise RefusedError(msg) from exc
        if method == b"CONNECT":
            host, port = _authority(text)
            return self._reach(host, port), None
        try:
            parts = urlsplit(text)
        except ValueError as exc:  # an unclosed `[`, as in `http://[::1`
            msg = "not an address"
            raise RefusedError(msg) from exc
        if parts.scheme != "http":
            raise RefusedError(_SAID["scheme"])
        host, port = _split_target(parts.netloc, 80)
        path = parts.path or "/"
        if parts.query:
            path += f"?{parts.query}"
        upstream = self._reach(host, port)
        return upstream, (_forwarded_head(lines, path, parts.netloc, self._local_header) + rest)

    def _reach(self, host: str, port: int) -> socket.socket:
        """Connect to the first checked public address of `host` that answers.

        Raises:
            BlockedDestinationError: the host or port is not allowed.
            RefusedError: no host name, `refuse` gave a reason, or no address answered.
        """
        if len(host) > MAX_HOST:
            msg = "not a host name"
            raise RefusedError(msg)
        if self._refuse is not None and (reason := self._refuse(host)):
            raise RefusedError(reason)
        try:
            addresses = self._allowed(host, port)
        except BlockedDestinationError:
            with self._lock:
                self._refused_hosts.append((host.lower(), port))
            raise
        for address in addresses:
            if self._is_stopped():  # a lookup that outlived `stop` dials nothing
                break
            try:
                return self._connect(address, port, CONNECT_TIMEOUT_S)
            except OSError:
                continue
        msg = f"{host!r} did not answer"
        raise RefusedError(msg)

    def _is_stopped(self) -> bool:
        with self._lock:
            return self._stopped

    def _lookup(self, host: str, port: int, **options: Any) -> list[tuple[Any, ...]]:  # ruff: ignore[any-type] - getaddrinfo's own options
        """Resolve as `resolve` (or the system) does, holding one of `MAX_LOOKUPS` until it ends.

        Raises:
            OSError: as many lookups are running already (it then counts as not resolving).
        """
        if not self._lookups.acquire(blocking=False):
            msg = "too many name lookups at once"
            raise OSError(msg)
        try:
            return (self._resolve or socket.getaddrinfo)(host, port, **options)
        finally:
            self._lookups.release()

    def _allowed(self, host: str, port: int) -> list[str]:
        """Return the addresses `host` may be reached at: public ones, or a preview's one port.

        Raises:
            BlockedDestinationError: anything else.
        """
        if self._local_port is None:
            return public_addresses(host, port, self._lookup)
        if host == LOOPBACK and port == self._local_port:
            return [LOOPBACK]
        msg = f"a preview reaches only {LOOPBACK}:{self._local_port}"
        raise BlockedDestinationError(msg)

    def _relay(
        self,
        client: socket.socket,
        upstream: socket.socket,
        moved: Callable[[socket.socket], None],
        asked: _SiteAsked | None,
    ) -> None:
        """Move bytes both ways until either side closes, goes quiet or the budget runs out.

        `moved` hears each time bytes move, so a quiet tunnel can give up its slot at the cap.
        `asked` holds the client's first bytes back until it knows the site they ask for. Its
        `RefusedError` comes through.
        """
        moved(client)
        client.setblocking(False)  # ruff: ignore[boolean-positional-value-in-call] - socket's own API
        upstream.setblocking(False)  # ruff: ignore[boolean-positional-value-in-call] - socket's own API
        peer = {client: upstream, upstream: client}
        with selectors.DefaultSelector() as selector:
            selector.register(client, selectors.EVENT_READ)
            selector.register(upstream, selectors.EVENT_READ)
            while True:
                ready = selector.select(IDLE_TIMEOUT_S)
                if not ready:
                    return
                for key, _events in ready:
                    source = key.fileobj
                    if not isinstance(source, socket.socket):
                        return
                    try:
                        data = source.recv(_CHUNK)
                    except BlockingIOError:
                        continue
                    if not data or not self._budget.take(len(data)):
                        return
                    if asked is not None and source is client:
                        if not (data := asked.take(data)):
                            continue
                        asked = None
                    _send_all(peer[source], data)
                    moved(client)


def _send_all(sock: socket.socket, data: bytes) -> None:
    """Send all of `data` on a non-blocking socket, waiting for room up to the idle timeout.

    Raises:
        TimeoutError: the other side took nothing for `IDLE_TIMEOUT_S`.
    """
    view = memoryview(data)
    with selectors.DefaultSelector() as selector:
        selector.register(sock, selectors.EVENT_WRITE)
        while view:
            try:
                sent = sock.send(view)
            except BlockingIOError:
                if not selector.select(IDLE_TIMEOUT_S):
                    msg = "the other side stopped reading"
                    raise TimeoutError(msg) from None
                continue
            view = view[sent:]


_CHALLENGE = (b'Proxy-Authenticate: Basic realm="jarvis"',)


def _turn_away(client: socket.socket) -> None:
    """Answer a connection past the cap, on the listening thread: never wait on it.

    It is closed later: closing it with its request unread would take the answer back.
    """
    with contextlib.suppress(OSError):
        client.settimeout(0.5)
    _reply(client, b"503 Service Unavailable")
    with contextlib.suppress(OSError):
        client.shutdown(socket.SHUT_WR)


def _reply(
    client: socket.socket, status: bytes, reason: str = "", headers: tuple[bytes, ...] = ()
) -> None:
    """Answer the browser with a status and close; the reason is for anyone reading the log."""
    body = reason.encode("utf-8", "replace")[:200]
    head = b"HTTP/1.1 " + status + b"\r\nConnection: close\r\nContent-Type: text/plain\r\n"
    head += b"".join(header + b"\r\n" for header in headers)
    with contextlib.suppress(OSError):
        client.sendall(head + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
