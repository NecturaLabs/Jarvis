"""Loopback HTTP service for Jarvis Chat."""

import contextlib
import hashlib
import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from typing import TYPE_CHECKING, override
from urllib.parse import parse_qs, urlsplit

from jarvis import __version__
from jarvis.config import ConfigError, TestersConfig
from jarvis_host.spotify.auth import SpotifyAuthError
from jarvis_host.webchat import (
    accounts,
    admin,
    artifact_api,
    compact,
    gateway,
    gateway_socket,
    gateway_spotify,
    gateway_voice,
    gateway_workspace,
    listen,
    run_control,
    site_api,
    site_relay,
    wake_listen,
    workspace_api,
)
from jarvis_host.webchat.artifact_store import VIEWER_AGE, VIEWER_COOKIE, ArtifactStore
from jarvis_host.webchat.auth import (
    FLOW_AGE,
    SESSION_AGE,
    SESSION_COOKIE,
    VIEWER_FLOW_PREFIX,
    AuthError,
    DiscordAuth,
    GoogleAuth,
    Identity,
)
from jarvis_host.webchat.chat import (
    ChatBusyError,
    ChatDrainingError,
    ChatElsewhereError,
    ChatStoppedError,
)
from jarvis_host.webchat.device_api import (
    CLI_ROUTES,
    PAGE_ROUTES,
    CliCall,
    Standing,
    cli_reply,
    devices_payload,
    page_reply,
)
from jarvis_host.webchat.devices import DeviceStore
from jarvis_host.webchat.gateway_research import ResearchGateway
from jarvis_host.webchat.hardware import HARDWARE
from jarvis_host.webchat.http_base import HttpHandler
from jarvis_host.webchat.images import (
    ALLOWED_MIMES,
    MAX_IMAGE_BYTES,
    ImageBusyError,
    ImageRateError,
    ImageUploadError,
    image_id,
)
from jarvis_host.webchat.memories import Answer, forget_notes_reply, forget_reply, list_reply
from jarvis_host.webchat.pagefiles import ASSET_DIR, ASSETS, UI_BUILD
from jarvis_host.webchat.profile import SpotifyLink, change, preferences
from jarvis_host.webchat.run_control import Sender
from jarvis_host.webchat.runs import BUSY_ELSEWHERE, RESTARTING
from jarvis_host.webchat.site_store import SiteStore
from jarvis_host.webchat.speech import (
    MAX_AUDIO_BYTES,
    MAX_DICTATIONS,
    MAX_WAKE_SESSIONS,
    VAD_SETTINGS,
    SpeechBusyError,
    SpeechError,
    audio_format,
)
from jarvis_host.webchat.steering import chat_effort_reply
from jarvis_host.webchat.store import Chats, chat_id
from jarvis_host.webchat.terms import TERMS_VERSION, Consent
from jarvis_host.webchat.titles import rename_chat
from jarvis_host.webchat.usage import UsageStore
from jarvis_host.webchat.workspaces import (
    MAX_EDIT_BYTES,
    WORKSPACE_BYTES,
)
from jarvis_host.webchat.writes import write_in_pieces

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

    from jarvis_host.webchat.auth import AuthStore, OAuthProvider
    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.runs import Run, Subscription

