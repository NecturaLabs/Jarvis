"""Discord identity verification and Jarvis-owned tester access."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import httpx

from jarvis.secretfile import read_private

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

DISCORD = re.compile(r"[0-9]{1,32}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
FLOW_COOKIE = "jarvis-discord"
SESSION_COOKIE = "jarvis-chat"
MAX_OAUTH_CODE = 2048
FLOW_AGE = 600
SESSION_AGE = 86400
DISCORD_API = "https://discord.com/api/v10"
_READY_LOCK = threading.Lock()
_READY: set[tuple[Path, int]] = set()


class AuthError(Exception):
    """Identity verification did not finish."""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _now() -> int:
    return int(time.time())


def cookie(name: str, value: str, max_age: int, *, secure: bool) -> str:
    """Make a host-only HTTPS cookie, including when expiring a value."""
    prefix, flag = ("__Host-", "; Secure") if secure else ("", "")
    return f"{prefix}{name}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{flag}"


def read_cookie(header: str | None, name: str) -> str:
    """Read one opaque token from the browser's cookies, refusing duplicate names."""
    if not header:
        return ""
    matches: list[str] = []
    for part in header.split(";"):
        key, sep, value = part.partition("=")
        if sep and key.strip() == name:
            cleaned = value.strip()
            if cleaned.startswith('"') and cleaned.endswith('"') and cleaned != '"':
                cleaned = cleaned[1:-1]
            matches.append(cleaned)
    if len(matches) != 1:
        return ""
    return matches[0] if TOKEN.fullmatch(matches[0]) else ""


@dataclass(frozen=True, slots=True)
class Identity:
    """The verified Discord principal name and its storage key."""

    discord_id: str
    name: str
    avatar: str = ""
    owner: bool = False

    @property
    def profile(self) -> str:
        """Derive an on-disk name independently of usernames and browser input."""
        return "discord-" + _digest(self.discord_id)


@dataclass(frozen=True, slots=True)
class AuthStore:
    """Own the allowlist and local sessions separately from profile data."""

    file: Path

    @contextmanager
    def _open(self) -> Generator[sqlite3.Connection]:
        self.file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        resolved = self.file.resolve()
        try:
            info = resolved.stat()
            key = (resolved, info.st_ino) if info.st_size > 0 else None
        except FileNotFoundError:
            key = None
        with _READY_LOCK:
            ready = key is not None and key in _READY
        db = sqlite3.connect(self.file, timeout=5.0)
        try:
            db.execute("PRAGMA busy_timeout = 5000")
            db.execute("PRAGMA synchronous = NORMAL")
            db.execute("PRAGMA foreign_keys = ON")
            if not ready:
                with db:
                    db.execute("PRAGMA journal_mode = WAL")
                    db.executescript("""
                        CREATE TABLE IF NOT EXISTS allowed (
                            discord TEXT PRIMARY KEY, owner INTEGER NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS account (
                            discord TEXT PRIMARY KEY, name TEXT NOT NULL, avatar TEXT NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS flow (
                            state TEXT PRIMARY KEY, verifier TEXT NOT NULL, expires INTEGER NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS session (
                            token TEXT PRIMARY KEY, discord TEXT NOT NULL, expires INTEGER NOT NULL,
                            FOREIGN KEY (discord) REFERENCES allowed(discord) ON DELETE CASCADE
                        );
                        CREATE INDEX IF NOT EXISTS session_discord ON session(discord);
                        """)
                info = resolved.stat()
                with _READY_LOCK:
                    _READY.add((resolved, info.st_ino))
            with db:
                yield db
        finally:
            db.close()

    def allow(self, discord_id: str, *, permitted: bool, owner: bool = False) -> None:
        """Add or revoke a Discord ID, invalidating all local sessions on removal.

        Raises:
            ValueError: the ID is malformed.
        """
        if not DISCORD.fullmatch(discord_id):
            raise ValueError
        with self._open() as db:
            if permitted:
                db.execute(
                    "INSERT INTO allowed VALUES (?, ?) "
                    "ON CONFLICT(discord) DO UPDATE SET owner = MAX(owner, excluded.owner)",
                    (discord_id, int(owner)),
                )
            else:
                db.execute("DELETE FROM allowed WHERE discord = ?", (discord_id,))

    def begin(self, state: str, verifier: str) -> None:
        """Remember a short-lived PKCE exchange."""
        now = _now()
        with self._open() as db:
            db.execute("DELETE FROM flow WHERE expires <= ?", (now,))
            db.execute(
                "INSERT INTO flow VALUES (?, ?, ?)", (_digest(state), verifier, now + FLOW_AGE)
            )
            db.execute(
                "DELETE FROM flow WHERE rowid IN ("
                "SELECT rowid FROM flow ORDER BY rowid DESC LIMIT -1 OFFSET 256)"
            )

    def take(self, state: str) -> str | None:
        """Consume an OAuth exchange once, even when the provider fails."""
        with self._open() as db:
            row = db.execute(
                "DELETE FROM flow WHERE state = ? AND expires > ? RETURNING verifier",
                (_digest(state), _now()),
            ).fetchone()
            return str(row[0]) if row else None

    def grant(self, user: Identity) -> str | None:
        """Mint a session only if the verified Discord ID is still on the allowlist."""
        now = _now()
        token = secrets.token_urlsafe(32)
        with self._open() as db:
            db.execute("DELETE FROM session WHERE expires <= ?", (now,))
            result = db.execute(
                "INSERT INTO session SELECT ?, discord, ? FROM allowed WHERE discord = ?",
                (_digest(token), now + SESSION_AGE, user.discord_id),
            )
            if not result.rowcount:
                return None
            db.execute(
                "INSERT INTO account VALUES (?, ?, ?) "
                "ON CONFLICT(discord) DO UPDATE SET name = excluded.name, avatar = excluded.avatar",
                (user.discord_id, user.name, user.avatar),
            )
            db.execute(
                "DELETE FROM session WHERE rowid IN (SELECT rowid FROM session WHERE discord = ? "
                "ORDER BY rowid DESC LIMIT -1 OFFSET 12)",
                (user.discord_id,),
            )
        return token

    def session(self, token: str) -> Identity | None:
        """Check that this browser session is current and the account remains approved."""
        if not token:
            return None
        with self._open() as db:
            row = db.execute(
                "SELECT s.discord, u.name, u.avatar, a.owner FROM session s "
                "JOIN allowed a ON a.discord = s.discord JOIN account u ON u.discord = s.discord "
                "WHERE s.token = ? AND s.expires > ?",
                (_digest(token), _now()),
            ).fetchone()
        return Identity(row[0], row[1], row[2], bool(row[3])) if row else None

    def close(self, token: str) -> None:
        """Expire the browser's current session."""
        if token:
            with self._open() as db:
                db.execute("DELETE FROM session WHERE token = ?", (_digest(token),))


