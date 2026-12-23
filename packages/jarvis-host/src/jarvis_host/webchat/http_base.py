"""HTTP headers, origin checks and browser identity shared by Jarvis Web routes."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import socket
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, cast, override
from urllib.parse import quote, urlsplit

from jarvis import contract, logfiles
from jarvis_host.webchat.auth import (
    SESSION_COOKIE,
    Identity,
    cookie,
    read_cookie,
)
from jarvis_host.webchat.browsers import COOKIE_AGE
from jarvis_host.webchat.pagefiles import CSP
from jarvis_host.webchat.profilefiles import RefusedError
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.weblog import Exchange, TurnedAway
from jarvis_host.webchat.workspaces import WorkspaceStaleError
from jarvis_host.webchat.writes import write_in_pieces

if TYPE_CHECKING:
    from jarvis_host.webchat.server import Server, Site
    from jarvis_host.webchat.workspace_api import Answer

LOG = logging.getLogger(__name__)
LOGGED = "logged"  # a note on an exception that the server need not log again
# Only the browser's own microphone, asked for by this page; nothing else it could reach.
PERMISSIONS = "microphone=(self), camera=(), geolocation=(), payment=(), usb=()"


class Handed(socket.socket):
    """A connection the front program handed on, and the ID it logs the request under."""

    request_id: str = ""


class BoundedServer(ThreadingHTTPServer):
    """A server with room for so many connections, whose failed ones go to the log."""

    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        connections: int,
        *,
        bind: bool = True,
    ) -> None:
        """Serve at most `connections` at once."""
        self._connections = threading.BoundedSemaphore(connections)
        self._turned_away = TurnedAway()
        super().__init__(address, handler, bind_and_activate=bind)

    @override
    def process_request(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: tuple[str, int]
    ) -> None:
        """Reserve a connection slot before creating a handler thread."""
        if not self._connections.acquire(blocking=False):
            self._turned_away.one_more()
            self.shutdown_request(request)
            return
        self._turned_away.rest()
        try:
            super().process_request(request, client_address)
        except Exception:
            self._connections.release()
            raise

    @override
    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: tuple[str, int]
    ) -> None:
        """Release the slot when the handler exits."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    @override
    def server_close(self) -> None:
        """Close the listener, and log what is left to say."""
        super().server_close()
        self._turned_away.rest(at_the_end=True)

    @override
    def handle_error(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: tuple[str, int]
    ) -> None:
        """Log what no handler logged under its request, without the address it came from."""
        error = sys.exception()
        if LOGGED not in getattr(error, "__notes__", ()) and not isinstance(
            error, ConnectionError | TimeoutError
        ):
            LOG.error("A web connection failed.", exc_info=error)


