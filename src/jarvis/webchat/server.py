"""Loopback HTTP service for Jarvis Chat."""

import contextlib
import hashlib
import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, cast, override
from urllib.parse import parse_qs, urlsplit

from jarvis import __version__
from jarvis.config import EFFORTS, ConfigError
from jarvis.spotify.auth import SpotifyAuthError
from jarvis.webchat import listen, run_control
from jarvis.webchat.auth import (
    FLOW_AGE,
    SESSION_AGE,
    SESSION_COOKIE,
    AuthError,
    DiscordAuth,
    GoogleAuth,
    Identity,
    cookie,
    read_cookie,
)
from jarvis.webchat.chat import (
    ChatBusyError,
    ChatDrainingError,
    ChatElsewhereError,
    ChatStoppedError,
)
from jarvis.webchat.hardware import HARDWARE
from jarvis.webchat.images import (
    ALLOWED_MIMES,
    MAX_IMAGE_BYTES,
    MAX_IMAGES_PER_TURN,
    ImageBusyError,
    ImageRateError,
    ImageUploadError,
    image_id,
)
from jarvis.webchat.memories import Answer, forget_notes_reply, forget_reply, list_reply
from jarvis.webchat.pagefiles import ASSET_DIR, ASSETS, CSP, UI_BUILD
from jarvis.webchat.profile import SpotifyLink, change, preferences
from jarvis.webchat.run_control import Sender
from jarvis.webchat.run_meta import MAX_INPUT
from jarvis.webchat.runs import BUSY_ELSEWHERE, NO_RUN, RESTARTING
from jarvis.webchat.speech import (
    MAX_AUDIO_BYTES,
    MAX_DICTATIONS,
    SpeechBusyError,
    SpeechError,
    audio_format,
    clip_id,
)
from jarvis.webchat.steering import chat_effort_reply
from jarvis.webchat.store import MAX_CHATS, Chats, chat_id
from jarvis.webchat.terms import TERMS_VERSION, Consent
from jarvis.webchat.titles import rename_chat
from jarvis.webchat.workspaces import (
    MAX_EDIT_BYTES,
    WORKSPACE_BYTES,
    WorkspaceError,
    WorkspaceStaleError,
    WorkspaceTooLargeError,
    download_file,
    download_zip,
    list_dir,
    read_preview,
    rename_file,
    write_file,
)
from jarvis.webchat.writes import write_in_pieces

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

    from jarvis.webchat.auth import AuthStore, OAuthProvider
    from jarvis.webchat.chat import ChatService
    from jarvis.webchat.runs import Run, Subscription
    from jarvis.webchat.wake_models import WakeModel

LOG = logging.getLogger(__name__)
# Only the browser's own microphone, asked for by this page; nothing else it could reach.
PERMISSIONS = "microphone=(self), camera=(), geolocation=(), payment=(), usb=()"
SPOTIFY_COOKIE = "jarvis-spotify"
MAX_BODY = 64_000
MAX_EDIT_BODY = MAX_EDIT_BYTES * 2 + 4096


@dataclass(frozen=True, slots=True)
class Site:
    """What an HTTP connection can reach."""

    origin: str
    root: Path
    chat: ChatService
    auth: DiscordAuth | None = None
    loopback: str = ""
    spotify: SpotifyLink | None = None
    consent: Consent | None = None
    page: str = ""  # the origin that serves the page when it is hosted apart (Netlify), else ""
    google: GoogleAuth | None = None

    @property
    def auth_store(self) -> AuthStore | None:
        """The common allowlist and session store for hosted sign-in."""
        provider = self.auth or self.google
        return provider.store if provider else None

    def terms(self) -> Consent:
        """Return the consent records, beside the site's other state when none were given."""
        return self.consent or Consent(self.root / "consent.sqlite3")


def _assistant_name(root: Path) -> str:
    """Return the name the profile gave its assistant, or "" when its settings can't be read."""
    try:
        return str(preferences(root)["name"])
    except ConfigError, OSError:
        return ""


class Server(ThreadingHTTPServer):
    """Keep the application behind a loopback-only listener."""

    daemon_threads = True

    def __init__(self, port: int, site: Site, *, bind: bool = True) -> None:
        """Bind the site's local port with a bounded number of connections."""
        self.site = site
        self.alt_svc: str | None = None
        self._connections = threading.BoundedSemaphore(32 + MAX_DICTATIONS)
        super().__init__(("127.0.0.1", port), Handler, bind_and_activate=bind)
        if not bind:
            self.socket.close()

    @override
    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        """Set a timeout before reading incoming requests."""
        client, address = super().get_request()
        client.settimeout(10)
        return client, address

    @override
    def process_request(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: tuple[str, int]
    ) -> None:
        """Reserve a connection slot before creating a handler thread."""
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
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


