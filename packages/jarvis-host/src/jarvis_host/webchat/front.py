"""Let the Rust program `jarvis-web` hold Jarvis Web's address (ADR 0070).

The program serves the page's files, the public status and what an account sees and changes of
itself: signing in and out, its devices, settings, profile, memories, use, saved chats and files
(for its computers, too), its pictures, Diagnostics and the owner's pages. Every other request comes
back here on a socket of its own and is answered as if its client had connected to it. The two talk
over a private pair of sockets: when either ends, the other reads its end.

The listening sockets stay open here. While the program is started again, new connections wait in
them, and when it cannot be started the Python server serves the same address.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import json
import logging
import os
import socket
import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self, cast
from urllib.parse import urlsplit

import certifi

from jarvis import contract, logfiles
from jarvis.config import SAVE_LOCK_WAIT_S, PersonaConfig, SpotifyConfig
from jarvis.logline import event
from jarvis.model import REMOTE_CONNECT_S
from jarvis_host import espeak, hostprogram
from jarvis_host.hostprogram import END_S, LAST_S, START_S, end
from jarvis_host.personaprompt import web_personality
from jarvis_host.webchat import (
    devices,
    filterswitch,
    front_reader,
    front_speech,
    maintenance,
    run_control,
    site_api,
    steps,
    turn_worker,
    verification,
    webprefs,
    workspace_api,
)
from jarvis_host.webchat.auth import (
    DISCORD_PICTURES,
    GOOGLE_AVATAR_ORIGIN,
    GOOGLE_ISSUERS,
    USER_AGENT,
    DiscordAuth,
    GoogleAuth,
)
from jarvis_host.webchat.http_base import PERMISSIONS, Handed
from jarvis_host.webchat.images import MAX_IMAGE_BYTES
from jarvis_host.webchat.pagefiles import ASSET_DIR, ASSETS, CSP
from jarvis_host.webchat.program_line import ProgramLine
from jarvis_host.webchat.server import MAX_CONNECTIONS, Server, assistant_name
from jarvis_host.webchat.services import public_status
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.transport import LOOPBACK, TlsHttp3Server, alt_svc
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType

    from jarvis.config_webchat import WebchatConfig
    from jarvis.model import StrataModel
    from jarvis_host.webchat.auth import OAuthProvider
    from jarvis_host.webchat.profile import SpotifyLink
    from jarvis_host.webchat.server import Site

LOG = logging.getLogger(__name__)
NAME: Final = "jarvis-web"
# Both ends must speak the same one: raise it in contracts/doctor.json with `PROTOCOL` in
# host-rs/web/src/link.rs.
PROTOCOL: Final[int] = contract.doctor()["programs"][NAME]
BUILT = hostprogram.BUILT / NAME
REQUEST: Final = b"request"  # what comes with the socket of one
LARGEST_QUESTION: Final = 64 * 1024
# Connections that may wait while the program is started again.
BACKLOG: Final[int] = contract.LIMITS["web_server"]["waiting"]
CRASHES: int = 5  # within `CRASH_WINDOW_S`, and the Python server takes over
CRASH_WINDOW_S = 60.0
HEAD_S = 10.0  # as `Server` gives a connection it accepted
# Blocks of this many bytes and more go back to the system once they are freed. Without it glibc
# raises the limit to the size of the largest call so far, up to 32 MiB (mallopt(3)). Each thread
# may then hold smaller blocks for good.
MEMORY: Final = {"MALLOC_MMAP_THRESHOLD_": str(1024 * 1024)}


class FrontError(Exception):
    """The program could not be started, and why."""

    wordless = True


def program(settings: WebchatConfig) -> Path:
    """Return the program to start: the one named in the settings, or the checkout's own build."""
    return Path(settings.program).expanduser() if settings.program else BUILT


def problem(path: Path) -> str:
    """Return why the program at `path` cannot be used, or "" when it can."""
    return hostprogram.problem(path, NAME, PROTOCOL)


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


def _say(link: socket.socket, question: dict[str, object], answer: object) -> None:
    with contextlib.suppress(OSError):
        try:
            link.sendall(f"{question['ask']} {json.dumps(answer)}".encode())
        except OSError as exc:
            if exc.errno != errno.EMSGSIZE:
                raise
            link.sendall(f"{question['ask']} null".encode())  # this process answers the request


