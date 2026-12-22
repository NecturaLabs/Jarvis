"""The browser's egress proxy: only public addresses on ports 80 and 443, at every connection.

Names resolve through a fake resolver and "public" addresses are carried to a server on loopback
that the test started, so nothing leaves the PC.
"""

from __future__ import annotations

import base64
import contextlib
import ipaddress
import itertools
import json
import socket
import socketserver
import ssl
import stat
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import pytest
from waiting import settle, wait_until

from jarvis_host.web import proxy as proxy_module
from jarvis_host.web.proxy import EgressProxy

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

CASES: Final[dict[str, Any]] = json.loads(
    (Path(__file__).parent.parent / "contracts" / "cases" / "web_proxy.json").read_text("utf-8")
)
PUBLIC = "93.184.215.14"
NAMES = {
    "site.example": [PUBLIC],
    "inside.example": ["192.168.1.20"],
    "mixed.example": [PUBLIC, "10.0.0.5"],
    "localhost": ["127.0.0.1"],
}


class Upstream:
    """A loopback server standing in for every public address: it records what reaches it."""

    def __init__(self) -> None:
        super().__init__()
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.port = int(self.server.getsockname()[1])
        self.received: list[bytes] = []
        self.reply = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn, contextlib.suppress(OSError):
                self._answer(conn)

    def _answer(self, conn: socket.socket) -> None:
        conn.settimeout(5)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        self.received.append(data)
        conn.sendall(self.reply)

    def close(self) -> None:
        self.server.close()


def _resolve(host: str, port: int, **_kw: object) -> list[tuple[Any, ...]]:
    try:
        addresses = NAMES[host]
    except KeyError:
        addresses = [host]  # an address literal resolves to itself
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses]


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    server = Upstream()
    yield server
    server.close()


@pytest.fixture
def proxy(upstream: Upstream) -> Iterator[EgressProxy]:
    connected: list[tuple[str, int]] = []

    def connect(address: str, port: int, timeout: float) -> socket.socket:
        connected.append((address, port))
        assert address == PUBLIC, f"the proxy connected to {address}"
        return socket.create_connection(("127.0.0.1", upstream.port), timeout=timeout)

    egress = EgressProxy(resolve=_resolve, connect=connect)
    egress.start()
    yield egress
    egress.stop()


def _basic(user_and_password: bytes) -> str:
    """Return a made-up `Basic` credential, built here so no credential is written out in full."""
    return "Basic " + base64.b64encode(user_and_password).decode("ascii")


def _bearer(token: str) -> str:
    return f"Bearer {token}"


def _signed(proxy: EgressProxy, request: bytes) -> bytes:
    """Return the request with the session's credential, as the browser sends it."""
    line, _, rest = request.partition(b"\r\n")
    return line + b"\r\nProxy-Authorization: " + proxy.authorization.encode() + b"\r\n" + rest


def _ask(proxy: EgressProxy, request: bytes, *, signed: bool = True) -> bytes:
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
        client.sendall(_signed(proxy, request) if signed else request)
        data = b""
        while True:
            chunk = client.recv(4096)
            if not chunk:
                return data
            data += chunk


@pytest.mark.parametrize(
    "target",
    [
        "127.0.0.1:443",
        "localhost:443",
        "[::1]:443",
        "192.168.1.1:443",
        "169.254.169.254:80",
        "inside.example:443",
        "mixed.example:443",  # one private answer is enough to refuse
        "site.example:22",
        "site.example:8080",
    ],
)
def test_a_tunnel_to_anything_but_a_public_web_port_is_refused(
    proxy: EgressProxy, upstream: Upstream, target: str
) -> None:
    answer = _ask(proxy, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())

    assert answer.startswith(b"HTTP/1.1 403")
    assert upstream.received == []
    assert proxy.refused == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/v1/models",
        "http://127.0.0.1:8888/search?q=x",
        "http://localhost/",
        "http://10.0.0.1/",
        "http://inside.example/",
    ],
)
def test_a_plain_request_to_this_pc_or_the_network_is_refused(
    proxy: EgressProxy, upstream: Upstream, url: str
) -> None:
    answer = _ask(proxy, f"GET {url} HTTP/1.1\r\nHost: x\r\n\r\n".encode())

    assert answer.startswith(b"HTTP/1.1 403")
    assert upstream.received == []