LOG = logging.getLogger(__name__)
SPOTIFY_COOKIE = "jarvis-spotify"
MAX_BODY = 64_000
MAX_EDIT_BODY = MAX_EDIT_BYTES * 2 + 4096
# Base64 of a 16 MiB document plus a bounded path and JSON envelope.
MAX_DOCUMENT_BODY = 4 * ((16 * 1024 * 1024 + 2) // 3) + 4096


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
    devices: DeviceStore | None = None  # computers signed in to the gateway, ADR 0061
    usage: UsageStore | None = None  # each account's use of its tier's limits, ADR 0061
    artifacts: ArtifactStore | None = None  # artifact sharing & view-only sessions, ADR 0061
    sites: SiteStore | None = None  # hosted workspace sites, ADR 0061
    testers: TestersConfig = field(default_factory=TestersConfig)
    research: ResearchGateway = field(default_factory=ResearchGateway)

    @property
    def auth_store(self) -> AuthStore | None:
        """The common allowlist and session store for hosted sign-in."""
        provider = self.auth or self.google
        return provider.store if provider else None

    def terms(self) -> Consent:
        """Return the consent records, beside the site's other state when none were given."""
        return self.consent or Consent(self.root / "consent.sqlite3")

    def computers(self) -> DeviceStore:
        """Return the signed-in computers, beside the site's other state when none were given."""
        return self.devices or DeviceStore(self.root / "devices.sqlite3")

    def usage_store(self) -> UsageStore:
        """Return each account's use, beside the site's other state when none was given."""
        store = self.auth_store
        owner = store.is_owner if store is not None else lambda _profile: True  # local preview
        return self.usage or UsageStore(self.root / "usage.sqlite3", self.testers, owner)

    def artifact_store(self) -> ArtifactStore:
        """Return artifact sharing and view-only sessions beside the site's other state."""
        return self.artifacts or ArtifactStore(self.root / "artifacts.sqlite3")

    def site_store(self) -> SiteStore:
        """Return the shared hosting store."""
        return self.sites or SiteStore(self.root / "sites.sqlite3")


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
        site.chat.queue_refusal = lambda p, k, o: run_control.queue_refusal(self.site, p, k, o)
        site.chat.hosting = site_relay.SiteRelay(lambda: self.site)
        self.alt_svc: str | None = None
        self._connections = threading.BoundedSemaphore(
            32 + gateway_socket.MAX_SOCKETS + MAX_DICTATIONS + MAX_WAKE_SESSIONS
        )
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


class Handler(HttpHandler):
    """Serve the site, its chat routes, and its newline-delimited reply streams."""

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
            outcome = auth.finish_flow(code, state, self._cookie(auth.flow_cookie), session_key)
        except ValueError, AuthError:
            retry = "/?link=failed" if signed_in else "/?access=retry"
            self._redirect(self._back(retry), expired)
            return
        if outcome.viewer_artifact:
            store = self._site.artifact_store()
            store.close_viewer(self._cookie(VIEWER_COOKIE))
            vt = artifact_api.grant_viewer_for(store, outcome.user)
            self._redirect(
                f"/a/{outcome.viewer_artifact}",
                expired,
                self._set_cookie(VIEWER_COOKIE, vt, VIEWER_AGE),
            )
            return
        user = outcome.user
        if outcome.linking:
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

    _READ_API_ROUTES = frozenset(
        {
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
            "/api/vad/model",
            "/api/voice-preview",
            "/api/devices",
        }
        | accounts.READS
        | artifact_api.OWNER_READS
        | site_api.OWNER_READS
    )

    def do_GET(self) -> None:  # ruff: ignore[non-lowercase-function-name] - BaseHTTPRequestHandler dispatch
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
        elif url.path in {"/spotify/start", "/spotify/callback", gateway_spotify.CLI_START_ROUTE}:
            self._spotify(url.path, url.query)
        elif url.path == gateway_socket.ROUTE:
            self._gateway_socket(url.query)
        elif url.path in (
            gateway.GATEWAY_ROUTES
            | gateway_workspace.GET_ROUTES
            | gateway_spotify.GET_ROUTES
            | gateway_voice.GET_ROUTES
            | gateway_voice.WS_ROUTES
        ):
            self._gateway_get(url.path, url.query)
        elif url.path in self._READ_API_ROUTES:
            self._read_api(url.path, url.query)
        elif not self._dispatch_other_get(url.path, url.query):
            self._error(HTTPStatus.NOT_FOUND, "Page not found.")

    def _dispatch_other_get(self, path: str, query: str) -> bool:
        if path == "/api/status":
            self._json(self._status())
            return True
        if path == "/api/listen":
            self._listen(request=query == "request=1")
            return True
        if path == "/api/wake-listen":
            self._wake_listen()
            return True
        return self._dispatch_public_get(path, query)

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
            "hands_free": bool(self._site.chat.speech and self._site.chat.speech.wake_available()),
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
                payload.update(
                    self._initial_workspace(
                        user, params.get("chat", []), paged=params.get("paged") == ["1"]
                    )
                )
        self._json(payload)

    def _initial_workspace(
        self, user: Identity, keys: list[str], *, paged: bool = False
    ) -> dict[str, object]:
        profile = self._profile(user)
        history = self._history(profile)
        data: dict[str, object] = {
            "chats": run_control.chat_list(self._site.chat, history),
            "assistant": _assistant_name(history.file.parent),
        }
        if self._site.auth_store is not None:
            data["usage"] = self._site.usage_store().usage(profile).entry()
        if keys:
            data["active"] = run_control.chat_detail(self._site.chat, history, keys[0], paged=paged)
        return data

    def _read_for(self, user: Identity, path: str, query: str) -> None:
        account = self._profile(user)
        if path == "/api/usage" and query == "status=1":
            extra: dict[str, object] = {"status": self._status(), "subject": self._subject(user)}
            self._json(*accounts.usage_page(self._site.usage_store(), account, extra))
            return
        if path in accounts.READS:
            self._json(*accounts.read(self._site, user, account, path))
            return
        history = self._history(account)
        simple: dict[str, Callable[[], None]] = {
            "/api/diagnostics": lambda: self._json(self._diagnostics(account)),
            "/api/chats": lambda: self._json(run_control.chat_list(self._site.chat, history)),
            "/api/download": lambda: self._workspace(
                workspace_api.download(
                    self._site.chat,
                    account,
                    query,
                    meter=workspace_api.Meter(self._site.usage_store()),
                )
            ),
            "/api/reply-image": lambda: self._reply_image(history, query),
            "/api/memories": lambda: self._answer(list_reply(history.file.parent, query)),
            "/api/access": lambda: self._json(
                *admin.read_access(self._site.auth_store, user, self._providers())
            ),
            "/api/wake": lambda: self._json(self._wake_info()),
            "/api/vad/model": self._vad_model,
            "/api/devices": lambda: self._json(devices_payload(self._site.computers(), account)),
            "/api/voice-preview": lambda: self._voice_preview(query),
        }
        simple.update(
            dict.fromkeys(
                artifact_api.OWNER_READS,
                lambda: self._workspace(artifact_api.owner_read(self._site, account, path, query)),
            )
        )
        simple.update(
            dict.fromkeys(
                site_api.OWNER_READS,
                lambda: self._workspace(site_api.owner_read(self._site, account, path)),
            )
        )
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
            meter = workspace_api.Meter(self._site.usage_store())
            self._workspace(workspace_api.files(self._site.chat, account, path, query, meter=meter))
            return
        try:
            found = run_control.chat_response(
                self._site.chat, history, parse_qs(query, max_num_fields=4)
            )
        except ValueError:
            found = None
        if found is None:
            self._error(HTTPStatus.NOT_FOUND, "This chat could not be found.")
        else:
            self._json(found)

    def _wake_info(self) -> dict[str, object]:
        speech = self._site.chat.speech
        if speech is None:
            return {"available": False, "phrases": [], "vad": dict(VAD_SETTINGS)}
        return speech.wake_info()

    def _vad_model(self) -> None:
        """Serve ONLY the public MIT Silero VAD model (never private wake word weights)."""
        speech = self._site.chat.speech
        loaded = speech.vad_model_bytes() if speech is not None else None
        if loaded is None:
            self._error(HTTPStatus.NOT_FOUND, "Silero VAD model is not available here.")
            return
        raw, digest = loaded
        self._headers(
            HTTPStatus.OK,
            "application/octet-stream",
            len(raw),
            extra=(("ETag", f'"{digest}"'), ("X-Content-SHA256", digest)),
        )
        write_in_pieces(self.wfile, raw)
        self.wfile.flush()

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

    def _start_cli_spotify(self, link: SpotifyLink, query: str, callback: str) -> None:
        try:
            values = parse_qs(query, max_num_fields=4)
            (ticket,) = values.get("ticket", [])
        except ValueError:
            ticket = ""
        started = gateway_spotify.start_cli_oauth(link, ticket, callback)
        if started is None:
            self._error(
                HTTPStatus.BAD_REQUEST,
                "This Spotify connect link has expired. Run `jarvis spotify login` again.",
            )
            return
        location, state = started
        self._redirect(location, self._set_cookie(SPOTIFY_COOKIE, state, FLOW_AGE))

    def _finish_cli_spotify(self, link: SpotifyLink, query: str, callback: str) -> bool:
        expired = self._set_cookie(SPOTIFY_COOKIE)
        try:
            values = parse_qs(query, max_num_fields=8)
            (state,) = values.get("state", [])
            (code,) = values.get("code", [])
        except ValueError:
            state, code = "", ""
        try:
            cli_done = gateway_spotify.finish_cli_oauth(
                link,
                self._site.root,
                callback=callback,
                browser_state=self._cookie(SPOTIFY_COOKIE),
                state=state,
                code=code,
            )
        except AuthError, SpotifyAuthError, OSError, ValueError:
            body = (
                b"<!doctype html><meta charset=utf-8><title>Jarvis Spotify</title>"
                b"<p>Spotify connection failed. Run "
                b"<code>jarvis spotify login</code> again.</p>"
            )
            self._headers(
                HTTPStatus.BAD_REQUEST,
                "text/html; charset=utf-8",
                len(body),
                cookies=(expired,),
            )
            write_in_pieces(self.wfile, body)
            self.wfile.flush()
            return True
        if cli_done:
            body = (
                b"<!doctype html><meta charset=utf-8><title>Jarvis Spotify</title>"
                b"<p>Spotify connected. You can close this tab and return to Jarvis CLI.</p>"
            )
            self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body), cookies=(expired,))
            write_in_pieces(self.wfile, body)
            self.wfile.flush()
            return True
        return False

    def _spotify(self, path: str, query: str) -> None:
        link = self._site.spotify
        if link is None:
            self._error(HTTPStatus.UNAUTHORIZED, "Sign in to connect Spotify.")
            return
        callback = self._origin() + "/spotify/callback"
        if path == gateway_spotify.CLI_START_ROUTE:
            self._start_cli_spotify(link, query, callback)
            return
        if path == "/spotify/callback" and self._finish_cli_spotify(link, query, callback):
            return
        user = self._identity()
        if user is None or not user.principal:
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

    def do_POST(self) -> None:  # ruff: ignore[non-lowercase-function-name] - BaseHTTPRequestHandler dispatch
        """Accept only same-origin mutations, and the CLI's own sign-in and model calls."""
        site = self._site
        origin = self._origin()
        if origin and self._post_cli():
            return
        if not origin or (self.headers.get_all("Origin") != [origin] and not self._from_page()):
            self._error(HTTPStatus.FORBIDDEN, "Use the configured site address.")
            return
        if self._post_special():
            return
        try:
            body = self._body(
                max_bytes=MAX_EDIT_BODY
                if self.path
                in {
                    "/api/files/save",
                    "/api/artifacts/create",
                    "/api/artifacts/save",
                }
                else MAX_BODY
            )
        except ValueError, TypeError, TimeoutError:
            self._error(HTTPStatus.BAD_REQUEST, "Invalid request.")
            return
        if self.path == "/auth/logout" and (store := site.auth_store) is not None:
            self._logout(store)
        elif self.path == "/api/consent":
            self._consent(body)
        elif user := self._admitted():
            self._post_for(user, body)

    def _post_special(self) -> bool:
        """Handle non-JSON POST routes (viewer logout, audio, images); return whether handled."""
        if urlsplit(self.path).path == "/artifact-auth/logout":
            self._viewer_logout()
        elif self.path == "/api/transcribe":
            self._transcribe()
        elif self.path == "/api/files/create":
            if user := self._admitted():
                try:
                    body = self._body(max_bytes=MAX_DOCUMENT_BODY)
                except ValueError, TypeError, TimeoutError:
                    self._error(HTTPStatus.BAD_REQUEST, "Invalid workspace upload.")
                else:
                    self._post_for(user, body)
        elif self.path == "/api/image":
            self._upload_image()
        else:
            return False
        return True

    def _logout(self, store: AuthStore) -> None:
        user = self._identity()
        token = self._cookie(SESSION_COOKIE)
        if user is not None and token:
            profile, session = self._profile(user), hashlib.sha256(token.encode()).hexdigest()
            self._site.chat.queues.drop_session(self._history(profile).file.parent, session)
            self._site.chat.stop_session(profile, session)
        store.close(token)
        self._headers(
            HTTPStatus.NO_CONTENT, "text/plain", 0, cookies=(self._set_cookie(SESSION_COOKIE),)
        )

    def standing(self, profile: str) -> Standing:
        """Say whether an account may use the gateway now (ADR 0061)."""
        return gateway_workspace.account_standing(self._site, profile)

    def _dispatch_public_get(self, path: str, query: str) -> bool:
        if path in {"/artifact-auth/google/start", "/artifact-auth/discord/start"}:
            self._viewer_login(path, query)
            return True
        site_reply = site_api.public_get(self._site, path, web_user=self._identity())
        if site_reply is not None:
            self._send_public_artifact(site_reply)
            return True
        reply = artifact_api.public_get(
            self._site,
            path,
            query,
            web_user=self._identity(),
            viewer_cookie=self._cookie(VIEWER_COOKIE),
        )
        if reply is None:
            return False
        self._send_public_artifact(reply)
        return True

    def _send_public_artifact(self, reply: artifact_api.ViewReply | workspace_api.Answer) -> None:
        if isinstance(reply, workspace_api.Answer):
            self._workspace(reply)
            return
        self._headers(reply.status, reply.mime, len(reply.data), extra=reply.extra)
        write_in_pieces(self.wfile, reply.data)
        self.wfile.flush()

    def _viewer_login(self, path: str, query: str) -> None:
        auth: OAuthProvider | None = self._site.google if "google" in path else self._site.auth
        artifact_id = artifact_api.valid_viewer_artifact(self._site.artifact_store(), query)
        if auth is None or not artifact_id:
            self._error(HTTPStatus.NOT_FOUND, "Page not found.")
            return
        auth = replace(auth, redirect_uri=self._origin() + auth.callback)
        location, state = auth.begin(VIEWER_FLOW_PREFIX + artifact_id)
        self._redirect(location, self._set_cookie(auth.flow_cookie, state, FLOW_AGE))

    def _viewer_logout(self) -> None:
        store = self._site.artifact_store()
        store.close_viewer(self._cookie(VIEWER_COOKIE))
        artifact_id = artifact_api.valid_viewer_artifact(store, urlsplit(self.path).query)
        self._redirect(f"/a/{artifact_id}" if artifact_id else "/", self._set_cookie(VIEWER_COOKIE))

    def _gateway(self) -> None:
        """Answer a signed-in computer's model call: an access token, never a cookie (ADR 0061)."""
        self.close_connection = True
        site = self._site
        exchange = gateway.Exchange(
            self.command, self.path, self.headers, self.rfile, self.connection
        )
        gateway.Gateway(
            site.computers(), site.usage_store(), site.chat, site.testers, research=site.research
        ).serve(exchange, self.standing)

    def _gateway_socket(self, query: str) -> None:
        self.close_connection = True
        site = self._site
        model = gateway.Gateway(site.computers(), site.usage_store(), site.chat, site.testers)
        if refused := gateway_socket.serve(
            self.connection, self.headers, query, model, self.standing
        ):
            status, body, extra = refused
            self._workspace(workspace_api.Answer(status, body=body, extra=extra))

    def _gateway_get(self, path: str, query: str) -> None:
        if path in gateway.GATEWAY_ROUTES:
            self._gateway()
        elif path in gateway_spotify.GET_ROUTES:
            self._gateway_spotify(post=False)
        elif path in gateway_voice.GET_ROUTES:
            self._gateway_voice_get(path)
        elif path in gateway_voice.WS_ROUTES:
            self._gateway_voice_ws(path, query)
        else:
            self._gateway_workspace(post=False)

    def _post_cli(self) -> bool:
        """Handle bearer/CLI routes that take no browser cookie; return whether matched."""
        if self.path in CLI_ROUTES:
            self._device_cli()
        elif self.path in gateway.GATEWAY_ROUTES:
            self._gateway()
        elif self.path in gateway_workspace.POST_ROUTES:
            self._gateway_workspace(post=True)
        elif self.path in gateway_spotify.POST_ROUTES:
            self._gateway_spotify(post=True)
        elif self.path in gateway_voice.POST_ROUTES:
            self._gateway_voice_post()
        else:
            return False
        return True

    def _gateway_spotify(self, *, post: bool) -> None:
        site = self._site
        sp = gateway_spotify.SpotifyGateway(
            site.computers(), site.root, site.spotify, self._origin()
        )
        answer = (
            sp.serve_post(self.headers, self.path, self._raw_json_body, self.standing)
            if post
            else sp.serve_get(self.headers, urlsplit(self.path).path, self.standing)
        )
        self._workspace(answer)

    def _gateway_voice_get(self, path: str) -> None:
        site = self._site
        vg = gateway_voice.VoiceGateway(site.computers(), site.chat, site.root)
        self._workspace(vg.serve_get(self.headers, path, self.standing))

    def _gateway_voice_ws(self, path: str, query: str) -> None:
        site = self._site
        self.close_connection = True
        vg = gateway_voice.VoiceGateway(site.computers(), site.chat, site.root)
        refused = vg.serve_ws(self.connection, self.headers, path, query, self.standing)
        if refused is not None:
            self._workspace(refused)

    def _gateway_voice_post(self) -> None:
        site = self._site
        vg = gateway_voice.VoiceGateway(site.computers(), site.chat, site.root)
        self._workspace(vg.serve_post(self.headers, self.path, self._raw_json_body, self.standing))

    def _gateway_workspace(self, *, post: bool) -> None:
        """Answer a signed-in computer's workspace request: bearer token, own workspace only."""
        site = self._site
        ws = gateway_workspace.WorkspaceGateway(site.computers(), site.usage_store(), site.chat)
        answer = (
            ws.serve_post(self.headers, self.path, self._raw_json_body, self.standing)
            if post
            else ws.serve_get(self.headers, self.path, self.standing)
        )
        self._workspace(answer)

    def _raw_json_body(self, max_bytes: int) -> bytes:
        length = gateway_workspace.json_body_length(self.headers, max_bytes)
        return self._read_exact(length, deadline_s=self.upload_deadline(length))

    def _devices_page(self, profile: str, body: dict[str, object]) -> None:
        """Answer the `/device` page and the Devices list for a signed-in account."""
        session = self._session_key() or "local"
        store = self._site.computers()
        self._json(*page_reply(store, self.path, body, profile=profile, session=session))

    def _device_cli(self) -> None:
        """Answer the CLI's device sign-in routes: no cookie, no page origin (ADR 0061)."""
        try:
            body = self._body(max_bytes=4096)
        except ValueError, TypeError, TimeoutError:
            self._json({"error": "invalid_request"}, HTTPStatus.BAD_REQUEST)
            return
        link = (self._site.page or self._origin()) + "/device"
        self._json(
            *cli_reply(
                self._site.computers(),
                self.path,
                CliCall(body, link, self.standing, gateway.bearer(self.headers)),
            )
        )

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

    def _providers(self) -> dict[str, bool]:
        return {"google": self._site.google is not None, "discord": self._site.auth is not None}

    def _revoke_access(self, user: Identity, body: dict[str, object]) -> None:
        reply, profiles = admin.revoke_access(self._site.auth_store, user, body, self._providers())
        for affected in profiles:  # the queue first, as at sign-out
            self._site.computers().revoke_profile(affected)
            self._site.chat.queues.clear(self._history(affected).file.parent)
            self._site.chat.stop_profile(affected)
        self._json(*reply)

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
            "/api/access/allow": lambda: self._json(
                *admin.allow_access(site.auth_store, user, body, self._providers())
            ),
            "/api/access/revoke": lambda: self._revoke_access(user, body),
            "/api/speak": lambda: self._speak(profile, body),
            "/api/run/follow": lambda: self._follow_run(profile, body),
            "/api/chats/rename": lambda: self._json(*rename_chat(self._history(profile), body)),
            "/api/chats/effort": lambda: self._json(
                *chat_effort_reply(self._history(profile), body)
            ),
            "/api/chats/compact": lambda: self._json(
                *compact.compact_request(
                    site, self._history(profile), profile, body, self._session_key()
                )
            ),
            "/api/chats/delete": lambda: self._json(
                *run_control.delete_chat(site.chat, self._history(profile), profile, body)
            ),
            "/api/chats/delete-many": lambda: self._json(
                *run_control.delete_chats(site.chat, self._history(profile), profile, body)
            ),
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
                self._workspace(workspace_api.rename(site.chat, profile, body)),
            )[1],
            "/api/files/save": lambda: (
                self._note_activity(user, "Edited workspace"),
                self._workspace(
                    workspace_api.save(
                        site.chat, profile, body, meter=workspace_api.Meter(site.usage_store())
                    )
                ),
            )[1],
            "/api/files/create": lambda: (
                self._note_activity(user, "Edited workspace"),
                self._workspace(
                    workspace_api.create(
                        site.chat, profile, body, meter=workspace_api.Meter(site.usage_store())
                    )
                ),
            )[1],
            "/api/files/delete": lambda: (
                self._note_activity(user, "Edited workspace"),
                self._workspace(workspace_api.delete(site.chat, profile, body)),
            )[1],
        }
        simple.update(dict.fromkeys(PAGE_ROUTES, lambda: self._devices_page(profile, body)))
        simple.update(
            dict.fromkeys(
                accounts.WRITES, lambda: self._json(*accounts.write(site, user, self.path, body))
            )
        )
        simple.update(
            dict.fromkeys(
                artifact_api.OWNER_WRITES,
                lambda: self._workspace(artifact_api.owner_write(site, profile, self.path, body)),
            )
        )
        simple.update(
            dict.fromkeys(
                site_api.OWNER_WRITES,
                lambda: self._workspace(site_api.owner_write(site, profile, self.path, body)),
            )
        )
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

    def _reply(
        self, body: dict[str, object], request: str, profile: str, *, web_owner: bool
    ) -> None:
        parsed = run_control.parse_reply(body, vision=self._site.chat.vision_enabled())
        if isinstance(parsed, str):
            self._error(HTTPStatus.BAD_REQUEST, parsed)
            return
        chat, words, clip, images, speak, opus, effort = parsed
        self._headers(HTTPStatus.OK, "application/x-ndjson; charset=utf-8")
        if (
            refused := self._site.usage_store()
            .usage(profile)
            .refusal(time.time(), clock_time=False)
        ):
            self._finished("error", error=refused, limit=True)
            return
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
            self._pump(
                followed[0] if followed else run.subscribe(0),
                profile,
                announce=body.get("announce") is True,
            )

    def _follow_run(self, profile: str, body: dict[str, object]) -> None:
        """Stream the profile's running request in a chat again, from the event after `after`."""
        try:
            result = run_control.follow(self._site.chat, self._history(profile), body)
        except TypeError, ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Invalid request.")
            return
        self._headers(HTTPStatus.OK, "application/x-ndjson; charset=utf-8")
        if isinstance(result, dict):
            self._finished(str(result.pop("type")), **result)
        else:
            self._pump(result, profile, announce=True)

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

    def _wake_listen(self) -> None:
        """Server-side VAD-gated wake-listen and STT over one WebSocket (Jarvis Web)."""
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
            listener = wake_listen.WakeListener(speech, root, alive, keep_pending=True)
            if refused := wake_listen.serve(self.connection, self.headers, listener):
                self._error(*refused)

    def _workspace(self, answer: workspace_api.Answer) -> None:
        """Send what a workspace request gave: JSON, or a file to download."""
        if answer.body is not None:
            payload = json.dumps(answer.body).encode()
            self._headers(answer.status, "application/json", len(payload), extra=answer.extra)
            write_in_pieces(self.wfile, payload)
            self.wfile.flush()
            return
        disposition = f'attachment; filename="{answer.name}"'
        self._headers(
            answer.status,
            answer.mime,
            len(answer.data),
            extra=(("Content-Disposition", disposition), *answer.extra),
        )
        write_in_pieces(self.wfile, answer.data)

    def _answer(self, answer: Answer) -> None:
        """Send what a profile's memory request gave (`memories.Answer`)."""
        if answer.error:
            self._error(answer.status, answer.error)
        else:
            self._json(answer.data)

    def _receive_pending_image(self, profile: str) -> workspace_api.Answer:
        """Read, charge transfer quota, and store one pending uploaded image."""
        images = self._site.chat.images
        with images.admit(profile):
            raw = self._image_upload()
            if refused := workspace_api.Meter(self._site.usage_store()).charge(
                profile, "upload", len(raw)
            ):
                return refused
            return workspace_api.Answer(
                HTTPStatus.OK, images.store_pending(self._history(profile).file.parent, raw)
            )

    def _upload_image(self) -> None:
        """Validate, re-encode, and hold one uploaded image until its message is sent."""
        user = self._admitted()
        if user is None:
            return
        if not self._site.chat.vision_enabled():
            self._error(HTTPStatus.NOT_FOUND, "Image uploads are unavailable here.")
            return
        try:
            answer = self._receive_pending_image(self._profile(user))
        except TimeoutError:
            self._error(
                HTTPStatus.REQUEST_TIMEOUT,
                "The image took too long to arrive. Try a smaller one.",
            )
        except ValueError:
            self.close_connection = True
            self._error(HTTPStatus.BAD_REQUEST, "Upload a PNG, JPEG, WebP, GIF or BMP up to 10 MB.")
        except ImageBusyError:
            self.close_connection = True
            self._error(HTTPStatus.TOO_MANY_REQUESTS, "Wait for your current upload to finish.")
        except ImageRateError:
            self.close_connection = True
            self._error(
                HTTPStatus.TOO_MANY_REQUESTS,
                "That's a lot of images at once. Try again in a few minutes.",
            )
        except ImageUploadError as exc:
            self._error(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc))
        except OSError as exc:  # the disk, or the connection: the error names no path
            LOG.warning("A web image could not be received or kept (%s).", type(exc).__name__)
            self._error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Jarvis couldn't keep that image. Try again.",
            )
        else:
            self._workspace(answer)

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
        found = run_control.speak_reply(history, body)
        if speech is None or found is None:
            self._error(HTTPStatus.NOT_FOUND, "This reply could not be found.")
            return
        key, reply = found
        if body.get("stream") is True:
            if (wanted := audio_format(body.get("audio", "wav"))) is None:
                self._error(HTTPStatus.BAD_REQUEST, "Invalid audio format.")
                return
            root, session, opus = history.file.parent, history.session(key), wanted == "opus"
            self._speak_pieces(speech.reply_audio(root, session, reply, opus=opus))
            return
        try:
            audio = speech.say(history.file.parent, history.session(key), reply)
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