class Handler(BaseHTTPRequestHandler):
    """Serve the site, its chat routes, and its newline-delimited reply streams."""

    protocol_version = "HTTP/1.1"
    BODY_DEADLINE_S = 10.0  # a JSON body arrives whole within this, however it is sent
    WRITE_TIMEOUT_S = 60.0  # generous write timeout so large/streamed responses never truncate
    UPLOAD_DEADLINE_S = 15.0  # a picture or recording body, plus its time at `MIN_UPLOAD_RATE`
    MIN_UPLOAD_RATE = 128 * 1024  # bytes a second: a slow phone line still sends 10 MB in time
    _chunked: bool = False
    _write_lock: threading.Lock | None = None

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

    def _send(self, status: int, kind: str, data: bytes) -> None:
        self._headers(status, kind, len(data))
        write_in_pieces(self.wfile, data)
        self.wfile.flush()

    def _json(self, data: object, status: int = HTTPStatus.OK) -> None:
        self._send(status, "application/json", json.dumps(data).encode())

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
            self._error(HTTPStatus.FORBIDDEN, "Use the configured site address.")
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

    def _identity(self) -> Identity | None:
        site = self._site
        store = site.auth_store
        if store is None:
            return Identity("", "Local")
        user = store.session(self._cookie(SESSION_COOKIE))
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

    def _login(self, auth: OAuthProvider | None, path: str, query: str) -> None:
        if auth is None:
            self._error(HTTPStatus.NOT_FOUND, "Page not found.")
            return
        auth = replace(auth, redirect_uri=self._origin() + auth.callback)
        if path != auth.callback:
            location, state = auth.begin()
            self._redirect(location, self._set_cookie(auth.flow_cookie, state, FLOW_AGE))
            return
        expired = self._set_cookie(auth.flow_cookie)
        signed_in = self._identity() is not None
        try:
            values = parse_qs(query, max_num_fields=8)
            (code,) = values.get("code", [])
            (state,) = values.get("state", [])
            session_key = self._session_key() if signed_in else ""
            user, linking = auth.finish(code, state, self._cookie(auth.flow_cookie), session_key)
        except ValueError, AuthError:
            retry = "/?link=failed" if signed_in else "/?access=retry"
            self._redirect(self._back(retry), expired)
            return
        if linking:
            result = "connected" if auth.store.link(session_key, user) else "failed"
            self._redirect(self._back(f"/?link={result}"), expired)
            return
        token = auth.store.grant(user)
        if token is None:
            self._redirect(self._back("/?access=denied"), expired)
        else:
            auth.store.close(self._cookie(SESSION_COOKIE))
            self._redirect(
                self._back("/"), expired, self._set_cookie(SESSION_COOKIE, token, SESSION_AGE)
            )

    @staticmethod
    def _profile(user: Identity) -> str:
        return user.profile

    @staticmethod
    def _subject(user: Identity | None) -> str | None:
        """Return an opaque per-principal token for the browser UI without exposing IDs or paths."""
        if user is None:
            return None
        return hashlib.sha256(f"web-ui:{user.profile}".encode()).hexdigest()[:16]

    def _session_key(self) -> str:
        """Hash the current session cookie so requests bind to this exact browser session."""
        token = self._cookie(SESSION_COOKIE)
        return hashlib.sha256(token.encode()).hexdigest() if token else ""

    def _consented(self, user: Identity) -> bool:
        return self._site.terms().accepted(self._profile(user))

    def _status(self) -> dict[str, object]:
        """Report, to anyone, whether Jarvis can answer now: no names, paths or profiles."""
        chat = self._site.chat
        status = chat.model_status()
        line = chat.line("")
        return {
            "online": True,
            "model": {"reachable": status.reachable, "state": status.state},
            "line": {key: line[key] for key in ("slots", "running", "waiting")},
            "speech": chat.speech is not None,
            "version": __version__,
            "ui_build": UI_BUILD,
        }

    def _diagnostics(self, profile: str) -> dict[str, object]:
        """Report what a tester may see of the service: no paths, keys or other profiles."""
        chat = self._site.chat
        status = chat.model.probe()
        disk = None
        if chat.sandbox is not None:
            used = chat.sandbox.workspaces.used(profile)
            disk = {"size": WORKSPACE_BYTES, "used": used}
        return {
            "version": __version__,
            "model": {
                "reachable": status.reachable,
                "state": status.state,
                "name": status.name,
                "context": status.context,
                "vision": chat.vision_enabled(),
                "latency_ms": status.latency_ms,
            },
            "line": chat.line(profile),
            "speech": chat.speech.ready() if chat.speech else {"transcribe": False, "speak": False},
            "workspace": disk,
            "recorded": {
                "transcripts": True,
                "speech": chat.speech is not None,
                "images": chat.vision_enabled(),
            },
            "hardware": HARDWARE.snapshot(),
            "terms": TERMS_VERSION,
        }

    def do_GET(self) -> None:
        """Fetch static files, the profile or a chat."""
        if not self._origin():
            self._error(HTTPStatus.MISDIRECTED_REQUEST, "Use the configured site address.")
            return
        url = urlsplit(self.path)
        if asset := ASSETS.get(url.path):
            name, mime = asset
            self._send(HTTPStatus.OK, mime, (ASSET_DIR / name).read_bytes())
        elif url.path in {"/auth/start", DiscordAuth.callback}:
            self._login(self._site.auth, url.path, url.query)
        elif url.path in {"/auth/google/start", GoogleAuth.callback}:
            self._login(self._site.google, url.path, url.query)
        elif url.path in {"/spotify/start", "/spotify/callback"}:
            self._spotify(url.path, url.query)
        elif url.path == "/api/status":
            self._json(self._status())
        elif url.path == "/api/listen":
            self._listen(request=url.query == "request=1")
        elif url.path in {
            "/api/me",
            "/api/chat",
            "/api/chats",
            "/api/profile",
            "/api/diagnostics",
            "/api/files",
            "/api/file",
            "/api/download",
            "/api/reply-image",
            "/api/memories",
            "/api/access",
            "/api/wake",
            "/api/wake/model",
            "/api/voice-preview",
        }:
            self._read_api(url.path, url.query)
        else:
            self._error(HTTPStatus.NOT_FOUND, "Page not found.")

    def _admitted(self) -> Identity | None:
        """Return the signed-in user who accepted the terms, answering for anyone else."""
        user = self._identity()
        if user is None:
            self._error(HTTPStatus.UNAUTHORIZED, "Sign in to Jarvis first.")
            return None
        if not self._consented(user):
            self._json(
                {"error": "Accept the terms of use first.", "terms": True}, HTTPStatus.FORBIDDEN
            )
            return None
        return user

    def _read_api(self, path: str, query: str) -> None:
        if path != "/api/me":
            if user := self._admitted():
                self._read_for(user, path, query)
            return
        user = self._identity()
        consented = bool(user and self._consented(user))
        payload: dict[str, object] = {
            "subject": self._subject(user),
            "name": user.name if user else None,
            "avatar": user.avatar if user else "",
            "owner": bool(user and user.owner),
            "local": self._site.auth_store is None,
            "login": {
                "discord": self._site.auth is not None,
                "google": self._site.google is not None,
            },
            "sandbox": self._site.chat.sandbox is not None,
            "speech": self._site.chat.speech is not None,
            "hands_free": bool(self._site.chat.speech and self._site.chat.speech.wake.paths()),
            "vision": self._site.chat.vision_enabled(),
            "terms": TERMS_VERSION,
            "consented": consented,
        }
        if user is not None and consented:
            payload["context_window"] = self._site.chat.model_status().context
            payload["file_rename"] = self._site.chat.sandbox is not None
            payload["file_edit"] = self._site.chat.sandbox is not None
            payload["spotify"] = self._site.spotify is not None
            if store := self._site.auth_store:
                payload["linked_signins"] = store.providers(user)
            if run := self._site.chat.run_of(self._profile(user)):
                payload["run"] = run.info()
        try:
            params = parse_qs(query, max_num_fields=4) if query else {}
        except ValueError:
            params = {}
        if params.get("init") == ["1"]:
            payload["status"] = self._status()
            if user is not None and consented:
                history = self._history(self._profile(user))
                payload["chats"] = run_control.chat_list(self._site.chat, history)
                payload["assistant"] = _assistant_name(history.file.parent)
                if key_list := params.get("chat"):
                    payload["active"] = self._load_chat(history, key_list[0])
        self._json(payload)

    def _load_chat(self, history: Chats, raw_key: str) -> dict[str, object] | None:
        return run_control.chat_detail(self._site.chat, history, raw_key)

    def _read_for(self, user: Identity, path: str, query: str) -> None:
        history = self._history(self._profile(user))
        simple: dict[str, Callable[[], None]] = {
            "/api/diagnostics": lambda: self._json(self._diagnostics(self._profile(user))),
            "/api/chats": lambda: self._json(run_control.chat_list(self._site.chat, history)),
            "/api/download": lambda: self._workspace_download(self._profile(user), query),
            "/api/reply-image": lambda: self._reply_image(history, query),
            "/api/memories": lambda: self._answer(list_reply(history.file.parent, query)),
            "/api/access": lambda: self._read_access(user),
            "/api/wake": lambda: self._json({"models": [m.about() for m in self._wake_models()]}),
            "/api/wake/model": lambda: self._wake_model(query),
            "/api/voice-preview": lambda: self._voice_preview(query),
        }
        if handler := simple.get(path):
            handler()
            return
        if path == "/api/profile":
            try:
                audio = self._site.chat.speech.cfg.audio if self._site.chat.speech else None
                profile = preferences(
                    history.file.parent,
                    bluetts=audio.bluetts if audio else None,
                    pockettts=audio.pockettts if audio else None,
                )
            except ConfigError:
                self._error(HTTPStatus.CONFLICT, "These profile settings could not be read.")
                return
            link = self._site.spotify
            self._json(
                {
                    **profile,
                    "spotify": link is not None,
                    "spotify_linked": bool(link and link.linked(history.file.parent)),
                }
            )
            return
        if path in {"/api/files", "/api/file"}:
            self._workspace_read(self._profile(user), path, query)
            return
        key = ""
        try:
            (key,) = parse_qs(query, max_num_fields=4).get("chat", [])
            found = self._load_chat(history, key)
        except ValueError:
            found = None
        if found is None:
            self._error(HTTPStatus.NOT_FOUND, "This chat could not be found.")
        else:
            self._json(found)

    def _wake_model(self, query: str) -> None:
        """Send one part of a wake word model, for the page to listen with."""
        try:
            values = parse_qs(query, max_num_fields=2)
            (sha256,), (number,) = values.get("id", []), values.get("part", [])
            part = int(number)
        except ValueError:
            sha256, part = "", 0
        for model in self._wake_models():
            if model.sha256 == sha256 and (data := model.part(part)):
                self._send(HTTPStatus.OK, "application/octet-stream", data)
                return
        self._error(HTTPStatus.NOT_FOUND, "This wake word could not be found.")

    def _wake_models(self) -> list[WakeModel]:
        speech = self._site.chat.speech
        return speech.wake.models() if speech is not None else []

    def _reply_image(self, history: Chats, query: str) -> None:
        try:
            (key,) = parse_qs(query, max_num_fields=4).get("id", [])
            picture = history.reply_image(image_id(key))
        except ValueError, TypeError:
            picture = None
        if picture is None or picture[0] not in {"image/png", "image/jpeg"}:
            self._error(HTTPStatus.NOT_FOUND, "This image could not be found.")
        else:
            self._send(HTTPStatus.OK, *picture)

    def _workspace_read(self, profile: str, path: str, query: str) -> None:
        sandbox = self._site.chat.sandbox
        if sandbox is None:
            self._error(HTTPStatus.NOT_FOUND, "Workspace files are unavailable here.")
            return
        try:
            params = parse_qs(query, max_num_fields=4) if query else {}
            (rel,) = params.get("path", [""])
        except ValueError:
            self._error(HTTPStatus.NOT_FOUND, "This path could not be read.")
            return
        try:
            mount = sandbox.workspaces.mount(profile)
        except WorkspaceError:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "This workspace is unavailable.")
            return
        try:
            data = list_dir(mount, rel) if path == "/api/files" else read_preview(mount, rel)
        except ValueError, OSError:
            self._error(HTTPStatus.NOT_FOUND, "This path could not be read.")
        else:
            if path == "/api/files":
                data["used"] = sandbox.workspaces.used(profile)
                data["size"] = WORKSPACE_BYTES
            self._json(data)

    def _workspace_rename(self, profile: str, body: dict[str, object]) -> None:
        chat = self._site.chat
        sandbox = chat.sandbox
        rel, name, revision = body.get("path"), body.get("name"), body.get("revision")
        if sandbox is None:
            self._error(HTTPStatus.NOT_FOUND, "Workspace files are unavailable here.")
            return
        if not isinstance(rel, str) or not isinstance(name, str) or not isinstance(revision, str):
            self._error(HTTPStatus.BAD_REQUEST, "Choose a file and enter its new name.")
            return
        try:
            with chat.workspace_change(profile):
                mount = sandbox.workspaces.mount(profile)
                path = rename_file(mount, rel, name, revision)
        except ChatBusyError:
            self._error(HTTPStatus.CONFLICT, "Wait for the current chat or file change to finish.")
        except WorkspaceError:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "This workspace is unavailable.")
        except WorkspaceStaleError:
            self._error(
                HTTPStatus.CONFLICT, "This file changed. Refresh its preview before renaming."
            )
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Use a valid visible filename in the same folder.")
        except FileExistsError:
            self._error(HTTPStatus.CONFLICT, "An entry with that name already exists.")
        except OSError:
            self._error(HTTPStatus.NOT_FOUND, "This file could not be renamed.")
        else:
            self._json({"path": path})

    def _workspace_save(self, profile: str, body: dict[str, object]) -> None:
        chat = self._site.chat
        sandbox = chat.sandbox
        rel, content, revision = body.get("path"), body.get("content"), body.get("revision")
        if sandbox is None:
            self._error(HTTPStatus.NOT_FOUND, "Workspace files are unavailable here.")
            return
        if (
            not isinstance(rel, str)
            or not isinstance(content, str)
            or not isinstance(revision, str)
        ):
            self._error(HTTPStatus.BAD_REQUEST, "Choose a file and provide text content to save.")
            return
        try:
            with chat.workspace_change(profile):
                mount = sandbox.workspaces.mount(profile)
                preview = write_file(mount, rel, content, revision)
        except ChatBusyError:
            self._error(HTTPStatus.CONFLICT, "Wait for the current chat or file change to finish.")
        except WorkspaceError:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "This workspace is unavailable.")
        except WorkspaceStaleError:
            self._error(
                HTTPStatus.CONFLICT, "This file changed. Refresh its preview before saving."
            )
        except WorkspaceTooLargeError:
            self._error(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "This file is too large to edit here (128 KB limit).",
            )
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Enter valid text without null bytes.")
        except OSError:
            self._error(HTTPStatus.NOT_FOUND, "This file could not be saved.")
        else:
            self._json(preview)

    def _workspace_download(self, profile: str, query: str) -> None:
        sandbox = self._site.chat.sandbox
        if sandbox is None:
            self._error(HTTPStatus.NOT_FOUND, "Workspace files are unavailable here.")
            return
        try:
            params = parse_qs(query, max_num_fields=4) if query else {}
            (rel,) = params.get("path", [""])
            (fmt,) = params.get("format", ["raw"])
        except ValueError:
            self._error(HTTPStatus.NOT_FOUND, "This path could not be downloaded.")
            return
        if fmt not in {"raw", "zip"}:
            self._error(HTTPStatus.BAD_REQUEST, "Unsupported download format.")
            return
        try:
            mount = sandbox.workspaces.mount(profile)
        except WorkspaceError:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "This workspace is unavailable.")
            return
        try:
            name, data = download_zip(mount, rel) if fmt == "zip" else download_file(mount, rel)
        except WorkspaceTooLargeError:
            self._error(
                HTTPStatus.CONTENT_TOO_LARGE,
                "This download is too large (limit is 50 MB or 1,000 files).",
            )
        except ValueError, OSError:
            self._error(HTTPStatus.NOT_FOUND, "This path could not be downloaded.")
        else:
            safe_name = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in name).strip(
                "._"
            ) or ("workspace.zip" if fmt == "zip" else "file")
            mime = "application/zip" if fmt == "zip" else "application/octet-stream"
            self._headers(
                HTTPStatus.OK,
                mime,
                len(data),
                extra=(("Content-Disposition", f'attachment; filename="{safe_name}"'),),
            )
            write_in_pieces(self.wfile, data)

    def _spotify(self, path: str, query: str) -> None:
        link = self._site.spotify
        user = self._identity()
        if link is None or user is None or not user.principal:
            self._error(HTTPStatus.UNAUTHORIZED, "Sign in to connect Spotify.")
            return
        if not self._consented(user):
            if path == "/spotify/callback":
                self._redirect(self._back("/"), self._set_cookie(SPOTIFY_COOKIE))
            else:
                self._json(
                    {"error": "Accept the terms of use first.", "terms": True},
                    HTTPStatus.FORBIDDEN,
                )
            return
        session = self._cookie(SESSION_COOKIE)
        callback = self._origin() + "/spotify/callback"
        root = self._history(user.profile).file.parent
        if path == "/spotify/start":
            location, state = link.begin(root, callback, session)
            self._redirect(location, self._set_cookie(SPOTIFY_COOKIE, state, FLOW_AGE))
            return
        expired = self._set_cookie(SPOTIFY_COOKIE)
        try:
            values = parse_qs(query, max_num_fields=8)
            (state,) = values.get("state", [])
            (code,) = values.get("code", [])
            link.finish(
                root,
                callback,
                session,
                browser=self._cookie(SPOTIFY_COOKIE),
                state=state,
                code=code,
            )
        except AuthError, SpotifyAuthError, OSError, ValueError:
            self._redirect(self._back("/?spotify=failed"), expired)
        else:
            self._redirect(self._back("/?spotify=connected"), expired)

    def _read_exact(self, length: int, *, deadline_s: float) -> bytes:
        """Read exactly `length` bytes within a wall-clock deadline, rejecting slow or short reads.

        A body that does not arrive whole within `deadline_s`, or a connection that ends first,
        raises as `_receive` says and closes the connection after the answer.
        """
        before = self.connection.gettimeout()
        try:
            return self._receive(length, time.monotonic() + deadline_s)
        except BaseException:
            self.close_connection = True  # the rest of the body is still on the connection
            raise
        finally:
            self.connection.settimeout(before)

    def _receive(self, length: int, end: float) -> bytes:
        """Read `length` bytes by single receives, each bounded by the time left until `end`.

        `read1` returns after one receive, so a body sent a byte at a time is checked against
        the deadline after every byte, not once per 64 KiB.

        Raises:
            TimeoutError: `end` passed first.
            ValueError: the connection ended first.
        """
        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError
            self.connection.settimeout(min(left, 5.0))
            chunk = self.rfile.read1(min(remaining, 65536))
            if not chunk:
                raise ValueError
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _image_upload(self) -> bytes:
        """Read one uploaded image body within size, MIME, and wall-clock limits.

        Raises:
            ValueError: unsupported MIME type, bad Content-Length, or truncated body.
        """
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) != 1
            or self.headers.get("Transfer-Encoding")
            or self.headers.get_content_type() not in ALLOWED_MIMES
            or not 0 < int(lengths[0]) <= MAX_IMAGE_BYTES
        ):
            raise ValueError
        length = int(lengths[0])
        return self._read_exact(length, deadline_s=self.upload_deadline(length))

    def _audio(self) -> bytes:
        """Read a recording the page sent as one WAV body.

        Raises:
            ValueError: the body is not one WAV of a size a recording can have.
        """
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) != 1
            or self.headers.get("Transfer-Encoding")
            or self.headers.get_content_type() != "audio/wav"
            or not 0 < int(lengths[0]) <= MAX_AUDIO_BYTES
        ):
            raise ValueError
        length = int(lengths[0])
        return self._read_exact(length, deadline_s=self.upload_deadline(length))

    def _body(self, *, max_bytes: int = MAX_BODY) -> dict[str, object]:
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) != 1
            or self.headers.get("Transfer-Encoding")
            or self.headers.get_content_type() != "application/json"
        ):
            raise ValueError
        length = int(lengths[0])
        if not 0 < length <= max_bytes:
            raise ValueError
        body = json.loads(self._read_exact(length, deadline_s=self.BODY_DEADLINE_S))
        if not isinstance(body, dict):
            raise TypeError
        return body

    def do_POST(self) -> None:
        """Accept only same-origin mutations."""
        site = self._site
        origin = self._origin()
        if not origin or (self.headers.get_all("Origin") != [origin] and not self._from_page()):
            self._error(HTTPStatus.FORBIDDEN, "Use the configured site address.")
            return
        if self.path == "/api/transcribe":
            self._transcribe()
            return
        if self.path == "/api/image":
            self._upload_image()
            return
        try:
            body = self._body(
                max_bytes=MAX_EDIT_BODY if self.path == "/api/files/save" else MAX_BODY
            )
        except ValueError, TypeError, TimeoutError:
            self._error(HTTPStatus.BAD_REQUEST, "Invalid request.")
            return
        if self.path == "/auth/logout" and (store := site.auth_store) is not None:
            user = self._identity()
            token = self._cookie(SESSION_COOKIE)
            if user is not None and token:
                profile, session = self._profile(user), hashlib.sha256(token.encode()).hexdigest()
                # The queue first: a run stopped before it could end and start one of its messages.
                site.chat.queues.drop_session(self._history(profile).file.parent, session)
                site.chat.stop_session(profile, session)
            store.close(token)
            self._headers(
                HTTPStatus.NO_CONTENT, "text/plain", 0, cookies=(self._set_cookie(SESSION_COOKIE),)
            )
            return
        if self.path == "/api/consent":
            self._consent(body)
        elif user := self._admitted():
            self._post_for(user, body)

    def _consent(self, body: dict[str, object]) -> None:
        user = self._identity()
        if user is None:
            self._error(HTTPStatus.UNAUTHORIZED, "Sign in to Jarvis first.")
            return
        try:
            self._site.terms().accept(self._profile(user), body.get("version"))
        except ValueError:
            self._error(HTTPStatus.CONFLICT, "The terms changed. Reload the page to read them.")
        else:
            self._json({})

    def _access_payload(self, store: AuthStore) -> dict[str, object]:
        return {
            "entries": store.list_access(),
            "providers": {
                "google": self._site.google is not None,
                "discord": self._site.auth is not None,
            },
        }

    def _owner_store(self, user: Identity) -> AuthStore | None:
        store = self._site.auth_store
        if store is None:
            self._error(HTTPStatus.NOT_FOUND, "Access management is unavailable in local preview.")
            return None
        if not user.owner:
            self._error(HTTPStatus.FORBIDDEN, "Only the owner can manage the whitelist.")
            return None
        return store

    def _read_access(self, user: Identity) -> None:
        if store := self._owner_store(user):
            self._json(self._access_payload(store))

    def _allow_access(self, user: Identity, body: dict[str, object]) -> None:
        store = self._owner_store(user)
        if store is None:
            return
        provider, account = body.get("provider"), body.get("account")
        if not isinstance(provider, str) or not isinstance(account, str):
            self._error(HTTPStatus.BAD_REQUEST, "Choose a provider and enter an account.")
            return
        try:
            entry_id, already_approved = store.approve_entry_with_status(provider, account)
        except ValueError:
            hint = (
                "Enter a valid Google email address."
                if provider == "google"
                else "Enter a numeric Discord user ID."
                if provider == "discord"
                else "Choose Google or Discord."
            )
            self._error(HTTPStatus.BAD_REQUEST, hint)
            return
        self._json(
            {
                "id": entry_id,
                "already_approved": already_approved,
                **self._access_payload(store),
            }
        )

    def _revoke_access(self, user: Identity, body: dict[str, object]) -> None:
        store = self._owner_store(user)
        if store is None:
            return
        provider = body.get("provider")
        target = body.get("id") if isinstance(body.get("id"), str) else body.get("account")
        if not isinstance(provider, str) or not isinstance(target, str):
            self._error(HTTPStatus.BAD_REQUEST, "Choose an account to revoke.")
            return
        try:
            profiles = store.revoke_entry(provider, target, caller_profile=self._profile(user))
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Enter a valid account to revoke.")
            return
        except LookupError as exc:
            self._error(HTTPStatus.NOT_FOUND, str(exc))
            return
        except PermissionError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        for affected in profiles:  # the queue first, as at sign-out
            self._site.chat.queues.clear(self._history(affected).file.parent)
            self._site.chat.stop_profile(affected)
        self._json(self._access_payload(store))

    def _link_signin(self, user: Identity, provider: object) -> None:
        session_key = self._session_key()
        auth: OAuthProvider | None = None
        if provider == "google":
            auth = self._site.google
        elif provider == "discord":
            auth = self._site.auth
        if not session_key or auth is None or user.provider == provider:
            self._error(HTTPStatus.BAD_REQUEST, "Choose another available sign-in method.")
            return
        auth = replace(auth, redirect_uri=self._origin() + auth.callback)
        location, state = auth.begin(session_key)
        data = json.dumps({"url": location}).encode()
        cookie = self._set_cookie(auth.flow_cookie, state, FLOW_AGE)
        self._headers(HTTPStatus.OK, "application/json", len(data), cookies=(cookie,))
        write_in_pieces(self.wfile, data)

    def _note_activity(self, user: Identity, kind: str) -> None:
        if store := self._site.auth_store:
            store.touch_activity(self._profile(user), kind)

    def _post_for(self, user: Identity, body: dict[str, object]) -> None:
        site = self._site
        profile = self._profile(user)
        simple: dict[str, Callable[[], None]] = {
            "/auth/link": lambda: self._link_signin(user, body.get("provider")),
            "/api/access/allow": lambda: self._allow_access(user, body),
            "/api/access/revoke": lambda: self._revoke_access(user, body),
            "/api/speak": lambda: self._speak(profile, body),
            "/api/run/follow": lambda: self._follow_run(profile, body),
            "/api/chats/rename": lambda: self._json(*rename_chat(self._history(profile), body)),
            "/api/chats/effort": lambda: self._json(
                *chat_effort_reply(self._history(profile), body)
            ),
            "/api/chats/delete": lambda: self._delete_chat(profile, body),
            "/api/chats/delete-many": lambda: self._delete_chats(profile, body),
            "/api/memories/forget": lambda: (
                self._note_activity(user, "Updated memory"),
                self._answer(forget_reply(self._history(profile).file.parent, body)),
            )[1],
            "/api/notes/forget": lambda: (
                self._note_activity(user, "Updated memory"),
                self._answer(forget_notes_reply(self._history(profile).file.parent, body)),
            )[1],
            "/api/files/rename": lambda: (
                self._note_activity(user, "Edited workspace"),
                self._workspace_rename(profile, body),
            )[1],
            "/api/files/save": lambda: (
                self._note_activity(user, "Edited workspace"),
                self._workspace_save(profile, body),
            )[1],
        }
        if handler := simple.get(self.path):
            handler()
            return
        if self.path == "/api/profile":
            try:
                audio = self._site.chat.speech.cfg.audio if self._site.chat.speech else None
                change(
                    self._history(profile).file.parent,
                    body,
                    bluetts=audio.bluetts if audio else None,
                    pockettts=audio.pockettts if audio else None,
                )
            except ValueError, ConfigError, OSError:
                self._error(HTTPStatus.BAD_REQUEST, "Use a valid personality and voice.")
            else:
                self._note_activity(user, "Updated settings")
                self._json({})
            return
        if self.path == "/spotify/disconnect" and site.spotify is not None and user.principal:
            site.chat.stop_profile(profile)
            site.spotify.disconnect(self._history(profile).file.parent)
            self._json({})
            return
        if self.path in run_control.ROUTES:
            if self.path in {"/api/steer", "/api/queue/add"}:
                self._note_activity(user, "Sent a message")
            asker = Sender(user.owner, self._session_key(), self._profile_alive(profile))
            self._json(
                *run_control.answer(site.chat, self._history(profile), self.path, body, asker)
            )
            return
        try:
            request = chat_id(body.get("request"))
        except ValueError, TypeError:
            self._error(HTTPStatus.BAD_REQUEST, "Invalid request.")
            return
        if self.path == "/api/send":
            self._note_activity(user, "Sent a message")
            self._reply(body, request, profile, web_owner=user.owner)
        else:
            self._error(HTTPStatus.NOT_FOUND, "Page not found.")

    def _parse_images(self, body: dict[str, object]) -> tuple[str, ...] | str:
        raw_images = body.get("images")
        if raw_images is None:
            return ()
        if not isinstance(raw_images, list) or len(raw_images) > MAX_IMAGES_PER_TURN:
            return f"Attach up to {MAX_IMAGES_PER_TURN} valid images."
        try:
            images = tuple(image_id(item) for item in raw_images)
        except ValueError, TypeError:
            return "Invalid image attachment."
        if images and not self._site.chat.vision_enabled():
            return "Image attachments are unavailable here."
        return images

    def _parse_reply(
        self, body: dict[str, object]
    ) -> tuple[str | None, str, str, tuple[str, ...], bool, bool, str] | str:
        """Validate `/api/send` fields, returning a tuple or a plain error message."""
        images = self._parse_images(body)
        if isinstance(images, str):
            return images
        words = body.get("message")
        if (
            not isinstance(words, str)
            or len(words) > MAX_INPUT
            or (not words.strip() and not images)
        ):
            return f"Enter a message of up to {MAX_INPUT:,} characters."
        speak, effort = body.get("speak", False), body.get("effort", "")
        audio = audio_format(body.get("audio", "wav"))
        if (
            not isinstance(speak, bool)
            or not isinstance(effort, str)
            or effort not in {"", *EFFORTS}
            or audio is None
        ):
            return "Invalid speech or effort option."
        try:
            key = body.get("chat")
            chat = None if key is None else chat_id(key)
            clip = "" if body.get("clip") is None else clip_id(body.get("clip"))
        except ValueError, TypeError:
            return "Invalid chat or recording."
        return chat, words.strip(), clip, images, speak, audio == "opus", str(effort)

    def _reply(
        self, body: dict[str, object], request: str, profile: str, *, web_owner: bool
    ) -> None:
        parsed = self._parse_reply(body)
        if isinstance(parsed, str):
            self._error(HTTPStatus.BAD_REQUEST, parsed)
            return
        chat, words, clip, images, speak, opus, effort = parsed
        self._headers(HTTPStatus.OK, "application/x-ndjson; charset=utf-8")
        followed: list[Subscription] = []  # from before the run starts: audio is never kept
        try:
            run = self._site.chat.start_run(
                self._history(profile),
                chat,
                words,
                request=request,
                session=self._session_key(),
                alive=self._profile_alive(profile),
                clip=clip,
                web_owner=web_owner,
                images=images,
                speak=speak,
                opus=opus,
                effort=effort,
                before_start=lambda started: followed.append(started.subscribe(0)),
            )
        except ChatElsewhereError as exc:
            self._finished("error", error=BUSY_ELSEWHERE, busy_chat=exc.chat)
        except ChatBusyError:
            self._finished(
                "error",
                error="You already have a request in line, or the line is full. Try again shortly.",
            )
        except ChatDrainingError:
            self._finished("error", error=RESTARTING)
        except ChatStoppedError:  # Stop came first, over a slow link: nothing runs
            self._finished("stopped")
        except sqlite3.Error:
            LOG.error("Could not read or update a chat database.")  # ruff: ignore[logging-error-instead-of-exception] - paths are private
            self._finished("error", error="Could not save this reply. Try again.")
        else:
            self._pump(followed[0] if followed else run.subscribe(0), profile)

    def _follow_run(self, profile: str, body: dict[str, object]) -> None:
        """Stream the profile's running request in a chat again, from the event after `after`."""
        after = body.get("after", 0)
        try:
            chat = chat_id(body.get("chat"))
        except ValueError, TypeError:
            chat = ""
        if not chat or type(after) is not int or after < 0:
            self._error(HTTPStatus.BAD_REQUEST, "Invalid request.")
            return
        self._headers(HTTPStatus.OK, "application/x-ndjson; charset=utf-8")
        run = run_control.await_run(self._site.chat, self._history(profile), chat)
        if run is None:
            self._finished("error", error=NO_RUN)
            return
        self._pump(run.subscribe(after), profile, announce=True)

    def _profile_alive(self, profile: str) -> Callable[[], bool] | None:
        """Return the check a run makes that its profile may still use the service."""
        store = self._site.auth_store
        return None if store is None else lambda: store.approved(profile)

    def _pump(self, sub: Subscription, profile: str, *, announce: bool = False) -> None:
        """Send a page the events `sub` follows until its run is over or the page's session ends.

        A page that goes away ends only its own stream: the run goes on (`/api/run/follow`).
        """
        lines = sub.stream()
        try:
            self._relay(sub.run, lines, profile, announce=announce)
        except OSError:
            return  # the page went away; the run goes on without it
        finally:
            lines.close()
            self._end_stream()

    def _relay(
        self, run: Run, lines: Iterable[bytes | None], profile: str, *, announce: bool
    ) -> None:
        authenticated = self._site.auth_store is not None
        checked = time.monotonic()
        if announce:
            self._event(
                "run",
                chat=run.chat,
                title=run.title,
                started_at=run.started_at,
                request=run.request,
                message=run.words,
            )
        for line in lines:
            if line is None:
                self._event("ping")
            else:
                self._line(line)
            now = time.monotonic()
            if authenticated and now >= checked + 1.0:
                checked = now
                user = self._identity()
                if user is None or user.profile != profile:
                    return

    def _finished(self, kind: str, /, **values: object) -> None:
        """Send one last event and end the stream."""
        with contextlib.suppress(OSError):
            self._event(kind, **values)
        self._end_stream()

    def _end_stream(self) -> None:
        if self._chunked:
            self._chunked = False
            with self._write_lock or contextlib.nullcontext(), contextlib.suppress(OSError):
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

    def _transcribe(self) -> None:
        """Turn a page recording into words for the message box, keeping the recording."""
        speech = self._site.chat.speech
        user = self._admitted()
        if user is None:
            return
        if speech is None:
            self._error(HTTPStatus.NOT_FOUND, "Speech is not available here.")
            return
        try:
            data = self._audio()
            words, clip = speech.hear(self._history(self._profile(user)).file.parent, data)
        except TimeoutError:
            self._error(HTTPStatus.REQUEST_TIMEOUT, "The recording took too long to arrive.")
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Record between half a second and five minutes.")
        except OSError as exc:  # the disk, or the connection: the error names no path
            LOG.warning("A web recording could not be received or kept (%s).", type(exc).__name__)
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "Jarvis couldn't keep that recording.")
        except SpeechBusyError:
            self._error(
                HTTPStatus.TOO_MANY_REQUESTS,
                "Wait for your previous recording to finish transcribing.",
            )
        except SpeechError:
            self._error(HTTPStatus.UNPROCESSABLE_ENTITY, "Jarvis couldn't make out that recording.")
        else:
            self._json({"text": words, "clip": clip})

    def _listen(self, *, request: bool) -> None:
        """Turn a person's speech into words while they say it, over a WebSocket.

        A WebSocket is not held to CORS: the origin is checked here, before the session.
        """
        speech = self._site.chat.speech
        if not self._from_page() and self.headers.get_all("Origin") != [self._origin()]:
            self._error(HTTPStatus.FORBIDDEN, "Use the configured site address.")
        elif (user := self._admitted()) and speech is None:
            self._error(HTTPStatus.NOT_FOUND, "Speech is not available here.")
        elif user and speech is not None:
            profile = self._profile(user)
            root = self._history(profile).file.parent

            def alive() -> bool:
                now = self._identity()
                return now is not None and self._profile(now) == profile

            self.close_connection = True
            listener = listen.Listener(speech, root, alive, request=request)
            if refused := listen.serve(self.connection, self.headers, listener):
                self._error(*refused)

    def _delete_chat(self, profile: str, body: dict[str, object]) -> None:
        """Remove one of the profile's chats from its list while none of its requests runs."""
        try:
            key = chat_id(body.get("chat"))
        except ValueError, TypeError:
            self._error(HTTPStatus.BAD_REQUEST, "Invalid chat.")
            return
        if self._site.chat.holds(profile):
            self._error(HTTPStatus.CONFLICT, "Wait for the reply to finish first.")
            return
        try:
            deleted = self._history(profile).delete(key)
        except sqlite3.Error:
            LOG.error("Could not update a chat database.")  # ruff: ignore[logging-error-instead-of-exception] - paths are private
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "Jarvis couldn't delete that chat.")
            return
        dropped = self._site.chat.queues.drop(self._history(profile).file.parent, key)
        if not (deleted or dropped):  # a chat that only held a queue is gone with it
            self._error(HTTPStatus.NOT_FOUND, "This chat could not be found.")
            return
        self._json({})

    def _delete_chats(self, profile: str, body: dict[str, object]) -> None:
        """Remove several of the profile's chats at once while none of its requests runs."""
        raw = body.get("chats")
        try:
            keys = [chat_id(item) for item in raw] if isinstance(raw, list) else []
        except ValueError, TypeError:
            keys = []
        if not 0 < len(keys) <= MAX_CHATS:
            self._error(HTTPStatus.BAD_REQUEST, "Choose the chats to delete.")
            return
        if self._site.chat.holds(profile):
            self._error(HTTPStatus.CONFLICT, "Wait for the reply to finish first.")
            return
        try:
            deleted = self._history(profile).delete_many(keys)
        except sqlite3.Error:
            LOG.error("Could not update a chat database.")  # ruff: ignore[logging-error-instead-of-exception] - paths are private
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "Jarvis couldn't delete those chats.")
            return
        for key in keys:  # a chat that only held a queue is gone with it
            if self._site.chat.queues.drop(self._history(profile).file.parent, key):
                deleted = [*deleted, key] if key not in deleted else deleted
        self._json({"deleted": deleted})

    def _answer(self, answer: Answer) -> None:
        """Send what a profile's memory request gave (`memories.Answer`)."""
        if answer.error:
            self._error(answer.status, answer.error)
        else:
            self._json(answer.data)

    def _upload_image(self) -> None:
        """Validate, re-encode, and hold one uploaded image until its message is sent."""
        user = self._admitted()
        if user is None:
            return
        if not self._site.chat.vision_enabled():
            self._error(HTTPStatus.NOT_FOUND, "Image uploads are unavailable here.")
            return
        profile = self._profile(user)
        images = self._site.chat.images
        failure: tuple[HTTPStatus, str] | None = None
        result: dict[str, object] = {}
        try:
            with images.admit(profile):
                raw = self._image_upload()
                result = images.store_pending(self._history(profile).file.parent, raw)
        except TimeoutError:
            failure = (
                HTTPStatus.REQUEST_TIMEOUT,
                "The image took too long to arrive. Try a smaller one.",
            )
        except ValueError:
            self.close_connection = True
            failure = HTTPStatus.BAD_REQUEST, "Upload a PNG, JPEG, WebP, GIF or BMP up to 10 MB."
        except ImageBusyError:
            self.close_connection = True
            failure = HTTPStatus.TOO_MANY_REQUESTS, "Wait for your current upload to finish."
        except ImageRateError:
            self.close_connection = True
            failure = (
                HTTPStatus.TOO_MANY_REQUESTS,
                "That's a lot of images at once. Try again in a few minutes.",
            )
        except ImageUploadError as exc:
            failure = HTTPStatus.UNPROCESSABLE_ENTITY, str(exc)
        except OSError as exc:  # the disk, or the connection: the error names no path
            LOG.warning("A web image could not be received or kept (%s).", type(exc).__name__)
            failure = (
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Jarvis couldn't keep that image. Try again.",
            )
        if failure is None:
            self._json(result)
        else:
            self._error(*failure)

    def _voice_preview(self, query: str) -> None:
        """Send a short WAV preview for a voice in the catalogue."""
        speech = self._site.chat.speech
        if speech is None:
            self._error(HTTPStatus.NOT_FOUND, "Speech is unavailable.")
            return
        try:
            (voice_id,) = parse_qs(query, max_num_fields=4).get("voice", [])
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Choose a voice to preview.")
            return
        try:
            wav = speech.preview_voice(voice_id)
        except SpeechError:
            self._error(HTTPStatus.NOT_FOUND, "This voice could not be previewed.")
            return
        self._send(HTTPStatus.OK, "audio/wav", wav)

    def _speak(self, profile: str, body: dict[str, object]) -> None:
        """Send one saved reply of a chat, spoken in the profile's voice."""
        speech = self._site.chat.speech
        history = self._history(profile)
        turn = body.get("turn")
        key = ""
        try:
            key = chat_id(body.get("chat"))
            found = history.get(key)
        except ValueError, TypeError:
            found = None
        replies = [m["content"] for m in found[1] if m["role"] == "assistant"] if found else []
        if (
            speech is None
            or not isinstance(turn, int)
            or isinstance(turn, bool)
            or not 0 <= turn < len(replies)
        ):
            self._error(HTTPStatus.NOT_FOUND, "This reply could not be found.")
            return
        if body.get("stream") is True:
            if (wanted := audio_format(body.get("audio", "wav"))) is None:
                self._error(HTTPStatus.BAD_REQUEST, "Invalid audio format.")
                return
            root, session, opus = history.file.parent, history.session(key), wanted == "opus"
            self._speak_pieces(speech.reply_audio(root, session, replies[turn], opus=opus))
            return
        try:
            audio = speech.say(history.file.parent, history.session(key), replies[turn])
        except SpeechBusyError:
            self._error(
                HTTPStatus.TOO_MANY_REQUESTS,
                "Wait for your previous reply audio to finish loading.",
            )
            return
        except SpeechError:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "Jarvis couldn't speak this reply.")
            return
        self._send(HTTPStatus.OK, "audio/wav", audio)

    def _speak_pieces(self, events: Iterator[dict[str, object]]) -> None:
        """Stream a saved reply's speech as it is ready (`Speech.reply_audio`), then `done`."""
        self._headers(HTTPStatus.OK, "application/x-ndjson; charset=utf-8")
        try:
            for event in events:
                self._event("audio", **event)
            self._event("done")
        except SpeechBusyError:
            self._event("error", error="Wait for your previous reply audio to finish loading.")
        except SpeechError:
            self._event("error", error="Jarvis couldn't speak this reply.")
        except OSError:  # the page went away: what was spoken is kept for the next play
            return
        finally:
            if self._chunked:
                self._chunked = False
                with self._write_lock or contextlib.nullcontext(), contextlib.suppress(OSError):
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()

    def _event(self, kind: str, /, **values: object) -> None:
        self._line(json.dumps({"type": kind, **values}).encode() + b"\n")

    def _line(self, payload: bytes) -> None:
        """Write one event line, framed as the response is."""
        frame = f"{len(payload):x}\r\n".encode() + payload + b"\r\n" if self._chunked else payload
        with self._write_lock or contextlib.nullcontext():
            self.wfile.write(frame)
            self.wfile.flush()
