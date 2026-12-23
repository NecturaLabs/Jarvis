"""Spotify login with PKCE (S256), a loopback-only callback and a validated `state`.

Tokens live in a 0600 file under the state directory and are refreshed atomically, under a file
lock so two processes never spend one refresh token twice. No client secret is used or stored.
Spotify's refresh token stops working six months after the owner granted access and refreshing does
not extend that, so the grant time is kept beside the tokens.
"""

import base64
import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
import urllib.parse
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Final, override

import httpx

from jarvis import contract, wording
from jarvis.jsonutil import obj
from jarvis.policy import Origin
from jarvis.secretfile import read_private, write_private_json
from jarvis_host.spotify.errors import (
    LIMITS,
    LOGIN_AGAIN,
    SpotifyAuthError,
    SpotifyLoginExpired,
    say,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

AUTHORIZE_URL: Final = contract.SPOTIFY["authorize"]
TOKEN_URL: Final = contract.SPOTIFY["token"]
SCOPES: Final[tuple[str, ...]] = tuple(contract.SPOTIFY["scopes"])
# Asked for only with `spotify.playlist_changes` on: adding the song playing to a playlist.
PLAYLIST_CHANGE_SCOPES: Final[tuple[str, ...]] = tuple(contract.SPOTIFY["playlist_scopes"])
_EXPIRY_MARGIN_S = LIMITS["expiry_margin_s"]
_TOKEN_S = LIMITS["token_s"]
GRANT_LIFETIME_DAYS = LIMITS["login_days"]
_DAY_S = 86400.0
_CALLBACK_IDLE_S = 5
_SERVER_ERROR = 500
_ERROR_CODE = re.compile(r"[a-z_]{1,40}")


def scopes(*, playlist_changes: bool) -> tuple[str, ...]:
    """Return the permissions a login asks Spotify for."""
    return SCOPES + PLAYLIST_CHANGE_SCOPES if playlist_changes else SCOPES


def redirect_uri(port: int) -> str:
    """Return the loopback redirect URI that must be registered in the developer app."""
    return f"http://127.0.0.1:{port}/callback"


def make_pkce() -> tuple[str, str]:
    """Return a (verifier, S256 challenge) pair."""
    verifier = secrets.token_urlsafe(64)[:128]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def authorize_url(
    client_id: str, port: int, challenge: str, state: str, asked: tuple[str, ...] = SCOPES
) -> str:
    """Return the loopback login URL."""
    return authorize_callback(client_id, redirect_uri(port), challenge, state, asked)


def authorize_callback(
    client_id: str, callback: str, challenge: str, state: str, asked: tuple[str, ...] = SCOPES
) -> str:
    """Return the Spotify consent URL for the configured callback and permissions."""
    query = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": callback,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": state,
        "scope": " ".join(asked),
    }
    return f"{AUTHORIZE_URL}?{urllib.parse.urlencode(query)}"


@dataclass(slots=True)
class _Callback:
    state: str
    code: str | None = None
    error: str | None = None


def _error_code(value: object) -> str | None:
    """Return an OAuth error code if `value` is one (short lowercase words), else None."""
    return value if isinstance(value, str) and _ERROR_CODE.fullmatch(value) else None