@pytest.mark.parametrize("case", CASES["requests"], ids=lambda case: ascii(case["asked"][:60]))
def test_a_request_goes_where_the_shared_case_says(case: dict[str, Any]) -> None:
    # `host-rs/tools-web/tests/proxy.rs` holds the Rust proxy to the same ones.
    reached: list[str] = []
    sent: list[bytes] = []

    def resolve(host: str, port: int, **_kw: object) -> list[tuple[Any, ...]]:
        addresses = CASES["names"].get(host)
        if addresses is None:
            try:
                addresses = [str(ipaddress.ip_address(host))]
            except ValueError:
                raise socket.gaierror from None
        return [(0, socket.SOCK_STREAM, 6, "", (address, port)) for address in addresses]

    def connect(address: str, port: int, timeout: float) -> socket.socket:
        reached.append(f"[{address}]:{port}" if ":" in address else f"{address}:{port}")
        ours, theirs = socket.socketpair()

        def answer() -> None:
            with theirs:
                theirs.settimeout(timeout)
                sent.append(theirs.recv(65536))
                theirs.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")

        threading.Thread(target=answer, daemon=True).start()
        return ours

    egress = EgressProxy(resolve=resolve, connect=connect)
    egress.start()
    try:
        with socket.create_connection(("127.0.0.1", egress.port), timeout=5) as client:
            client.sendall(_signed(egress, case["asked"].encode("latin-1")))
            said = client.recv(4096)
            if case.get("tunnel"):
                assert said.startswith(b"HTTP/1.1 200 ")
                client.sendall(b"\x16hello")
                assert client.recv(4096).startswith(b"HTTP/1.1 204 ")
                assert sent == [b"\x16hello"]
            elif "sent" in case:
                assert said.startswith(b"HTTP/1.1 204 ")
                assert sent == [case["sent"].encode("latin-1")]
            else:
                assert said.startswith(f"HTTP/1.1 {case['status']} ".encode())
    finally:
        egress.stop()
    assert reached == case.get("reached", [])


def test_a_refused_host_is_remembered_for_the_browser_to_tell_apart(proxy: EgressProxy) -> None:
    _ask(proxy, b"CONNECT inside.example:443 HTTP/1.1\r\n\r\n")

    assert proxy.was_refused("inside.example", 443)
    assert proxy.was_refused("INSIDE.example", 443)
    assert not proxy.was_refused("inside.example", 80)
    assert not proxy.was_refused("site.example", 443)


@pytest.mark.parametrize(
    "request_line",
    [
        b"GET / HTTP/1.1",  # not an absolute address
        b"GET ftp://site.example/ HTTP/1.1",
        b"GET https://site.example/ HTTP/1.1",  # https comes as CONNECT
        b"CONNECT user:pw@site.example:443 HTTP/1.1",
        b"CONNECT site.example HTTP/1.1",  # no port
        b"CONNECT site.example:0 HTTP/1.1",
        b"CONNECT site.example:443/path HTTP/1.1",
        b"CONNECT site.example:443?q=1 HTTP/1.1",
        b"CONNECT site.example:443#x HTTP/1.1",
        b"GET http://site.example:0/ HTTP/1.1",
        b"GARBAGE",
        b"GET http://site.example/ SPDY/3",
    ],
)
def test_a_malformed_or_other_request_is_refused(
    proxy: EgressProxy, upstream: Upstream, request_line: bytes
) -> None:
    answer = _ask(proxy, request_line + b"\r\nHost: site.example\r\n\r\n")

    assert answer.startswith(b"HTTP/1.1 403")
    assert upstream.received == []