class HttpHandler(BaseHTTPRequestHandler):
    """Handle HTTP responses and browser identity before dispatch to a route."""

    protocol_version = "HTTP/1.1"
    BODY_DEADLINE_S = 10.0  # a JSON body arrives whole within this, however it is sent
    WRITE_TIMEOUT_S = 60.0  # generous write timeout so large/streamed responses never truncate
    UPLOAD_DEADLINE_S = 15.0  # a picture or recording body, plus its time at `MIN_UPLOAD_RATE`
    MIN_UPLOAD_RATE = 128 * 1024  # bytes a second: a slow phone line still sends 10 MB in time
    _chunked: bool = False
    _write_lock: threading.Lock | None = None
    _exchange: Exchange | None = None

    @classmethod
    def upload_deadline(cls, length: int) -> float:
        """Return the seconds an upload of `length` bytes has to arrive whole."""
        return cls.UPLOAD_DEADLINE_S + length / cls.MIN_UPLOAD_RATE

    @property
    def _site(self) -> Site:
        return cast("Server", self.server).site

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Keep browser URLs and OAuth query strings out of service logs."""

    @override
    def handle_one_request(self) -> None:
        """Handle a request under its own ID, and log how it ended."""
        self._exchange = None
        handed = getattr(self.connection, "request_id", "")  # the front's own, in its lines too
        with logfiles.request_labels(channel="web", source="http", request=handed):
            failure: BaseException | None = None
            try:
                super().handle_one_request()
            except RefusedError as exc:
                failure = exc
                LOG.exception("A profile's chats were not opened.")
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "Your chats could not be read.")
            except BaseException as exc:
                failure = exc
                if not isinstance(exc, ConnectionError | TimeoutError):
                    LOG.exception("A web request failed.")  # here it has the request's ID
                    exc.add_note(LOGGED)
                raise
            finally:
                if self._exchange is not None:
                    self._exchange.ended(failure)

    @override
    def log_error(self, format: str, *args: object) -> None:
        """Keep that the client went quiet, the one thing the standard handler only says here."""
        if self._exchange is not None and any(isinstance(arg, TimeoutError) for arg in args):
            self._exchange.timed_out = True

    @override
    def parse_request(self) -> bool:
        """Read the head of the request, which its log line begins with.

        One that names no HTTP version ends here: it has no headers, so no site address.
        """
        whole = super().parse_request() and self.request_version != "HTTP/0.9"
        if whole:
            self._exchange = Exchange(self.command, self.path, self.headers)
        return whole

    @override
    def send_response_only(self, code: int, message: str | None = None) -> None:
        """Begin the response, and keep its status for the log."""
        if self._exchange is not None:
            self._exchange.status = int(code)
        super().send_response_only(code, message)

    @override
    def end_headers(self) -> None:
        """Advertise QUIC when a TLS listener is serving the request."""
        if alt_svc := cast("Server", self.server).alt_svc:
            self.send_header("Alt-Svc", alt_svc)
        super().end_headers()

    def _headers(
        self,
        status: int,
        kind: str,
        length: int | None = None,
        *,
        cookies: tuple[str, ...] = (),
        extra: tuple[tuple[str, str], ...] = (),
    ) -> None:
        streaming = length is None
        self._chunked = streaming
        if streaming:
            self._write_lock = threading.Lock()
        self.close_connection = True
        with contextlib.suppress(OSError):
            self.connection.settimeout(self.WRITE_TIMEOUT_S)
        self.send_response_only(status)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store, no-transform" if streaming else "no-store")
        if streaming:
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        if not any(name.lower() == "content-security-policy" for name, _ in extra):
            self.send_header("Content-Security-Policy", CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", PERMISSIONS)
        self.send_header("Connection", "close")
        if self._secure():
            self.send_header("Strict-Transport-Security", "max-age=86400")
        if self._from_page():
            self.send_header("Access-Control-Allow-Origin", self._site.page)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")
        for header_name, header_value in extra:
            self.send_header(header_name, header_value)
        for value in cookies:
            self.send_header("Set-Cookie", value)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _send(self, status: int, kind: str, data: bytes, cookies: tuple[str, ...] = ()) -> None:
        self._headers(status, kind, len(data), cookies=cookies)
        write_in_pieces(self.wfile, data)
        self.wfile.flush()

    def _json(
        self, data: object, status: int = HTTPStatus.OK, cookies: tuple[str, ...] = ()
    ) -> None:
        self._send(status, "application/json", json.dumps(data).encode(), cookies)

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    def _origin(self) -> str:
        site = self._site
        host = self.headers.get_all("Host")
        return next(
            (
                origin
                for origin in (site.origin, site.loopback)
                if origin and host == [urlsplit(origin).netloc]
            ),
            "",
        )

    def _from_page(self) -> bool:
        """Say whether the request came from the separately hosted page."""
        page = self._site.page
        return bool(page) and self.headers.get_all("Origin") == [page]

    def _back(self, path: str) -> str:
        """Return where the browser goes after a sign-in step: the page, wherever it is hosted."""
        return self._site.page + path

    def do_OPTIONS(self) -> None:
        """Let the separately hosted page send its JSON and recordings, and nothing else."""
        method = self.headers.get("Access-Control-Request-Method", "")
        if not self._origin() or not self._from_page() or method not in {"GET", "POST"}:
            self._error(HTTPStatus.FORBIDDEN, contract.TEXTS["voice"]["elsewhere"])
            return
        self.send_response_only(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", self._site.page)
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "7200")
        self.send_header("Vary", "Origin")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _secure(self) -> bool:
        return self._origin().startswith("https://")

    def _history(self, profile: str) -> Chats:
        return Chats(self._site.root / "profiles" / profile / "chat.sqlite3")

    def _cookie(self, name: str) -> str:
        prefix = "__Host-" if self._secure() else ""
        headers = self.headers.get_all("Cookie", [])
        return read_cookie(headers[0], prefix + name) if len(headers) == 1 else ""

    def _set_cookie(self, name: str, value: str = "", age: int = 0) -> str:
        return cookie(name, value, age, secure=self._secure())

    def _session_key(self) -> str:
        """Hash the current session cookie so requests bind to this exact browser session."""
        token = self._cookie(SESSION_COOKIE)
        return hashlib.sha256(token.encode()).hexdigest() if token else ""

    def _kept_cookie(self) -> tuple[str, ...]:
        """Return the cookie of this signed-in browser, when it is to be given again."""
        store = self._site.auth_store
        agent = self.headers.get("User-Agent", "")
        if store is None or not store.cookie_due(self._session_key(), agent):
            return ()
        return (self._set_cookie(SESSION_COOKIE, self._cookie(SESSION_COOKIE), COOKIE_AGE),)

    def _identity(self) -> Identity | None:
        site = self._site
        store = site.auth_store
        if store is None:
            return Identity("", "Local")
        user = store.session(self._cookie(SESSION_COOKIE))
        if user is not None:
            logfiles.label(account=user.profile)
        if (
            user is not None
            and (site.google if user.provider == "google" else site.auth) is not None
        ):
            return user
        return None

    def _redirect(self, location: str, *cookies: str) -> None:
        self._headers(
            HTTPStatus.SEE_OTHER, "text/plain", 0, cookies=cookies, extra=(("Location", location),)
        )

    def _line(self, payload: bytes) -> None:
        """Write one event line, framed as the response is."""
        frame = f"{len(payload):x}\r\n".encode() + payload + b"\r\n" if self._chunked else payload
        with self._write_lock or contextlib.nullcontext():
            self.wfile.write(frame)
            self.wfile.flush()

    def _end_stream(self) -> None:
        if self._chunked:
            self._chunked = False
            with self._write_lock or contextlib.nullcontext(), contextlib.suppress(OSError):
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

    def _workspace(self, answer: Answer) -> None:
        """Send what a workspace request gave: JSON, or a file to download."""
        opened = self.headers.get("Sec-Fetch-Mode") == "navigate"
        if answer.body is not None and opened and answer.status != HTTPStatus.OK:
            # The page asks first and then lets the browser save it. A refusal in between must not
            # take the place of the page, and with it what is being written there.
            self._headers(HTTPStatus.NO_CONTENT, "text/plain", 0)
            return
        if answer.body is not None:
            payload = json.dumps(answer.body).encode()
            self._headers(answer.status, "application/json", len(payload), extra=answer.extra)
            write_in_pieces(self.wfile, payload)
            self.wfile.flush()
            return
        try:
            self._file(answer)
        finally:
            if answer.done:
                answer.done()

    def _file(self, answer: Answer) -> None:
        """Send a file under its own name, whatever script that is written in."""
        plain = answer.name.encode("ascii", "replace").decode().replace("?", "_")
        disposition = f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(answer.name)}"
        size = len(answer.data) if answer.pieces is None else answer.size
        extra = (("Content-Disposition", disposition), *answer.extra)
        self._headers(answer.status, answer.mime, size, extra=extra)
        if answer.pieces is None:
            write_in_pieces(self.wfile, answer.data)
            return
        # A file that changes or a reader that leaves cuts the body short, with no end to it.
        with contextlib.suppress(OSError, WorkspaceStaleError):
            for piece in answer.pieces:
                self._line(piece)
            self._end_stream()