def _handler(result: _Callback, done: threading.Event) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = _CALLBACK_IDLE_S

        def _reply(self, status: HTTPStatus, text: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(text.encode())

        def do_GET(self) -> None:
            """Take the one answer that carries our `state`; ignore everything else."""
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/callback":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            params = urllib.parse.parse_qs(parsed.query)
            heard = params.get("state", [""])[0]
            if not secrets.compare_digest(heard.encode(), result.state.encode()) or done.is_set():
                self._reply(HTTPStatus.BAD_REQUEST, "Login failed.")
                return
            if "error" in params:
                code = _error_code(params["error"][0]) or "unknown"
                result.error = f"Spotify refused: {code}"
            elif "code" in params and params["code"][0]:
                result.code = params["code"][0]
            else:
                self._reply(HTTPStatus.BAD_REQUEST, "Login failed.")
                return
            if result.code is not None:
                self._reply(
                    HTTPStatus.OK, "Jarvis is connected to Spotify. You can close this tab."
                )
            else:
                self._reply(HTTPStatus.BAD_REQUEST, "Login failed.")
            done.set()

        @override
        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler


class _Server(ThreadingHTTPServer):
    """The callback listener: a stalled connection must never hold up the login or its end."""

    daemon_threads = True
    block_on_close = False

    @override
    def handle_error(self, request: object, client_address: object) -> None:
        """Say nothing: the standard report repeats what was sent, a login code included."""


def login(  # ruff: ignore[too-many-parameters] - `http` and `clock` are test seams
    client_id: str,
    port: int,
    token_path: Path,
    show_url: Callable[[str], None],
    timeout_s: float = 900.0,
    *,
    http: httpx.Client | None = None,
    clock: Callable[[], float] = time.time,
    asked: tuple[str, ...] = SCOPES,
) -> None:
    """Run the PKCE flow: show the URL, wait for the loopback callback, store the tokens.

    The login asks for the `asked` scopes (`scopes` gives them for the owner's settings).

    Requests that do not carry the login's own `state` (or are for another path) are answered
    and ignored; the login keeps waiting for the real answer.

    Raises:
        SpotifyAuthError: the callback port is in use, the owner did not finish in time, Spotify
            refused or the token answer was unusable.
    """
    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(24)
    result = _Callback(state=state)
    done = threading.Event()
    try:
        server = _Server(("127.0.0.1", port), _handler(result, done))
    except OSError as exc:
        why = "is already in use" if exc.errno == errno.EADDRINUSE else f"can't be used ({exc})"
        msg = f"the login's callback port {port} {why}; free it or change `spotify.redirect_port`"
        raise SpotifyAuthError(msg) from exc
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        name="jarvis-spotify-login",
        daemon=True,
    )
    thread.start()
    try:
        show_url(authorize_url(client_id, port, challenge, state, asked))
        if not done.wait(timeout_s):
            msg = "the login was not finished in time"
            raise SpotifyAuthError(msg)
    finally:
        server.shutdown()
        server.server_close()
    if result.code is None:
        raise SpotifyAuthError(
            result.error or "no authorization code came back",
            origin=Origin.SPOTIFY if result.error else Origin.TOOL_STATUS,
        )
    save_callback(
        client_id, token_path, redirect_uri(port), result.code, verifier, http=http, clock=clock
    )


def save_callback(  # ruff: ignore[too-many-parameters] - one authorization code exchange
    client_id: str,
    token_path: Path,
    callback: str,
    code: str,
    verifier: str,
    *,
    http: httpx.Client | None = None,
    clock: Callable[[], float] = time.time,
    may_save: Callable[[], bool] = lambda: True,
) -> None:
    """Exchange a verified Spotify callback and safely save the profile's grant.

    `may_save` is asked right before the save. Without a usable grant, or when it may not be saved,
    it fails with a `SpotifyAuthError`.
    """
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": callback,
        "client_id": client_id,
        "code_verifier": verifier,
    }
    TokenStore(client_id, token_path, http, clock=clock).log_in(form, may_save)


@dataclass(frozen=True, slots=True)
class _Grant:
    """A validated token answer."""

    access_token: str
    refresh_token: str | None
    expires_in: float
    scope: str