def _abilities(site: Site, question: dict[str, object]) -> dict[str, object]:
    """Say what the service can do and, for an account that accepted the terms, what it runs."""
    chat = site.chat
    can: dict[str, object] = {
        "sandbox": chat.sandbox is not None,
        "speech": chat.speech is not None,
        "hands_free": bool(chat.speech and chat.speech.wake_available()),
        "vision": chat.vision_enabled(),
    }
    if question["opens"]:
        can["assistant"] = assistant_name(site.root / "profiles" / str(question["profile"]))
    if question["profile"] is not None:
        can |= {"context_window": chat.model_status().context, "spotify": site.spotify is not None}
    return can


def _sounds(_site: Site, question: dict[str, object]) -> list[str]:
    """Return how names sound; none when that cannot be told, and spelling alone counts then."""
    try:
        return [espeak.sounds(name) for name in cast("list[str]", question["names"])]
    except Exception:
        LOG.exception("could not work out how names sound")
        return []


def _thaw(site: Site, question: dict[str, object]) -> bool:
    """Restore a chat's transcript, ready for its next request."""
    profile, request = str(question["profile"]), str(question["request"])
    with logfiles.request_labels(channel="web", source="http", request=request, account=profile):
        run_control.thaw(site.root / "profiles" / profile, str(question["session"]))
    return True


def _model_words(site: Site, question: dict[str, object]) -> dict[str, object]:
    """Return the model's name, and its own word for a thinking effort."""
    # The computer's look-ups are judged by these words of its user (ADR 0079). A question of the
    # judge has none.
    if (computer := question["computer"]) is not None:
        site.research.filter.recent.said(str(computer), str(question["words"]))
    model, effort = site.chat.model, question["effort"]
    return {
        "model": model.config.model,
        "effort": None if effort is None else model.route_effort(str(effort)),
        "bias": dict(model.bias()),
    }


def _workspace(site: Site, question: dict[str, object]) -> dict[str, object]:
    """Mount an account's workspace, and say where it is or why there is none."""
    profile = str(question["profile"])
    if site.chat.sandbox is None:
        return {"why": "none"}
    workspaces = site.chat.sandbox.workspaces
    try:
        folder = workspaces.mount(profile)
    except WorkspaceError:
        return {"why": "not-mounted"}
    used = workspaces.used(profile) if question.get("counts") else None
    return {"folder": str(folder.absolute()), "used": used}


def _large_download(_site: Site, question: dict[str, object], held: socket.socket) -> None:
    """Keep a place for a large download that the program sends, until it closes `held`."""
    profile = str(question["profile"])
    with held, contextlib.suppress(OSError):  # the program ended, and the download with it
        if not workspace_api.LARGE.take(profile):
            held.sendall(b'{"why": "busy"}\n')
            return
        try:
            held.sendall(b"{}\n")
            held.recv(1)
        finally:  # before the socket says so
            workspace_api.LARGE.free(profile)


def _speech(site: Site, question: dict[str, object]) -> dict[str, object]:
    """Say whether there is speech and works now, and whether the model takes pictures."""
    speech = site.chat.speech
    works: dict[str, object] = {"there": speech is not None, "pictures": site.chat.vision_enabled()}
    if speech is not None:
        works |= {"speaks": speech.can_speak(), "wakes": speech.wake_available()}
        if question["hears"]:
            works["hearing"] = speech.hearing()
    return works


# What the program may ask, which only this process's memory can tell or change.
ANSWERS: Final[dict[str, Callable[[Site, dict[str, object]], object]]] = {
    "status": lambda site, _question: public_status(site.chat, closed=maintenance.on(site.root)),
    "abilities": _abilities,
    "sounds": _sounds,
    "thaw": _thaw,
    "model": _model_words,
    "workspaces": lambda site, _question: site.chat.sandbox is not None,
    "workspace": _workspace,
    "wake_info": front_speech.wake_info,
    "voice": front_speech.voice,
    "speech": _speech,
}

# What it may ask with a socket: something kept for it until that closes.
HOLDS: Final[dict[str, Callable[[Site, dict[str, object], socket.socket], None]]] = {
    "large_download": _large_download,
    "work": turn_worker.work,
    "dictation": front_speech.dictation,
    "wake_ear": front_speech.wake_ear,
    "vad_model": front_speech.vad_model,
    "speak": front_speech.speak,
    "hear": front_speech.hear,
    "sample": front_speech.sample,
    "reply": front_speech.reply,
}


def provider(auth: OAuthProvider | None, user_url: str = "") -> dict[str, object] | None:
    """Return how people sign in with a provider, its secret included."""
    if auth is None:
        return None
    return {
        "client_id": auth.client_id,
        "client_secret": auth.client_secret,
        "authorization_url": auth.authorization_url,
        "scope": auth.scope,
        "callback": auth.callback,
        "cookie": auth.flow_cookie,
        "exchange_url": auth.exchange_url,
        "user_url": user_url,
        # A test's stand-in for a provider only works in this process.
        "exchange": type(auth) in {DiscordAuth, GoogleAuth} and auth.transport is None,
    }