@pytest.mark.parametrize(
    "request_line",
    [
        b"GET http://[::1 HTTP/1.1",
        b"GET http://[::1/x HTTP/1.1",
        b"GET http://site.example:99999/ HTTP/1.1",
        b"CONNECT [::1 HTTP/1.1",
        b"CONNECT site.example:x HTTP/1.1",
    ],
)
def test_an_address_that_does_not_parse_is_answered_403(
    proxy: EgressProxy, upstream: Upstream, request_line: bytes
) -> None:
    # Not dropped without an answer: the browser is told, and the refusal is counted.
    answer = _ask(proxy, request_line + b"\r\nHost: x\r\n\r\n")

    assert answer.startswith(b"HTTP/1.1 403")
    assert upstream.received == []
    assert proxy.refused == 1


def test_a_tunnel_to_a_public_address_carries_bytes_both_ways(
    proxy: EgressProxy, upstream: Upstream
) -> None:
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
        client.sendall(
            _signed(proxy, b"CONNECT site.example:443 HTTP/1.1\r\nHost: site.example:443\r\n\r\n")
        )
        head = b""
        while b"\r\n\r\n" not in head:
            head += client.recv(4096)
        assert head.startswith(b"HTTP/1.1 200")
        client.sendall(b"HELLO / HTTP/1.1\r\n\r\n")
        reply = b""
        while not reply.endswith(b"ok"):
            chunk = client.recv(4096)
            if not chunk:
                break
            reply += chunk

    assert upstream.received == [b"HELLO / HTTP/1.1\r\n\r\n"]
    assert reply.endswith(b"ok")