@dataclass(frozen=True, slots=True)
class _Record:
    """What the token file holds."""

    access_token: str
    refresh_token: str
    expires_at: float
    scope: str
    authorized_at: float | None

    def as_json(self) -> dict[str, object]:
        """Return the file's content; the grant time is left out while it is unknown."""
        record: dict[str, object] = {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "scope": self.scope,
        }
        if self.authorized_at is not None:
            record["authorized_at"] = self.authorized_at
        return record


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _token_request(http: httpx.Client | None, form: dict[str, str]) -> _Grant:
    refreshing = form["grant_type"] == "refresh_token"
    try:
        response = (
            http.post(TOKEN_URL, data=form, timeout=_TOKEN_S)
            if http
            else httpx.post(TOKEN_URL, data=form, timeout=_TOKEN_S, trust_env=False)
        )
    except httpx.HTTPError as exc:
        msg = say("login", "down", step=wording.NO_RETRY)
        raise SpotifyAuthError(msg) from exc
    status = response.status_code
    if status >= _SERVER_ERROR:
        msg = say("login", "down", step=wording.NO_RETRY)
        raise SpotifyAuthError(msg)
    if status != HTTPStatus.OK:
        code = _error_code(_json(response).get("error"))
        if refreshing and status == HTTPStatus.BAD_REQUEST and code == "invalid_grant":
            msg = say("login", "expired", step=LOGIN_AGAIN)
            raise SpotifyLoginExpired(msg)
        if code is None:
            msg = say("login", "refused")
            raise SpotifyAuthError(msg)
        msg = say("login", "refused_why", code=code)
        raise SpotifyAuthError(msg, origin=Origin.SPOTIFY)
    body = _json(response)
    access, expires_in = body.get("access_token"), _number(body.get("expires_in"))
    if not isinstance(access, str) or not access or expires_in is None:
        msg = say("login", "unusable")
        raise SpotifyAuthError(msg)
    refresh, scope = body.get("refresh_token"), body.get("scope")
    return _Grant(
        access,
        refresh if isinstance(refresh, str) and refresh else None,
        expires_in,
        scope if isinstance(scope, str) else "",
    )


def _json(response: httpx.Response) -> dict[str, object]:
    try:
        return obj(response.json())
    except ValueError:
        return {}


def _parse_record(text: str) -> _Record:
    try:
        data = obj(json.loads(text))
    except ValueError:
        data = {}
    access, refresh = data.get("access_token"), data.get("refresh_token")
    expires_at, scope = _number(data.get("expires_at")), data.get("scope")
    if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh):
        expires_at = None
    if expires_at is None:
        msg = say("login", "damaged", step=LOGIN_AGAIN)
        raise SpotifyAuthError(msg)
    return _Record(
        str(access),
        str(refresh),
        expires_at,
        scope if isinstance(scope, str) else "",
        _number(data.get("authorized_at")),
    )


def _is_at(fd: int, path: Path) -> bool:
    """Whether an open file is what is at `path`."""
    try:
        return os.path.samestat(os.fstat(fd), path.lstat())
    except OSError:
        return False