def _model(model: StrataModel) -> dict[str, object] | None:
    """Return the model server for computers' calls, None for a test's stand-in in this process."""
    if model.transport or model.resolve:
        return None
    patience = model.config.request_timeout_s
    return {
        "address": model.config.base_url,
        "key": model.api_key,
        "patience_s": patience,
        "connect_s": min(patience, REMOTE_CONNECT_S) if model.remote else patience,
        "is_remote": model.remote,
        "certificates": certifi.where() if model.tls_ca is None else str(model.tls_ca),
    }


def resume(site: Site) -> None:
    """Take up the requests that the last stop set aside, each in its own profile."""
    store = site.auth_store
    resumed = site.chat.resume_runs(
        site.root,
        lambda profile: Chats(site.root / "profiles" / profile / "chat.sqlite3"),
        lambda profile: None if store is None else lambda: store.approved(profile),
    )
    if resumed:
        event(LOG, "web.runs.resumed", "Requests a restart cut go on", runs=resumed)


def _spotify(link: SpotifyLink | None) -> dict[str, object] | None:
    """Return the app accounts link at Spotify, and how the operations behave for them."""
    if link is None:
        return None
    return {
        "client_id": link.client_id,
        "setting": SpotifyConfig().model_dump(),
        "stand_in": link.stand_in or None,
    }


def _profile(site: Site) -> dict[str, object]:
    """Return what a profile page needs of the owner's settings: of a voice, only what it shows."""
    audio = site.chat.speech.cfg.audio if site.chat.speech else None
    shown = {"accent", "gender", "about"}
    return {
        "audio": {
            name: {"voices": {key: one.model_dump(include=shown) for key, one in voices.items()}}
            for name, voices in (
                ("bluetts", audio.bluetts.voices if audio else {}),
                ("pockettts", audio.pockettts.voices if audio else {}),
            )
        },
        "usual": PersonaConfig().personality,
        "shown": web_personality(PersonaConfig()),
        "wait_s": SAVE_LOCK_WAIT_S,
    }


def prepare(site: Site) -> bool:
    """Make the tables of the accounts, and return whether the program may answer for them.

    Not without accounts, as in the local preview, nor with a clock of a test's own.
    """
    store, computers, usage = site.auth_store, site.computers(), site.usage_store()
    artifacts = site.artifact_store()
    if (
        store is None
        or artifacts.clock is not time.time
        or computers.clock is not devices.now
        or usage.clock is not time.time
        or usage.owner != store.is_owner
    ):
        return False
    for made in (store, computers, usage, artifacts, site.terms(), site.site_store()):
        made.prepare()
    return True


def _accounts(site: Site) -> dict[str, object] | None:
    """Return where the accounts are kept and how they sign in, None for the Python server's."""
    store, usage = site.auth_store, site.usage_store()
    try:
        if store is None or not prepare(site):
            return None
    except sqlite3.Error, OSError:  # it serves the rest, and the Python server says what is wrong
        LOG.exception("Jarvis Web's front program leaves accounts to the Python server.")
        return None
    return {
        "profiles": str((site.root / "profiles").absolute()),
        "access": str(store.file.absolute()),
        "consent": str(site.terms().file.absolute()),
        "devices": str(site.computers().file.absolute()),
        "usage": str(usage.file.absolute()),
        "artifacts": str(site.artifact_store().file.absolute()),
        "slots": site.chat.slots,
        "sites": {
            "file": str(site.site_store().db_path.absolute()),
            "origin": site.origin.rstrip("/"),
            "policy": site_api.policy(site, "{site}"),
            "releases": site_api.releases(),
        },
        "shown": {
            "private": steps.private_values(),
            "receipt_label": verification.LABEL,
            "receipt": verification.RECEIPT_SENTENCE.pattern,
        },
        "maintenance": str((site.root / maintenance.FILE).absolute()),
        "terms": TERMS_VERSION,
        "limits": usage.limits.model_dump(),
        "settings": webprefs.CHOICES,
        "profile": _profile(site),
        "diagnostics": {"search": site.services.search_url},
        "patterns": contract.PATTERNS,
        "discord": provider(site.auth, DiscordAuth.user_url),
        "google": provider(site.google),
        "certificates": certifi.where(),
        "discord_pictures": DISCORD_PICTURES,
        "google_issuers": GOOGLE_ISSUERS,
        "google_pictures": GOOGLE_AVATAR_ORIGIN,
        "user_agent": USER_AGENT,
        "model": _model(site.chat.model),
        "research": {
            "denied": sorted(site.research.denied),
            "filters": str(filterswitch.file().absolute()),
            "reader": front_reader.told(site.research),
        },
        "spotify": _spotify(site.spotify),
        "spotify_in_python": bool(site.spotify and site.spotify.tools.spotify != "rust"),
    }