@dataclass(frozen=True, slots=True)
class DiscordAuth:
    """Server-side Discord authorization for a dedicated Discord application."""

    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    store: AuthStore
    transport: httpx.BaseTransport | None = None

    @classmethod
    def load(cls, file: Path, origin: str, store: AuthStore) -> DiscordAuth:
        """Read a private configuration from a file the operator supplies.

        Raises:
            AuthError: the client ID or secret is missing or invalid.
        """
        settings = json.loads(read_private(file) or "{}")
        if not isinstance(settings, dict):
            raise AuthError
        client, secret = settings.get("client_id"), settings.get("client_secret")
        if not isinstance(client, str) or not DISCORD.fullmatch(client):
            raise AuthError
        if not isinstance(secret, str) or not secret.strip():
            raise AuthError
        return cls(client, secret, origin + "/auth/callback", store)

    def begin(self) -> tuple[str, str]:
        """Build a Discord authorization request with a fresh PKCE verifier."""
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        self.store.begin(state, verifier)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        query = urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": self.redirect_uri,
                "scope": "identify",
                "state": state,
                "code_challenge": challenge.decode().rstrip("="),
                "code_challenge_method": "S256",
            }
        )
        return "https://discord.com/oauth2/authorize?" + query, state

    def finish(self, code: str, state: str, browser: str) -> Identity:
        """Consume the callback and verify the Discord ID with the provider.

        Raises:
            AuthError: the callback is invalid or Discord could not verify it.
        """
        if (
            not code
            or len(code) > MAX_OAUTH_CODE
            or not TOKEN.fullmatch(state)
            or not hmac.compare_digest(state, browser)
        ):
            raise AuthError
        verifier = self.store.take(state)
        if not verifier:
            raise AuthError
        try:
            with httpx.Client(trust_env=False, transport=self.transport, timeout=8) as client:
                return self._identify(client, code, verifier)
        except httpx.HTTPError, KeyError, TypeError, ValueError:
            raise AuthError from None

    def _identify(self, client: httpx.Client, code: str, verifier: str) -> Identity:
        token = client.post(
            f"{DISCORD_API}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": self.redirect_uri,
            },
            auth=(self.client_id, self.client_secret),
        )
        token.raise_for_status()
        access = token.json()["access_token"]
        if not isinstance(access, str) or not re.fullmatch(r"[A-Za-z0-9_.~-]{1,1024}", access):
            raise AuthError
        response = client.get(
            f"{DISCORD_API}/users/@me", headers={"Authorization": f"Bearer {access}"}
        )
        response.raise_for_status()
        return _identity(response.json())


def _identity(data: object) -> Identity:
    if not isinstance(data, dict):
        raise TypeError
    discord = data.get("id")
    if not isinstance(discord, str) or not DISCORD.fullmatch(discord) or data.get("bot"):
        raise ValueError
    name = data.get("global_name") or data.get("username")
    label = " ".join(name.split())[:80] if isinstance(name, str) else ""
    avatar = data.get("avatar")
    if isinstance(avatar, str) and re.fullmatch(r"(?:a_)?[a-f0-9]{32}", avatar):
        picture = f"https://cdn.discordapp.com/avatars/{discord}/{avatar}.webp?size=64"
    else:
        discriminator = data.get("discriminator")
        index = (
            int(discriminator) % 5
            if isinstance(discriminator, str) and re.fullmatch(r"[0-9]{4}", discriminator)
            else (int(discord) >> 22) % 6
        )
        picture = f"https://cdn.discordapp.com/embed/avatars/{index}.png"
    return Identity(discord, label or "Discord tester", picture)
