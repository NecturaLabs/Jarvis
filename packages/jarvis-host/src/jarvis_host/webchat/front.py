"""Let the Rust program `jarvis-web` hold Jarvis Web's address (ADR 0070).

The program serves the page's files and the public status. Every other request comes back here on a
socket of its own and is answered as if its client had connected to it. The two talk over a private
pair of sockets: when either ends, the other reads its end.

The listening sockets stay open here. While the program is started again, new connections wait in
them, and when it cannot be started the Python server serves the same address.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self
from urllib.parse import urlsplit

from jarvis_host.webchat.http_base import PERMISSIONS
from jarvis_host.webchat.images import MAX_IMAGE_BYTES
from jarvis_host.webchat.pagefiles import ASSET_DIR, ASSETS, CSP
from jarvis_host.webchat.server import MAX_CONNECTIONS, Server
from jarvis_host.webchat.services import public_status
from jarvis_host.webchat.transport import LOOPBACK, TlsHttp3Server, alt_svc

if TYPE_CHECKING:
    from types import TracebackType

    from jarvis.config_webchat import WebchatConfig
    from jarvis_host.webchat.server import Site

LOG = logging.getLogger(__name__)
# Both ends must speak the same one: raise it with `PROTOCOL` in host-rs/web/src/link.rs.
PROTOCOL: Final = 1
BUILT = Path(__file__).parents[5] / "host-rs" / "target" / "release" / "jarvis-web"
BACKLOG: Final = 128  # connections that may wait while the program is started again
START_S = 10.0  # for the program to say it is ready
END_S = 5.0  # for the program to send the last replies and end
CRASHES = 5  # within `CRASH_WINDOW_S`, and the Python server takes over
CRASH_WINDOW_S = 60.0
HEAD_S = 10.0  # as `Server` gives a connection it accepted


class FrontError(Exception):
    """The program could not be started, and why."""


def program(settings: WebchatConfig) -> Path:
    """Return the program to start: the one named in the settings, or the checkout's own build."""
    return Path(settings.program).expanduser() if settings.program else BUILT


def problem(path: Path) -> str:
    """Return why the program at `path` cannot be used, or "" when it can."""
    return unusable(path, "jarvis-web", ["protocol", str(PROTOCOL)])


def unusable(path: Path, name: str, protocol: list[str]) -> str:
    """Return why the program `name` at `path` cannot be used here, or "" when it can.

    `protocol` is how its `--version` ends when it was built from this version of Jarvis.
    """
    if not path.is_file():
        return f"there is no program at {path}"
    try:
        said = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=START_S,
            check=True,
            env={},
        ).stdout.split()
    except OSError, subprocess.SubprocessError, ValueError:
        return f"{path} does not run"
    if said[:1] != [name] or said[-len(protocol) :] != protocol:
        return f"{path} was built from another version of Jarvis"
    return ""


def serve_http(path: Path, port: int, site: Site) -> FrontServer:
    """Serve plain HTTP on loopback through the program at `path`, or raise `FrontError`."""
    backend = Server(port, site)
    return _started(path, backend, [backend.socket])


def serve_https(path: Path, port: int, site: Site, cert: Path, key: Path) -> FrontServer:
    """Serve HTTP/3, HTTP/2 and HTTP/1.1 on loopback as `serve_http` serves plain HTTP."""
    listeners = _tcp_and_udp(port)
    bound = int(listeners[0].getsockname()[1])
    if not site.origin:
        origin = f"https://{LOOPBACK}:{bound}"
        site = replace(site, origin=origin, loopback=origin)
    backend = Server(0, site, bind=False)
    backend.alt_svc = alt_svc(bound)
    return _started(path, backend, listeners, (cert.absolute(), key.absolute()))


def _started(
    path: Path,
    backend: Server,
    listeners: list[socket.socket],
    tls: tuple[Path, Path] | None = None,
) -> FrontServer:
    try:
        return FrontServer(path, backend, listeners, tls)
    except FrontError:
        for listener in listeners:
            listener.close()
        backend.server_close()
        raise