class TokenStore:
    """Hands out a valid access token, refreshing it when it is about to expire."""

    def __init__(
        self,
        client_id: str,
        path: Path,
        http: httpx.Client | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Read tokens from `path` for the given developer app; `http` and `clock` are for tests."""
        super().__init__()
        self._client_id = client_id
        self._path = path
        self._http = http
        self._clock = clock
        self._lock = threading.Lock()
        self._last: str | None = None

    def has_login(self) -> bool:
        """Return whether a stored login file exists, even a damaged or unreadable one.

        `access_token` then fails with the instruction to log in again.
        """
        try:
            return read_private(self._path) is not None
        except OSError, ValueError:
            return True

    def log_in(self, form: dict[str, str], may_save: Callable[[], bool]) -> None:
        """Exchange a code and replace the stored login, under the locks a refresh holds.

        A refresh that was running on the old grant has finished before this begins, so it cannot
        overwrite the new login afterwards. Whoever takes the login away meanwhile (`forget`) does
        it after this. A folder that was deleted meanwhile is not made again.

        Raises:
            SpotifyAuthError: there is no usable grant, or it may not be saved any more.
        """
        with self._lock, self._file_lock() as is_there:
            grant = _token_request(self._http, form)
            if grant.refresh_token is None:
                msg = say("login", "no_refresh")
                raise SpotifyAuthError(msg)
            now = self._clock()
            ends = now + grant.expires_in
            record = _Record(grant.access_token, grant.refresh_token, ends, grant.scope, now)
            if not may_save() or not is_there():
                msg = say("login", "missing", step=LOGIN_AGAIN)
                raise SpotifyAuthError(msg)
            self._save(record)

    def forget(self) -> None:
        """Delete the saved grant under the same lock a refresh uses."""
        with self._file_lock():
            self._path.unlink(missing_ok=True)
            self._last = None

    def granted(self) -> frozenset[str] | None:
        """Return the scopes the stored login was granted, or None when that is not known."""
        try:
            scope = self._load().scope
        except SpotifyAuthError:
            return None
        return frozenset(scope.split()) or None

    @property
    def authorized_at(self) -> float | None:
        """When the owner granted access (epoch seconds), or None when it is not known."""
        try:
            return self._load().authorized_at
        except SpotifyAuthError:
            return None

    def days_left(self, now: float | None = None) -> int | None:
        """Return the whole days until Spotify stops honouring this login, or None if unknown."""
        granted = self.authorized_at
        if granted is None:
            return None
        end = granted + GRANT_LIFETIME_DAYS * _DAY_S
        return math.floor((end - (self._clock() if now is None else now)) / _DAY_S)

    def access_token(self, *, force_refresh: bool = False) -> str:
        """Return a current access token.

        A forced refresh is skipped when another store or process already replaced the token
        this one handed out: the refresh token is not spent twice. It fails with
        `SpotifyAuthError` when there is no usable login or the refresh fails, and with its
        subclass `SpotifyLoginExpired` when Spotify no longer accepts the stored login.
        """
        with self._lock:
            if not force_refresh:
                record = self._load()
                if self._fresh(record):
                    return self._hand_out(record)
            with self._file_lock():
                record = self._load()
                replaced = self._last is not None and record.access_token != self._last
                if (force_refresh and replaced) or (not force_refresh and self._fresh(record)):
                    return self._hand_out(record)
                grant = _token_request(
                    self._http,
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": record.refresh_token,
                        "client_id": self._client_id,
                    },
                )
                renewed = _Record(
                    grant.access_token,
                    grant.refresh_token or record.refresh_token,
                    self._clock() + grant.expires_in,
                    grant.scope or record.scope,
                    record.authorized_at,
                )
                self._save(renewed)
                return self._hand_out(renewed)

    def _fresh(self, record: _Record) -> bool:
        return record.expires_at - _EXPIRY_MARGIN_S > self._clock()

    def _hand_out(self, record: _Record) -> str:
        self._last = record.access_token
        return record.access_token

    def _load(self) -> _Record:
        try:
            text = read_private(self._path)
        except OSError as exc:
            msg = say("login", "unreadable", step=LOGIN_AGAIN)
            raise SpotifyAuthError(msg) from exc
        except ValueError:  # not UTF-8; the decoder's message would quote file bytes
            msg = say("login", "damaged", step=LOGIN_AGAIN)
            raise SpotifyAuthError(msg) from None
        if text is None:
            msg = say("login", "missing", step=LOGIN_AGAIN)
            raise SpotifyAuthError(msg)
        return _parse_record(text)

    def _save(self, record: _Record) -> None:
        write_private_json(self._path, record.as_json())

    @contextlib.contextmanager
    def _file_lock(self) -> Generator[Callable[[], bool]]:
        """Hold an exclusive lock on `<token file>.lock` (mode 0600) across read, refresh, write.

        What it gives says whether that file is still the one there, and not of a deleted folder.
        """
        lock_path = self._path.with_name(f"{self._path.name}.lock")
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield lambda: _is_at(fd, lock_path)
        finally:
            os.close(fd)