class Relay:
    """The Python server behind the program: it answers what comes over the socket between them."""

    def __init__(self, backend: Server) -> None:
        """Answer with `backend`, which holds no address of its own."""
        self._backend = backend

    @property
    def site(self) -> Site:
        """The site served."""
        return self._backend.site

    def relay(self, link: socket.socket) -> None:
        """Take what comes over `link` until its other end closes."""
        while True:
            try:
                said, sockets, _, _ = socket.recv_fds(link, LARGEST_QUESTION, 1)
            except OSError:
                break
            if not said:
                break
            if sockets:
                os.set_inheritable(sockets[0], False)  # ruff: ignore[boolean-positional-value-in-call] - as sockets made here are
            if sockets and not said.startswith(REQUEST):
                held = socket.socket(fileno=sockets[0])
                question = json.loads(said)
                hold = HOLDS[question["what"]]
                self._answer(held.close, hold, self.site, question, held)
            elif sockets:
                request = Handed(fileno=sockets[0])
                request.request_id = said.partition(b" ")[2].decode("ascii", "replace")
                self._take(request)
            elif not said.startswith(REQUEST):
                question = json.loads(said)
                refuse = functools.partial(_say, link, question, None)
                self._answer(refuse, self._tell, link, question)
            else:  # no descriptor was left for its socket: the client's connection ends
                LOG.error("A web request came without its socket: too many files are open.")

    def _take(self, request: socket.socket) -> None:
        request.settimeout(HEAD_S)
        try:
            self._backend.process_request(request, (LOOPBACK, 0))
        except OSError, RuntimeError:  # no thread to be had: this request alone fails
            LOG.exception("A web request could not be taken.")
            self._backend.shutdown_request(request)

    @staticmethod
    def _answer[*Given](
        refuse: Callable[[], None], answer: Callable[[*Given], None], *given: *Given
    ) -> None:
        """Answer a question of the program on a thread of its own."""
        teller = threading.Thread(target=answer, args=given, name="jarvis-web-answer", daemon=True)
        try:
            teller.start()
        except RuntimeError:  # no thread to be had
            refuse()

    def _tell(self, link: socket.socket, question: dict[str, object]) -> None:
        answer: object = None  # without one the program hands the request on
        try:
            answer = ANSWERS[str(question["what"])](self.site, question)
        finally:
            _say(link, question, answer)


class FrontServer(Relay):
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
        super().__init__(backend)
        self._path = path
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
            "hosts": [(urlsplit(origin).netloc, origin) for origin in origins],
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
            "log_level": hostprogram.log_level(),
            "accounts": _accounts(site),
        }

    def _start(self) -> tuple[socket.socket, hostprogram.Process]:
        if why := problem(self._path):
            raise FrontError(hostprogram.nameless(why, self._path))
        try:
            link, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        except OSError as exc:
            msg = f"no socket to it: {exc.strerror}"
            raise FrontError(msg) from None
        with theirs:
            try:
                process = hostprogram.start(self._path, theirs, also=MEMORY)
            except OSError as exc:
                link.close()
                msg = f"it did not start: {exc.strerror}"
                raise FrontError(msg) from None
        link.settimeout(START_S)
        chat, hello = self.site.chat, self._hello()
        # From before its first request on, so that no moment has two that may start one.
        chat.keeper = ProgramLine(link) if hello["accounts"] else None
        try:
            self._listeners[0].listen(BACKLOG)
            socket.send_fds(
                link,
                [json.dumps(hello).encode()],
                [listener.fileno() for listener in self._listeners],
            )
            ready = link.recv(64) == b"ready"
        except OSError:
            ready = False
        if not ready:
            link.close()
            end(process)
            msg = "it did not get ready"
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
        self.relay(self._link)
        self._link.close()
        code = end(self._process, LAST_S)
        with self._lock:
            if self._stopping:
                return False
        event(
            LOG,
            "program.ended",
            "Jarvis Web's front program ended by itself",
            level=logging.ERROR,
            program=NAME,
            exit=code,
        )
        return True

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
            self.site.chat.keeper = None
            if self._tls:
                for listener in self._listeners:
                    listener.close()
                self._alone = TlsHttp3Server(self.port, self.site, *self._tls)
            else:
                self._alone = self._backend
        resume(self.site)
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
        end(self._process, LAST_S)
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