def test_stopping_ends_the_tunnels_still_open(upstream: Upstream) -> None:
    # A browser that outlives its session must not keep a way out through an open tunnel.
    def connect(_address: str, _port: int, timeout: float) -> socket.socket:
        return socket.create_connection(("127.0.0.1", upstream.port), timeout=timeout)

    egress = EgressProxy(resolve=_resolve, connect=connect)
    egress.start()
    with socket.create_connection(("127.0.0.1", egress.port), timeout=5) as client:
        client.sendall(_signed(egress, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n"))
        head = b""
        while b"\r\n\r\n" not in head:
            head += client.recv(4096)
        assert head.startswith(b"HTTP/1.1 200")

        egress.stop()

        client.settimeout(3)
        assert client.recv(4096) == b""  # closed, not left waiting for its idle timeout


def test_a_plain_request_goes_on_in_origin_form_without_proxy_headers(
    proxy: EgressProxy, upstream: Upstream
) -> None:
    answer = _ask(
        proxy,
        b"GET http://site.example/a/b?q=1 HTTP/1.1\r\nHost: site.example\r\n"
        b"Proxy-Connection: keep-alive\r\nProxy-Authorization: " + _basic(b"x").encode() + b"\r\n"
        b"Connection: keep-alive\r\nAccept: */*\r\n\r\n",
    )

    (sent,) = upstream.received
    lines = sent.split(b"\r\n")
    assert lines[0] == b"GET /a/b?q=1 HTTP/1.1"
    assert b"Accept: */*" in lines
    assert b"Connection: close" in lines
    assert not any(line.lower().startswith(b"proxy-") for line in lines)
    assert b"Connection: keep-alive" not in lines
    assert answer.endswith(b"ok")


def test_the_session_stops_moving_bytes_past_its_budget(upstream: Upstream) -> None:
    upstream.reply = b"HTTP/1.1 200 OK\r\nContent-Length: 5000\r\n\r\n" + b"x" * 5000

    def connect(_address: str, _port: int, timeout: float) -> socket.socket:
        return socket.create_connection(("127.0.0.1", upstream.port), timeout=timeout)

    egress = EgressProxy(resolve=_resolve, connect=connect, max_bytes=1000)
    egress.start()
    try:
        answer = _ask(egress, b"GET http://site.example/ HTTP/1.1\r\nHost: site.example\r\n\r\n")
    finally:
        egress.stop()

    assert len(answer) < 1000


def test_connections_past_the_limit_are_turned_away(upstream: Upstream) -> None:
    egress = EgressProxy(resolve=_resolve, max_connections=1)
    egress.start()
    answer = b""
    try:
        with socket.create_connection(("127.0.0.1", egress.port), timeout=5):
            # The first holds the only slot while it waits for its request head.
            for _ in range(50):
                answer = _ask(egress, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n")
                if answer.startswith(b"HTTP/1.1 503"):
                    break
    finally:
        egress.stop()

    assert answer.startswith(b"HTTP/1.1 503")
    assert upstream.received == []


@pytest.mark.parametrize(
    "authorization",
    [None, _basic(b"x"), _bearer("x"), _basic(b"jarvis:wrong")],
    ids=["none", "garbage", "other-scheme", "wrong"],
)
def test_a_request_without_the_sessions_credential_is_refused(
    proxy: EgressProxy, upstream: Upstream, authorization: str | None
) -> None:
    # Another program on this PC may not use the browser's way out, or spend its budget.
    head = b"CONNECT site.example:443 HTTP/1.1\r\nHost: site.example:443\r\n"
    if authorization is not None:
        head += f"Proxy-Authorization: {authorization}\r\n".encode()

    answer = _ask(proxy, head + b"\r\n", signed=False)

    assert answer.startswith(b"HTTP/1.1 407")
    assert b'Proxy-Authenticate: Basic realm="jarvis"' in answer
    assert upstream.received == []


def test_each_proxy_has_a_credential_of_its_own() -> None:
    one, two = EgressProxy(resolve=_resolve), EgressProxy(resolve=_resolve)

    assert one.authorization != two.authorization
    assert one.authorization.startswith("Basic ")
    assert one.url(40123).startswith("http://jarvis:")
    assert one.url(40123).endswith("@127.0.0.1:40123")


def test_a_client_turned_away_can_still_read_why(monkeypatch: pytest.MonkeyPatch) -> None:
    request = b"CONNECT site.example:443 HTTP/1.1\r\n\r\n"
    egress = EgressProxy(resolve=_resolve, max_connections=1)
    egress.start()

    sent = threading.Event()
    sent.set()
    monkeypatch.setattr(socketserver.BaseServer, "verify_request", lambda *_: sent.wait(5))

    def is_closed(client: socket.socket) -> bool:
        try:
            client.sendall(request)
        except OSError:
            return True
        return False

    try:
        with socket.create_connection(("127.0.0.1", egress.port), timeout=5):
            assert wait_until(lambda: egress.connections == 1)  # the first takes the only slot
            sent.clear()
            with socket.create_connection(("127.0.0.1", egress.port), timeout=5) as client:
                client.sendall(request)
                sent.set()  # only now does the server look at it
                assert client.recv(4096).startswith(b"HTTP/1.1 503")
                assert client.recv(4096) == b""
                time.sleep(0.05)
                # No reset came. On a busy computer one overtakes the answer, which is then lost.
                assert client.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
            # It does not stay open for long, and only so many do.
            monkeypatch.setattr(proxy_module, "LINGER_S", 0.05)
            with socket.create_connection(("127.0.0.1", egress.port), timeout=5) as client:
                assert wait_until(lambda: is_closed(client))
            monkeypatch.setattr(proxy_module, "LINGER_S", 60.0)
            monkeypatch.setattr(proxy_module, "MAX_LINGERING", 0)
            with socket.create_connection(("127.0.0.1", egress.port), timeout=5) as client:
                assert wait_until(lambda: is_closed(client))
    finally:
        egress.stop()


def test_a_slot_is_taken_before_a_thread_is_made(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A burst of connections past the cap costs no thread each.
    made: list[str] = []
    real = threading.Thread

    class Counted(real):
        def __init__(
            self,
            *,
            target: Callable[..., object] | None = None,
            args: tuple[object, ...] = (),
            name: str | None = None,
            daemon: bool | None = None,
        ) -> None:
            made.append(getattr(target, "__name__", ""))
            super().__init__(target=target, args=args, name=name, daemon=daemon)

    egress = EgressProxy(resolve=_resolve, max_connections=1)
    egress.start()
    try:
        with socket.create_connection(("127.0.0.1", egress.port), timeout=5):
            assert wait_until(lambda: egress.connections == 1)  # the first takes the only slot
            monkeypatch.setattr(threading, "Thread", Counted)
            answers = [
                _ask(egress, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n") for _ in range(30)
            ]
            monkeypatch.undo()
    finally:
        egress.stop()

    assert all(answer.startswith(b"HTTP/1.1 503") for answer in answers)
    assert made.count("process_request_thread") == 0
    assert upstream.received == []


def test_a_request_head_sent_slowly_is_cut_at_one_deadline(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sending a byte before each read's timeout no longer keeps the slot.
    monkeypatch.setattr(proxy_module, "HEAD_TIMEOUT_S", 0.6)
    egress = EgressProxy(resolve=_resolve)
    egress.start()
    started = time.monotonic()
    try:
        with socket.create_connection(("127.0.0.1", egress.port), timeout=5) as client:
            answer = b""
            for byte in _signed(egress, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n"):
                try:
                    client.sendall(bytes([byte]))
                except OSError:
                    break
                if time.monotonic() - started > 3:
                    break
                time.sleep(0.1)  # the head arrives a byte at a time: the deadline is real time
            client.settimeout(3)
            with contextlib.suppress(OSError):
                answer = client.recv(4096)
    finally:
        egress.stop()

    assert time.monotonic() - started < 3
    assert not answer.startswith(b"HTTP/1.1 200")
    assert upstream.received == []


def test_an_oversized_request_head_is_refused_even_in_one_read() -> None:
    sender, receiver = socket.socketpair()
    with sender, receiver:
        sender.sendall(
            b"GET / HTTP/1.1\r\nX-Example: " + b"a" * proxy_module.MAX_HEAD + b"\r\n\r\n"
        )
        with pytest.raises(proxy_module.RefusedError, match="too long"):
            proxy_module._head(receiver)  # head framing


def test_a_request_head_at_the_limit_can_arrive_with_a_body() -> None:
    sender, receiver = socket.socketpair()
    prefix = b"POST / HTTP/1.1\r\nX-Example: "
    head = prefix + b"a" * (proxy_module.MAX_HEAD - len(prefix) - 4)
    with sender, receiver:
        sender.sendall(head + b"\r\n\r\nbody")
        assert proxy_module._head(receiver) == (head, b"body")
        assert receiver.gettimeout() == proxy_module.CONNECT_TIMEOUT_S


def test_pending_connections_have_their_own_smaller_limit(
    proxy: EgressProxy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(proxy_module, "MAX_PENDING", 1, raising=False)
    request = b"GET http://site.example/ HTTP/1.1\r\n\r\n"
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as first:
        # Accept the first socket before testing the pending limit. The test proxy has 48
        # total slots, so a 503 here can only come from the separate limit.
        assert wait_until(lambda: proxy.connections == 1, 1)
        assert _ask(proxy, request).startswith(b"HTTP/1.1 503")
        first.sendall(_signed(proxy, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n"))
        with first.makefile("rb") as response:
            assert response.readline().startswith(b"HTTP/1.1 200")
        assert _ask(proxy, request, signed=False).startswith(b"HTTP/1.1 407")


def test_lookups_at_once_are_bounded(upstream: Upstream, monkeypatch: pytest.MonkeyPatch) -> None:
    # A lookup the system never answers outlives its caller; past the bound, more are refused.
    monkeypatch.setattr(proxy_module, "MAX_LOOKUPS", 2)
    release = threading.Event()
    asked: list[str] = []

    def stuck(host: str, port: int, **_kw: object) -> list[tuple[Any, ...]]:
        asked.append(host)
        release.wait(10)
        return _resolve(host, port)

    def connect(_address: str, _port: int, timeout: float) -> socket.socket:
        return socket.create_connection(("127.0.0.1", upstream.port), timeout=timeout)

    egress = EgressProxy(resolve=stuck, connect=connect)
    egress.start()
    held: list[socket.socket] = []
    try:
        held.extend(socket.create_connection(("127.0.0.1", egress.port), timeout=5) for _ in "ab")
        for client in held:
            client.sendall(_signed(egress, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n"))
        assert wait_until(lambda: len(asked) >= 2)
        third = _ask(egress, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n")
    finally:
        release.set()
        for client in held:
            client.close()
        egress.stop()

    assert third.startswith(b"HTTP/1.1 403")
    assert len(asked) == 2


def test_a_lookup_that_ends_after_stop_dials_nothing(upstream: Upstream) -> None:
    release = threading.Event()
    looked_up = threading.Event()
    dialled: list[str] = []

    def slow(host: str, port: int, **_kw: object) -> list[tuple[Any, ...]]:
        looked_up.set()
        release.wait(10)
        return _resolve(host, port)

    def connect(address: str, _port: int, timeout: float) -> socket.socket:
        dialled.append(address)
        return socket.create_connection(("127.0.0.1", upstream.port), timeout=timeout)

    egress = EgressProxy(resolve=slow, connect=connect)
    egress.start()
    with socket.create_connection(("127.0.0.1", egress.port), timeout=5) as client:
        client.sendall(_signed(egress, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n"))
        assert looked_up.wait(5)
        egress.stop()
        release.set()
        client.settimeout(3)
        with contextlib.suppress(OSError):
            client.recv(4096)

    settle(0.3)  # the lookup's thread has ended or dialled by then
    assert dialled == []


def test_unix_socket_proxy_allows_public_blocks_private_and_cleans_up(
    upstream: Upstream, tmp_path_factory: pytest.TempPathFactory
) -> None:
    def connect(address: str, _port: int, timeout: float) -> socket.socket:
        assert address == PUBLIC
        return socket.create_connection(("127.0.0.1", upstream.port), timeout=timeout)

    # Keep the socket path inside pytest's basetemp (for conftest's Unix-socket guard) and
    # short enough for Linux's 108-byte AF_UNIX sun_path limit.
    sock_path = tmp_path_factory.getbasetemp() / "u.sock"
    egress = EgressProxy(resolve=_resolve, connect=connect, unix_socket=sock_path)
    assert egress.start() == 0
    try:
        assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(str(sock_path))
            client.sendall(
                _signed(
                    egress, b"GET http://site.example/hi HTTP/1.1\r\nHost: site.example\r\n\r\n"
                )
            )
            reply = b""
            while chunk := client.recv(4096):
                reply += chunk
        assert reply.startswith(b"HTTP/1.1 200 OK")
        assert reply.endswith(b"\r\n\r\nok")

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(str(sock_path))
            client.sendall(
                _signed(
                    egress,
                    b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n",
                )
            )
            blocked = b""
            while chunk := client.recv(4096):
                blocked += chunk
        assert blocked.startswith(b"HTTP/1.1 403")
    finally:
        egress.stop()
    assert not sock_path.exists()


def _tunnel(egress: EgressProxy) -> socket.socket:
    """Open a tunnel through the proxy and return the browser's end, its `200` read."""
    client = socket.create_connection(("127.0.0.1", egress.port), timeout=5)
    client.sendall(_signed(egress, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n"))
    assert client.recv(4096).startswith(b"HTTP/1.1 200")
    return client


@pytest.fixture
def silent_upstreams() -> Iterator[Callable[[str, int, float], socket.socket]]:
    """A connector to upstreams that keep every connection open and send nothing."""
    held: list[socket.socket] = []

    def connect(_address: str, _port: int, _timeout: float) -> socket.socket:
        ours, theirs = socket.socketpair()
        held.append(theirs)
        return ours

    yield connect
    for sock in held:
        sock.close()


def test_a_connection_at_the_limit_closes_the_tunnel_quiet_longest(
    monkeypatch: pytest.MonkeyPatch, silent_upstreams: Callable[[str, int, float], socket.socket]
) -> None:
    # Chrome keeps a site's connections open for reuse: at the cap, the next page was turned away.
    monkeypatch.setattr(proxy_module, "EVICT_QUIET_S", 0.2)
    egress = EgressProxy(resolve=_resolve, connect=silent_upstreams, max_connections=1)
    egress.start()
    try:
        with _tunnel(egress) as quiet:
            time.sleep(0.4)
            with _tunnel(egress):
                quiet.settimeout(2)
                assert quiet.recv(4096) == b""  # closed to make room
    finally:
        egress.stop()


def test_a_tunnel_in_use_is_not_closed_for_a_new_connection(
    silent_upstreams: Callable[[str, int, float], socket.socket],
) -> None:
    egress = EgressProxy(resolve=_resolve, connect=silent_upstreams, max_connections=1)
    egress.start()
    try:
        with _tunnel(egress):
            answer = _ask(egress, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n")
    finally:
        egress.stop()

    assert answer.startswith(b"HTTP/1.1 503")


def test_a_refused_host_is_never_looked_up(upstream: Upstream) -> None:
    looked: list[str] = []

    def resolve(host: str, port: int, **options: object) -> list[tuple[Any, ...]]:
        looked.append(host)
        return _resolve(host, port, **options)

    def connect(_address: str, _port: int, timeout: float) -> socket.socket:
        return socket.create_connection(("127.0.0.1", upstream.port), timeout=timeout)

    egress = EgressProxy(
        resolve=resolve,
        connect=connect,
        refuse=lambda host: "Nobody asked for it." if host == "shut.example" else "",
    )
    egress.start()
    try:
        for host, status in (("shut.example", b"403"), ("site.example", b"200")):
            answer = _ask(egress, f"GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
            assert answer.split(b" ")[1] == status
            assert (b"Nobody asked for it." in answer) is (status == b"403")
        assert "shut.example" not in looked
    finally:
        egress.stop()


def test_the_site_gets_the_host_that_was_asked_for(proxy: EgressProxy, upstream: Upstream) -> None:
    """A shared server picks the site by `Host`, so that is the address that was checked."""
    head = b"GET http://site.example/in HTTP/1.1\r\nHost: other.example\r\nhost: third.example"
    _ask(proxy, head + b"\r\n\r\n")
    (got,) = upstream.received
    assert b"other.example" not in got
    assert [x for x in got.split(b"\r\n") if x.lower().startswith(b"host")] == [
        b"Host: site.example"
    ]


def _greeting(name: str) -> bytes:
    """Return a real TLS client's first bytes to the site `name`."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    out = ssl.MemoryBIO()
    client = context.wrap_bio(ssl.MemoryBIO(), out, server_hostname=name)
    with contextlib.suppress(ssl.SSLWantReadError):
        client.do_handshake()
    return out.read()


def _through(egress: EgressProxy, upstream: Upstream, pieces: list[bytes]) -> bytes:
    """Send `pieces` through a tunnel to site.example, and return what reached it."""
    request = _signed(egress, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n")
    with socket.create_connection(("127.0.0.1", egress.port), timeout=5) as client:
        client.sendall(request)
        assert b" 200 " in client.recv(4096)
        with contextlib.suppress(OSError):  # a refused tunnel is closed before all was sent
            for piece in pieces:
                client.sendall(piece)
                settle(0.05)
            client.shutdown(socket.SHUT_WR)
            while client.recv(4096):
                pass
    wait_until(lambda: len(upstream.received) == 1)
    return upstream.received[0]


def _old_greeting(name: str) -> bytes:
    """Return a TLS 1.1 greeting, which some servers still answer and OpenSSL here does not."""
    body = b"\x03\x02" + bytes(32) + b"\0" + b"\0\x02\xc0\x13" + b"\x01\0"
    host = name.encode()
    entry = b"\0" + len(host).to_bytes(2) + host
    names = len(entry).to_bytes(2) + entry
    extension = b"\0\0" + len(names).to_bytes(2) + names
    body += len(extension).to_bytes(2) + extension
    hello = b"\x01" + len(body).to_bytes(3) + body
    return b"\x16\x03\x01" + len(hello).to_bytes(2) + hello


def _ssl2_greeting() -> bytes:
    """Return a greeting in SSL 2's format, which OpenSSL still reads and which names no site."""
    hello = b"\x01\x03\x03\0\x03\0\0\0\x20\0\xc0\x2f" + bytes(32)
    return bytes([0x80, len(hello)]) + hello


@pytest.mark.parametrize(
    ("said", "opens"),
    [
        (_greeting("site.example"), True),
        (_greeting("shut.example"), False),
        (_greeting("SHUT.example"), False),
        (_old_greeting("shut.example"), False),
        (_ssl2_greeting() + b"GET /in HTTP/1.1\r\nHost: shut.example\r\n\r\n", False),
        (b"\x16\x03\x01\0\x05hello", False),
        (b"GET /in HTTP/1.1\r\nHost: site.example\r\n\r\n", False),
        (b"\r\nGET /in HTTP/1.1\r\nHost: shut.example\r\n\r\n", False),
        (b"get http://shut.example/in HTTP/1.1\r\nHost: site.example\r\n\r\n", False),
    ],
)
@pytest.mark.parametrize("cuts", [(), (1,), (3, 40)])
def test_a_tunnel_to_an_open_host_does_not_reach_a_shut_site(
    upstream: Upstream, said: bytes, opens: bool, cuts: tuple[int, ...]
) -> None:
    egress = EgressProxy(
        resolve=_resolve,
        connect=lambda _a, _p, timeout: socket.create_connection(
            ("127.0.0.1", upstream.port), timeout=timeout
        ),
        refuse=lambda host: "Nobody asked for it." if host.lower() == "shut.example" else "",
    )
    egress.start()
    edges = [0, *cuts, len(said)]
    pieces = [said[a:b] for a, b in itertools.pairwise(edges)]
    try:
        assert _through(egress, upstream, pieces) == (said if opens else b"")
        assert egress.refused == (0 if opens else 1)
    finally:
        egress.stop()


def test_a_name_too_long_for_a_host_is_refused_before_anyone_is_asked() -> None:
    asked: list[str] = []
    egress = EgressProxy(resolve=_resolve, refuse=lambda host: asked.append(host) or "")
    egress.start()
    try:
        answer = _ask(egress, f"CONNECT {'a.' * 130}example:443 HTTP/1.1\r\n\r\n".encode())
        assert answer.split(b" ")[1] == b"403"
        assert not asked
    finally:
        egress.stop()


def test_without_a_rule_a_tunnel_carries_any_protocol(
    proxy: EgressProxy, upstream: Upstream
) -> None:
    said = b"GET /chat HTTP/1.1\r\nHost: site.example\r\nUpgrade: websocket\r\n\r\n"
    assert _through(proxy, upstream, [said]) == said


@pytest.mark.parametrize(
    "header",
    [b"X: y\nHost: other.example", b"X: y\rHost: other.example", b"Host:\r\n other.example"],
)
def test_a_header_two_servers_may_read_two_ways_is_refused(
    proxy: EgressProxy, upstream: Upstream, header: bytes
) -> None:
    answer = _ask(proxy, b"GET http://site.example/ HTTP/1.1\r\n" + header + b"\r\n\r\n")
    assert answer.split(b" ")[1] == b"403"
    assert not upstream.received