def _tcp_and_udp(port: int) -> list[socket.socket]:
    """Bind the same loopback port for TCP and UDP.

    Raises:
        OSError: the port, or eight chosen by the system, could not be bound for both.
    """
    tries = 1 if port else 8
    while True:
        tries -= 1
        tcp = socket.create_server((LOOPBACK, port), backlog=BACKLOG)
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            udp.bind(tcp.getsockname())
        except OSError:
            tcp.close()
            udp.close()
            if not tries:
                raise
        else:
            return [tcp, udp]


class FrontServer:
    """The running program with the Python server behind it, used as either server is alone."""

    def __init__(
        self,
        path: Path,
        backend: Server,
        listeners: list[socket.socket],
        tls: tuple[Path, Path] | None = None,
    ) -> None:
        """Start the program at `path` on `listeners`, with `backend` for what it hands on.

        A program that cannot be started raises `FrontError`.
        """
        self._path = path
        self._backend = backend
        self._listeners = listeners
        self._tls = tls
        self._bound: tuple[str, int] = listeners[0].getsockname()
        self._lock = threading.Lock()  # over the three below
        self._stopping = False
        self._alone: Server | TlsHttp3Server | None = None  # serving, once the program is given up
        self._link, self._process = self._start()
        self._ended = threading.Event()  # that `serve_forever` is not running
        self._ended.set()

    @property
    def site(self) -> Site:
        """The site served."""
        return self._backend.site

    @property
    def server_address(self) -> tuple[str, int]:
        """The bound host and port."""
        return self._bound

    @property
    def port(self) -> int:
        """The bound port."""
        return self._bound[1]

    @property
    def pid(self) -> int:
        """The program's process ID."""
        return self._process.pid

    def _hello(self) -> dict[str, object]:
        """Return what the program must know, so that it holds no second copy of any of it."""
        site = self.site
        origins = [origin for origin in (site.origin, site.loopback) if origin]
        cert, key = self._tls or ("", "")
        return {
            "protocol": PROTOCOL,
            "hosts": [(urlsplit(o).netloc, o.startswith("https://")) for o in origins],
            "page": site.page,
            "content_security_policy": CSP,
            "permissions_policy": PERMISSIONS,
            "assets": {
                path: (str(ASSET_DIR / name), kind) for path, (name, kind) in ASSETS.items()
            },
            "connections": MAX_CONNECTIONS,
            "largest_body": MAX_IMAGE_BYTES,
            "tls": {"chain": str(cert), "key": str(key), "alt_svc": self._backend.alt_svc}
            if self._tls
            else None,
        }

    def _start(self) -> tuple[socket.socket, subprocess.Popen[bytes]]:
        try:
            link, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        except OSError as exc:
            msg = f"no socket to {self._path}: {exc.strerror}"
            raise FrontError(msg) from None
        with theirs:
            try:
                # It gets nothing of this process but the socket, and its errors go to the same log.
                process = subprocess.Popen(
                    [str(self._path)],
                    stdin=theirs.fileno(),
                    stdout=subprocess.DEVNULL,
                    env={},
                    cwd="/",
                )
            except OSError as exc:
                link.close()
                msg = problem(self._path) or f"{self._path}: {exc.strerror}"
                raise FrontError(msg) from None
        link.settimeout(START_S)
        try:
            self._listeners[0].listen(BACKLOG)
            hello = json.dumps(self._hello()).encode()
            socket.send_fds(link, [hello], [listener.fileno() for listener in self._listeners])
            ready = link.recv(64) == b"ready"
        except OSError:
            ready = False
        if not ready:
            link.close()
            _end(process)
            msg = problem(self._path) or f"{self._path} did not get ready"
            raise FrontError(msg)
        link.settimeout(None)
        return link, process

    def serve_forever(self) -> None:
        """Answer what the program hands on until `shutdown`, starting it again if it ends."""
        self._ended.clear()
        crashes: list[float] = []
        try:
            while self._relay():
                now = time.monotonic()
                crashes = [at for at in crashes if now - at < CRASH_WINDOW_S] + [now]
                if len(crashes) >= CRASHES or not self._start_again():
                    self._serve_alone()
                    return
        finally:
            self._ended.set()

    def _relay(self) -> bool:
        """Take requests until the program ends; return whether it did so by itself."""
        link = self._link
        while True:
            try:
                said, sockets, _, _ = socket.recv_fds(link, 64, 1)
            except OSError:
                break
            if not said:
                break
            if said == b"status":
                self._ask_status(link)
            elif sockets:
                os.set_inheritable(sockets[0], False)  # ruff: ignore[boolean-positional-value-in-call] - as sockets made here are
                self._take(socket.socket(fileno=sockets[0]))
        link.close()
        code = _end(self._process)
        with self._lock:
            if self._stopping:
                return False
        LOG.error("Jarvis Web's front program ended by itself (exit %s).", code)
        return True

    def _take(self, request: socket.socket) -> None:
        request.settimeout(HEAD_S)
        try:
            self._backend.process_request(request, (LOOPBACK, 0))
        except OSError, RuntimeError:  # no thread to be had: this request alone fails
            LOG.exception("A web request could not be taken.")
            self._backend.shutdown_request(request)

    def _ask_status(self, link: socket.socket) -> None:
        teller = threading.Thread(
            target=self._tell_status, args=(link,), name="jarvis-web-status", daemon=True
        )
        try:
            teller.start()
        except RuntimeError:  # no thread to be had
            with contextlib.suppress(OSError):
                link.sendall(b"null")

    def _tell_status(self, link: socket.socket) -> None:
        status: object = None  # as an answer too: the program then hands the requests on
        try:
            status = public_status(self.site.chat)
        finally:
            with contextlib.suppress(OSError):
                link.sendall(json.dumps(status).encode())

    def _start_again(self) -> bool:
        """Start the program again; return whether it runs, or no longer has to."""
        with self._lock:
            if self._stopping:
                return True
            try:
                self._link, self._process = self._start()
            except FrontError as exc:
                LOG.error("Jarvis Web's front program did not start again: %s.", exc)  # ruff: ignore[logging-error-instead-of-exception] - the words say it all
                return False
        return True

    def _serve_alone(self) -> None:
        """Serve the address without the program, until `shutdown`."""
        with self._lock:
            if self._stopping:
                return
            LOG.error("The Python server now holds Jarvis Web's address by itself.")
            if self._tls:
                for listener in self._listeners:
                    listener.close()
                self._alone = TlsHttp3Server(self.port, self.site, *self._tls)
            else:
                self._alone = self._backend
        self._alone.serve_forever()

    def shutdown(self) -> None:
        """Take no new request, let the replies under way reach their readers, and stop."""
        with self._lock:
            self._stopping = True
            alone = self._alone
            if alone is None:
                with contextlib.suppress(OSError):
                    self._link.shutdown(socket.SHUT_RDWR)
        if alone is not None:
            alone.shutdown()
        self._ended.wait(2 * END_S)

    def server_close(self) -> None:
        """Stop, and free the address."""
        self.shutdown()
        self._link.close()
        _end(self._process)
        for listener in self._listeners:
            listener.close()
        if isinstance(self._alone, TlsHttp3Server):
            self._alone.server_close()
        self._backend.server_close()

    def __enter__(self) -> Self:
        """Return the running server."""
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        """Stop the program and the server behind it."""
        self.server_close()


def _end(process: subprocess.Popen[bytes]) -> int:
    """Wait for a program whose socket was closed to end, and end it when it does not."""
    try:
        return process.wait(END_S)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()
