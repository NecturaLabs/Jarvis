"""Web sign-in and Jarvis-owned tester access."""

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
from typing import TYPE_CHECKING, ClassVar, Self, override
from urllib.parse import urlencode

import httpx

from jarvis import contract
from jarvis.secretfile import read_private
from jarvis_host.webchat.browsers import (
    COOKIE_AGE,
    COOKIE_EVERY,
    SESSION_IDLE,
    BrowserSessions,
    cookie_kept,
)
from jarvis_host.webchat.waldb import write_ahead

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

DISCORD = re.compile(contract.PATTERNS["discord_id"])
EMAIL = re.compile(contract.PATTERNS["email"])
EMAIL_HASH = re.compile(r"[0-9a-f]{64}")
TEXTS: dict[str, str] = contract.TEXTS["accounts"]
MAX_EMAIL: int = contract.LIMITS["account"]["email_characters"]
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
SESSION_COOKIE = "jarvis-chat"
VIEWER_FLOW_PREFIX = "viewer:"
MAX_OAUTH_CODE = 2048
FLOW_AGE: int = contract.LIMITS["session"]["flow_s"]
LAST_SEEN_INTERVAL: int = contract.LIMITS["session"]["seen_s"]
MAX_FLOWS: int = contract.LIMITS["session"]["flows"]
MAX_SESSIONS: int = contract.LIMITS["session"]["per_sign_in"]
DISCORD_PICTURES = "https://cdn.discordapp.com"
GOOGLE_AVATAR_ORIGIN = "https://lh3.googleusercontent.com"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
# What the providers have heard from Jarvis until now: the Rust server says the same.
USER_AGENT = f"python-httpx/{httpx.__version__}"
_READY_LOCK = threading.Lock()
_READY: set[tuple[Path, int, int]] = set()


class AuthError(Exception):
    """Identity verification did not finish."""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _now() -> int:
    return int(time.time())


def _email(value: str) -> str:
    address = value.strip().lower()
    if len(address) > MAX_EMAIL or not EMAIL.fullmatch(address):
        raise ValueError
    return address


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
    """The verified account name and its provider-scoped storage key."""

    principal: str
    name: str
    avatar: str = ""
    owner: bool = False
    email: str = field(default="", repr=False)
    linked_profile: str = ""

    @property
    def provider(self) -> str:
        """The provider that authenticated this session."""
        return "google" if self.principal.startswith("google:") else "discord"

    @property
    def profile(self) -> str:
        """Derive an on-disk name independently of usernames and browser input."""
        if self.linked_profile:
            return self.linked_profile
        return "profile-" + _digest(self.principal) if self.principal else "local"


@dataclass(frozen=True, slots=True)
class AuthStore(BrowserSessions):
    """Own the allowlist and local sessions separately from profile data."""

    file: Path

    @contextmanager
    @override
    def _open(self) -> Generator[sqlite3.Connection]:
        self.file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        resolved = self.file.resolve()
        try:
            info = resolved.stat()
            key = (resolved, info.st_dev, info.st_ino) if info.st_size > 0 else None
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
                    write_ahead(db)
                    db.executescript("""
                        CREATE TABLE IF NOT EXISTS email_access (
                            email TEXT PRIMARY KEY, permitted INTEGER NOT NULL,
                            owner INTEGER NOT NULL,
                            invited_at INTEGER NOT NULL DEFAULT 0
                        );
                        CREATE TABLE IF NOT EXISTS discord_access (
                            principal TEXT PRIMARY KEY, owner INTEGER NOT NULL,
                            invited_at INTEGER NOT NULL DEFAULT 0
                        );
                        CREATE TABLE IF NOT EXISTS email_account (
                            email TEXT NOT NULL REFERENCES email_access(email),
                            provider TEXT NOT NULL, principal TEXT NOT NULL UNIQUE,
                            profile TEXT NOT NULL,
                            name TEXT NOT NULL, avatar TEXT NOT NULL,
                            joined_at INTEGER NOT NULL DEFAULT 0,
                            last_seen_at INTEGER NOT NULL DEFAULT 0,
                            last_activity_at INTEGER NOT NULL DEFAULT 0,
                            last_activity TEXT NOT NULL DEFAULT '',
                            PRIMARY KEY (email, provider)
                        );
                        CREATE INDEX IF NOT EXISTS email_account_profile ON email_account(profile);
                        CREATE TABLE IF NOT EXISTS flow (
                            state TEXT PRIMARY KEY, verifier TEXT NOT NULL, expires INTEGER NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS email_session (
                            token TEXT PRIMARY KEY,
                            principal TEXT NOT NULL,
                            expires INTEGER NOT NULL,
                            FOREIGN KEY (principal) REFERENCES email_account(principal)
                        );
                        CREATE INDEX IF NOT EXISTS email_session_principal
                            ON email_session(principal);
                        CREATE TABLE IF NOT EXISTS session_browser (
                            token TEXT PRIMARY KEY
                                REFERENCES email_session(token) ON DELETE CASCADE,
                            name TEXT NOT NULL, system TEXT NOT NULL, seen INTEGER NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS session_cookie (
                            token TEXT PRIMARY KEY
                                REFERENCES email_session(token) ON DELETE CASCADE,
                            until INTEGER NOT NULL
                        );
                        -- A sign-in from before this table has a cookie that ends with it.
                        INSERT OR IGNORE INTO session_cookie
                            SELECT token, expires FROM email_session;
                        CREATE VIEW IF NOT EXISTS approved_email AS
                            SELECT email FROM email_access WHERE permitted = 1
                            UNION
                            SELECT a.email FROM email_account a
                            JOIN discord_access d ON d.principal = a.principal;
                        CREATE VIEW IF NOT EXISTS approved_profile AS
                            SELECT DISTINCT a.profile FROM email_account a
                            JOIN approved_email e ON e.email = a.email;
                        """)
                    self._ensure_columns(db)
                info = resolved.stat()
                with _READY_LOCK:
                    _READY.add((resolved, info.st_dev, info.st_ino))
            with db:
                yield db
        finally:
            db.close()

    def prepare(self) -> None:
        """Make the file and its tables, which the Rust server uses but never makes."""
        with self._open():
            pass

    @staticmethod
    def _ensure_columns(db: sqlite3.Connection) -> None:
        migrations = (
            ("email_access", "invited_at", "INTEGER NOT NULL DEFAULT 0"),
            ("discord_access", "invited_at", "INTEGER NOT NULL DEFAULT 0"),
            ("email_account", "joined_at", "INTEGER NOT NULL DEFAULT 0"),
            ("email_account", "last_seen_at", "INTEGER NOT NULL DEFAULT 0"),
            ("email_account", "last_activity_at", "INTEGER NOT NULL DEFAULT 0"),
            ("email_account", "last_activity", "TEXT NOT NULL DEFAULT ''"),
        )
        existing: dict[str, set[str]] = {}
        for table, column, spec in migrations:
            cols = existing.get(table)
            if cols is None:
                cols = {str(r[1]) for r in db.execute(f"PRAGMA table_info({table})").fetchall()}
                existing[table] = cols
            if column not in cols:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")
                cols.add(column)

    def allow(self, email: str, *, permitted: bool, owner: bool = False) -> None:
        """Change an email's approval and revoke all its sessions on removal."""
        key = _digest(_email(email))
        now = _now()
        with self._open() as db:
            if permitted:
                db.execute(
                    "INSERT INTO email_access (email, permitted, owner, invited_at) "
                    "VALUES (?, 1, ?, ?) "
                    "ON CONFLICT(email) DO UPDATE SET permitted = 1, "
                    "owner = MAX(owner, excluded.owner), "
                    "invited_at = CASE WHEN email_access.permitted = 0 "
                    "OR email_access.invited_at = 0 "
                    "THEN excluded.invited_at ELSE email_access.invited_at END",
                    (key, int(owner), now),
                )
            else:
                db.execute(
                    "UPDATE email_access SET permitted = 0, owner = 0 WHERE email = ?", (key,)
                )
                self._end_email_sessions(db, key)

    def allow_discord(self, principal: str, *, permitted: bool, owner: bool = False) -> None:
        """Change a Discord ID's approval and revoke its email's sessions on removal.

        Raises:
            ValueError: the Discord ID is malformed.
        """
        if not DISCORD.fullmatch(principal):
            raise ValueError
        now = _now()
        with self._open() as db:
            if permitted:
                db.execute(
                    "INSERT INTO discord_access (principal, owner, invited_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(principal) DO UPDATE SET owner = MAX(owner, excluded.owner), "
                    "invited_at = CASE WHEN discord_access.invited_at = 0 "
                    "THEN excluded.invited_at ELSE discord_access.invited_at END",
                    (principal, int(owner), now),
                )
            else:
                db.execute("DELETE FROM discord_access WHERE principal = ?", (principal,))
                row = db.execute(
                    "SELECT email FROM email_account WHERE principal = ?", (principal,)
                ).fetchone()
                if row:
                    self._end_email_sessions(db, row[0])

    @staticmethod
    def _end_email_sessions(db: sqlite3.Connection, key: str) -> None:
        db.execute(
            "DELETE FROM email_session WHERE principal IN "
            "(SELECT principal FROM email_account WHERE profile IN "
            "(SELECT profile FROM email_account WHERE email = ?))",
            (key,),
        )

    def begin(self, state: str, verifier: str) -> None:
        """Remember a short-lived PKCE exchange, keeping sign-in and bound pools separate."""
        now = _now()
        bound = ":" in verifier
        with self._open() as db:
            db.execute("DELETE FROM flow WHERE expires <= ?", (now,))
            db.execute(
                "INSERT INTO flow VALUES (?, ?, ?)", (_digest(state), verifier, now + FLOW_AGE)
            )
            if bound:
                db.execute(
                    "DELETE FROM flow WHERE rowid IN ("
                    "SELECT rowid FROM flow WHERE verifier LIKE '%:%' "
                    "ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
                    (MAX_FLOWS,),
                )
            else:
                db.execute(
                    "DELETE FROM flow WHERE rowid IN ("
                    "SELECT rowid FROM flow WHERE verifier NOT LIKE '%:%' "
                    "ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
                    (MAX_FLOWS,),
                )

    def take(self, state: str) -> str | None:
        """Consume an OAuth exchange once, even when the provider fails."""
        with self._open() as db:
            row = db.execute(
                "DELETE FROM flow WHERE state = ? AND expires > ? RETURNING verifier",
                (_digest(state), _now()),
            ).fetchone()
            return str(row[0]) if row else None

    def _remember_discord_email(self, db: sqlite3.Connection, principal: str, key: str) -> None:
        db.execute(
            "INSERT OR IGNORE INTO email_access (email, permitted, owner, invited_at) "
            "SELECT ?, 0, 0, 0 FROM discord_access WHERE principal = ?",
            (key, principal),
        )
        previous = db.execute(
            "SELECT a.email FROM email_account a "
            "JOIN discord_access d ON d.principal = a.principal "
            "WHERE a.principal = ? AND a.email <> ?",
            (principal, key),
        ).fetchone()
        if previous is not None:
            changed = db.execute(
                "UPDATE OR IGNORE email_account SET email = ? WHERE principal = ?", (key, principal)
            )
            if changed.rowcount:
                self._end_email_sessions(db, previous[0])
                db.execute("DELETE FROM email_session WHERE principal = ?", (principal,))

    def grant(self, user: Identity) -> str | None:
        """Mint a session only if the verified principal is still on the allowlist."""
        if not user.email:
            return None
        now = _now()
        token = secrets.token_urlsafe(32)
        key = _digest(user.email)
        with self._open() as db:
            db.execute("DELETE FROM email_session WHERE expires <= ?", (now,))
            if user.provider == "discord":
                self._remember_discord_email(db, user.principal, key)
            db.execute(
                "INSERT OR IGNORE INTO email_account "
                "(email, provider, principal, profile, name, avatar, joined_at, last_seen_at, "
                "last_activity_at, last_activity) "
                "SELECT email, ?, ?, ?, ?, ?, ?, ?, ?, 'Signed in' FROM email_access "
                "WHERE email = ? AND "
                "(email IN (SELECT email FROM approved_email) OR "
                "? IN (SELECT principal FROM discord_access))",
                (
                    user.provider,
                    user.principal,
                    user.profile,
                    user.name,
                    user.avatar,
                    now,
                    now,
                    now,
                    key,
                    user.principal,
                ),
            )
            result = db.execute(
                "INSERT INTO email_session SELECT ?, a.principal, ? FROM email_account a "
                "JOIN approved_profile p ON p.profile = a.profile "
                "WHERE a.principal = ? AND a.email = ?",
                (_digest(token), now + SESSION_IDLE, user.principal, key),
            )
            if not result.rowcount:
                return None
            db.execute(
                "INSERT INTO session_cookie VALUES (?, ?)", (_digest(token), now + COOKIE_AGE)
            )
            db.execute(
                "UPDATE email_account SET name = ?, avatar = ?, "
                "joined_at = CASE WHEN joined_at = 0 THEN ? ELSE joined_at END, "
                "last_seen_at = ?, "
                "last_activity_at = CASE WHEN last_activity_at = 0 THEN ? "
                "ELSE last_activity_at END, "
                "last_activity = CASE WHEN last_activity = '' THEN 'Signed in' "
                "ELSE last_activity END "
                "WHERE principal = ?",
                (user.name, user.avatar, now, now, now, user.principal),
            )
            db.execute(  # one too many ends the one unused longest
                "DELETE FROM email_session WHERE rowid IN (SELECT rowid FROM email_session "
                "WHERE principal = ? ORDER BY expires DESC, rowid DESC LIMIT -1 OFFSET ?)",
                (user.principal, MAX_SESSIONS),
            )
        return token

    def link(self, session_key: str, user: Identity) -> bool:
        """Link another verified provider account to the active approved profile."""
        if not session_key or not user.email:
            return False
        key = _digest(user.email)
        with self._open() as db:
            db.execute("BEGIN IMMEDIATE")
            source = db.execute(
                "SELECT a.profile FROM email_session s "
                "JOIN email_account a ON a.principal = s.principal "
                "JOIN approved_profile p ON p.profile = a.profile "
                "WHERE s.token = ? AND s.expires > ? AND a.provider <> ? "
                "AND NOT EXISTS (SELECT 1 FROM email_account other "
                "WHERE other.profile = a.profile AND other.provider = ?)",
                (session_key, _now(), user.provider, user.provider),
            ).fetchone()
            if source is None:
                return False
            # A login which already shares a profile cannot transfer that profile to another one.
            paired = db.execute(
                "SELECT 1 FROM email_account a "
                "JOIN email_account other ON other.profile = a.profile "
                "WHERE a.principal = ? AND other.principal <> a.principal",
                (user.principal,),
            ).fetchone()
            if paired is not None:
                return False
            now = _now()
            db.execute(
                "INSERT OR IGNORE INTO email_access (email, permitted, owner, invited_at) "
                "VALUES (?, 0, 0, 0)",
                (key,),
            )
            linked = db.execute(
                "INSERT OR IGNORE INTO email_account "
                "(email, provider, principal, profile, name, avatar, joined_at, last_seen_at, "
                "last_activity_at, last_activity) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Linked account') "
                "ON CONFLICT(email, provider) DO UPDATE "
                "SET profile = excluded.profile, name = excluded.name, avatar = excluded.avatar, "
                "joined_at = CASE WHEN email_account.joined_at = 0 "
                "THEN excluded.joined_at ELSE email_account.joined_at END, "
                "last_seen_at = excluded.last_seen_at "
                "WHERE email_account.principal = excluded.principal",
                (
                    key,
                    user.provider,
                    user.principal,
                    source[0],
                    user.name,
                    user.avatar,
                    now,
                    now,
                    now,
                ),
            )
            if linked.rowcount:
                db.execute("DELETE FROM email_session WHERE principal = ?", (user.principal,))
            return linked.rowcount > 0

    def providers(self, user: Identity) -> list[str]:
        """List the sign-in providers linked to the account's current approval."""
        with self._open() as db:
            rows = db.execute(
                "SELECT provider FROM email_account WHERE profile = ? ORDER BY provider",
                (user.profile,),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def session(self, token: str) -> Identity | None:
        """Check that this browser session is current and the account remains approved."""
        return self.session_by_key(_digest(token)) if token else None

    def session_by_key(self, key: str) -> Identity | None:
        """Recheck a session without retaining its cookie. It then lasts from now on."""
        now = _now()
        with self._open() as db:
            row = db.execute(
                "SELECT s.principal, a.name, a.avatar, "
                "EXISTS(SELECT 1 FROM email_account p "
                "LEFT JOIN discord_access d ON d.principal = p.principal "
                "JOIN email_access g ON g.email = p.email "
                "WHERE p.profile = a.profile AND (d.owner = 1 OR "
                "(p.provider = 'google' AND g.permitted = 1 AND g.owner = 1))), "
                "a.profile, a.last_seen_at, b.seen FROM email_session s "
                "JOIN email_account a ON a.principal = s.principal "
                "LEFT JOIN session_browser b ON b.token = s.token "
                "JOIN approved_profile e ON e.profile = a.profile "
                "WHERE s.token = ? AND s.expires > ?",
                (key, now),
            ).fetchone()
            if row and now - int(row[5] or 0) >= LAST_SEEN_INTERVAL:
                db.execute(
                    "UPDATE email_account SET last_seen_at = ? WHERE principal = ?",
                    (now, row[0]),
                )
            if row and now - int(row[6] or 0) >= LAST_SEEN_INTERVAL:
                # A session from before browsers were named gets its name when its page next loads.
                db.execute(
                    # Selected, not given: a sign-out may have deleted the session just now.
                    "INSERT INTO session_browser "
                    "SELECT token, '', '', ? FROM email_session WHERE token = ? "
                    "ON CONFLICT(token) DO UPDATE SET seen = excluded.seen",
                    (now, key),
                )
                db.execute(
                    "UPDATE email_session SET expires = ? WHERE token = ?",
                    (now + SESSION_IDLE, key),
                )
                db.execute("DELETE FROM email_session WHERE expires <= ?", (now,))
        return (
            Identity(row[0], row[1], row[2], bool(row[3]), linked_profile=row[4]) if row else None
        )

    def cookie_due(self, key: str, agent: str) -> bool:
        """Say whether a session's cookie is to be given again now, and note that it is.

        That is once a day and only where it then lasts longer, so none in use ever ends. `agent` is
        the browser's User-Agent, which tells how long it keeps one.
        """
        now, keeps = _now(), cookie_kept(agent)
        with self._open() as db:
            changed = db.execute(
                "UPDATE session_cookie SET until = ? WHERE token = ? AND until <= ?",
                (now + keeps, key, now + keeps - COOKIE_EVERY),
            )
        return changed.rowcount == 1

    def approved(self, profile: str) -> bool:
        """Say whether this profile may still use the service (a revoked one may not)."""
        with self._open() as db:
            return (
                db.execute(
                    "SELECT 1 FROM approved_profile WHERE profile = ?", (profile,)
                ).fetchone()
                is not None
            )

    def is_owner(self, profile: str) -> bool:
        """Say whether this profile is the owner's (an `--owner` approval lets it in)."""
        with self._open() as db:
            return profile in self._owner_profiles(db)

    def touch_activity(self, profile: str, kind: str) -> None:
        """Record the timestamp and short label of a profile's latest user action."""
        if not profile:
            return
        now = _now()
        with self._open() as db:
            db.execute(
                "UPDATE email_account SET last_seen_at = ?, "
                "last_activity_at = ?, last_activity = ? WHERE profile = ?",
                (now, now, kind[:40], profile),
            )

    @staticmethod
    def _owner_profiles(db: sqlite3.Connection) -> set[str]:
        return {
            str(row[0])
            for row in db.execute(
                "SELECT DISTINCT p.profile FROM email_account p "
                "LEFT JOIN discord_access d ON d.principal = p.principal "
                "LEFT JOIN email_access g ON g.email = p.email "
                "WHERE d.owner = 1 OR (p.provider = 'google' AND g.permitted = 1 AND g.owner = 1)"
            ).fetchall()
        }

    @staticmethod
    def _people(db: sqlite3.Connection) -> list[_Person]:
        """Group every approval with the profiles it lets in, one group per person.

        A Google approval lets in every profile holding an account with that email; a Discord
        approval lets in every profile holding an account with that Discord login's email. Two
        approvals belong to one person when they let in a shared profile, so revoking a person
        revokes every approval that could still let any of their profiles in.
        """
        accounts = [
            _Account(
                str(email),
                str(prov),
                str(principal),
                str(prof),
                str(name),
                str(avatar),
                int(joined or 0),
                int(seen or 0),
                int(act_at or 0),
                str(act or ""),
            )
            for email, prov, principal, prof, name, avatar, joined, seen, act_at, act in db.execute(
                "SELECT email, provider, principal, profile, name, avatar, joined_at, "
                "last_seen_at, last_activity_at, last_activity FROM email_account ORDER BY rowid"
            ).fetchall()
        ]
        by_email: dict[str, set[str]] = {}
        email_of: dict[str, str] = {}
        for account in accounts:
            by_email.setdefault(account.email, set()).add(account.profile)
            email_of[account.principal] = account.email
        approvals: list[_Approval] = [
            _Approval("google", str(email), bool(owner), int(invited or 0))
            for email, owner, invited in db.execute(
                "SELECT email, owner, invited_at FROM email_access WHERE permitted = 1 "
                "ORDER BY rowid"
            ).fetchall()
        ]
        approvals += [
            _Approval("discord", str(principal), bool(owner), int(invited or 0))
            for principal, owner, invited in db.execute(
                "SELECT principal, owner, invited_at FROM discord_access ORDER BY rowid"
            ).fetchall()
        ]
        parent: dict[str, str] = {}

        def find(node: str) -> str:
            parent.setdefault(node, node)
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        for item in approvals:
            email = item.id if item.provider == "google" else email_of.get(item.id, "")
            find(item.node)
            for prof in by_email.get(email, ()):
                parent[find(item.node)] = find("profile:" + prof)
        groups: dict[str, _Person] = {}
        for item in approvals:
            groups.setdefault(find(item.node), _Person()).approvals.append(item)
        for account in accounts:
            person = groups.get(find("profile:" + account.profile))
            if person is not None:
                person.profiles.add(account.profile)
                person.accounts.append(account)
        owners = AuthStore._owner_profiles(db)
        for person in groups.values():
            person.owner = any(a.owner for a in person.approvals) or bool(person.profiles & owners)
        return list(groups.values())

    def list_access(self) -> list[dict[str, object]]:
        """List each approved person once, however many sign-ins and approvals they have."""
        with self._open() as db:
            people = self._people(db)
        return sorted((person.entry() for person in people), key=_rank)

    def accounts(self) -> list[tuple[dict[str, object], list[str]]]:
        """Each approved person, in `list_access`'s order, with the profiles they sign in to."""
        with self._open() as db:
            people = [(person.entry(), sorted(person.profiles)) for person in self._people(db)]
        return sorted(people, key=lambda listed: _rank(listed[0]))

    def approve_entry_with_status(self, provider: str, account: str) -> tuple[str, bool]:
        """Approve a tester Google email or Discord ID and report whether it was already approved.

        Raises:
            ValueError: the provider or account format is invalid.
        """
        cleaned = account.strip()
        if provider == "google":
            address = _email(cleaned)
            key = _digest(address)
            now = _now()
            with self._open() as db:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute(
                    "SELECT 1 FROM email_access WHERE email = ? AND permitted = 1", (key,)
                ).fetchone()
                db.execute(
                    "INSERT INTO email_access (email, permitted, owner, invited_at) "
                    "VALUES (?, 1, 0, ?) "
                    "ON CONFLICT(email) DO UPDATE SET permitted = 1, "
                    "invited_at = CASE WHEN email_access.permitted = 0 "
                    "OR email_access.invited_at = 0 "
                    "THEN excluded.invited_at ELSE email_access.invited_at END",
                    (key, now),
                )
            return key, existing is not None
        if provider == "discord":
            if not DISCORD.fullmatch(cleaned):
                raise ValueError
            now = _now()
            with self._open() as db:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute(
                    "SELECT 1 FROM discord_access WHERE principal = ?", (cleaned,)
                ).fetchone()
                db.execute(
                    "INSERT INTO discord_access (principal, owner, invited_at) VALUES (?, 0, ?) "
                    "ON CONFLICT(principal) DO UPDATE SET "
                    "invited_at = CASE WHEN discord_access.invited_at = 0 "
                    "THEN excluded.invited_at ELSE discord_access.invited_at END",
                    (cleaned, now),
                )
            return cleaned, existing is not None
        raise ValueError

    def approve_entry(self, provider: str, account: str) -> str:
        """Approve a tester Google email or Discord ID without granting owner status."""
        entry_id, _ = self.approve_entry_with_status(provider, account)
        return entry_id

    def profiles_of(self, account: str) -> list[str]:
        """The profiles of the person behind an approved Google email or Discord ID ([] if none).

        Raises:
            ValueError: `account` is neither a Google email nor a Discord ID.
        """
        cleaned = account.strip()
        if DISCORD.fullmatch(cleaned):
            node = "discord:" + cleaned
        elif "@" in cleaned:
            node = "google:" + _digest(_email(cleaned))
        else:
            raise ValueError
        with self._open() as db:
            person = next(
                (p for p in self._people(db) if any(a.node == node for a in p.approvals)), None
            )
        return sorted(person.profiles) if person else []

    def revoke_entry(self, provider: str, target: str, *, caller_profile: str = "") -> list[str]:
        """Revoke the person behind one approval, every approval of theirs included.

        Returns the profile keys to stop. The owner, and the caller themselves, stay.

        Raises:
            ValueError: the provider or target format is invalid.
            LookupError: no approval matched.
            PermissionError: the person is an owner or the caller.
        """
        cleaned = target.strip()
        if provider == "google":
            node = "google:" + (
                cleaned if EMAIL_HASH.fullmatch(cleaned) else _digest(_email(cleaned))
            )
            missing = TEXTS["revoke_no_google"]
        elif provider == "discord":
            if not DISCORD.fullmatch(cleaned):
                raise ValueError
            node = "discord:" + cleaned
            missing = TEXTS["revoke_no_discord"]
        else:
            raise ValueError
        with self._open() as db:
            db.execute("BEGIN IMMEDIATE")
            person = next(
                (p for p in self._people(db) if any(a.node == node for a in p.approvals)), None
            )
            if person is None:
                raise LookupError(missing)
            if person.owner:
                msg = TEXTS["revoke_owner"]
                raise PermissionError(msg)
            if caller_profile and caller_profile in person.profiles:
                msg = TEXTS["revoke_self"]
                raise PermissionError(msg)
            for item in person.approvals:
                if item.provider == "google":
                    db.execute(
                        "UPDATE email_access SET permitted = 0, owner = 0 WHERE email = ?",
                        (item.id,),
                    )
                else:
                    db.execute("DELETE FROM discord_access WHERE principal = ?", (item.id,))
            db.executemany(
                "DELETE FROM email_session WHERE principal IN "
                "(SELECT principal FROM email_account WHERE profile = ?)",
                [(prof,) for prof in person.profiles],
            )
            return sorted(person.profiles)


@dataclass(frozen=True, slots=True)
class _Approval:
    """One whitelist row: a Google email hash or a Discord ID."""

    provider: str
    id: str
    owner: bool
    invited_at: int

    @property
    def node(self) -> str:
        return f"{self.provider}:{self.id}"


@dataclass(frozen=True, slots=True)
class _Account:
    """One sign-in that has used the service."""

    email: str
    provider: str
    principal: str
    profile: str
    name: str
    avatar: str
    joined_at: int
    last_seen_at: int
    last_activity_at: int
    last_activity: str


def _rank(item: dict[str, object]) -> tuple[bool, bool, int, str]:
    """Order people for the owner: the owner, then those who signed in, latest first."""
    seen = item["last_seen_at"]
    return (
        not bool(item["owner"]),
        not bool(item["active"]),
        -(seen if isinstance(seen, int) else 0),
        str(item["label"]).lower() or str(item["id"]),
    )


@dataclass(slots=True)
class _Person:
    """The approvals and sign-ins that together make one person."""

    approvals: list[_Approval] = field(default_factory=list)
    profiles: set[str] = field(default_factory=set)
    accounts: list[_Account] = field(default_factory=list)
    owner: bool = False

    def entry(self) -> dict[str, object]:
        """Describe this person for the owner's whitelist."""
        approvals = sorted(self.approvals, key=lambda a: (a.provider != "google", a.invited_at))
        # Name and picture come from a Google sign-in first, then the earliest other one.
        shown = min(
            self.accounts,
            key=lambda a: (a.provider != "google", a.joined_at or 1 << 62),
            default=None,
        )
        latest = max(
            (a for a in self.accounts if a.last_activity),
            key=lambda a: a.last_activity_at,
            default=None,
        )
        invited = [a.invited_at for a in approvals if a.invited_at]
        joined = [a.joined_at for a in self.accounts if a.joined_at]
        seen = [a.last_seen_at for a in self.accounts if a.last_seen_at]
        return {
            "provider": approvals[0].provider,
            "id": approvals[0].id,
            "label": shown.name if shown else "",
            "avatar": shown.avatar if shown else "",
            "owner": self.owner,
            "active": bool(self.accounts),
            "invited_at": min(invited, default=None),
            "joined_at": min(joined, default=None),
            "last_seen_at": max(seen, default=None),
            "last_activity_at": latest.last_activity_at or None if latest else None,
            "last_activity": latest.last_activity if latest else "",
            "approvals": [{"provider": a.provider, "id": a.id} for a in approvals],
            "linked_providers": sorted({a.provider for a in self.accounts}),
        }


@dataclass(frozen=True, slots=True)
class FlowOutcome:
    """Result of finishing an OAuth callback: either chat sign-in, linking, or view-only."""

    user: Identity
    linking: bool
    viewer_artifact: str = ""


@dataclass(frozen=True, slots=True)
class OAuthProvider:
    """A server-side authorization code exchange bound to a browser and callback."""

    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    store: AuthStore
    transport: httpx.BaseTransport | None = None
    authorization_url: ClassVar[str]
    exchange_url: ClassVar[str]
    callback: ClassVar[str]
    flow_cookie: ClassVar[str]
    scope: ClassVar[str]
    client_pattern: ClassVar[re.Pattern[str]]
    section: ClassVar[str] = ""
    openid: ClassVar[bool] = False

    @classmethod
    def load(cls, file: Path, origin: str, store: AuthStore) -> Self:
        """Read a private configuration from a file the operator supplies.

        Raises:
            AuthError: the client ID or secret is missing or invalid.
        """
        settings = json.loads(read_private(file) or "{}")
        if cls.section and isinstance(settings, dict):
            settings = settings.get(cls.section)
        if not isinstance(settings, dict):
            raise AuthError
        client, secret = settings.get("client_id"), settings.get("client_secret")
        if not isinstance(client, str) or not cls.client_pattern.fullmatch(client):
            raise AuthError
        if not isinstance(secret, str) or not secret.strip():
            raise AuthError
        return cls(client, secret, origin + cls.callback, store)

    def _flow_key(self, state: str) -> str:
        return f"{self.flow_cookie}:{self.redirect_uri}:{self.client_id}:{state}"

    def begin(self, link_session: str = "") -> tuple[str, str]:
        """Build a provider authorization request with a fresh PKCE verifier."""
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        self.store.begin(self._flow_key(state), f"{verifier}:{link_session}")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": self.scope,
            "state": state,
            "code_challenge": challenge.decode().rstrip("="),
            "code_challenge_method": "S256",
        }
        if self.openid:
            params["nonce"] = _digest("nonce:" + verifier)
            params["prompt"] = "select_account"
        return self.authorization_url + "?" + urlencode(params), state

    def finish_flow(
        self, code: str, state: str, browser: str, session_key: str = ""
    ) -> FlowOutcome:
        """Consume the callback and verify the account, preserving any view-only flow marker.

        Raises:
            AuthError: the callback is invalid or the provider could not verify it.
        """
        if (
            not code
            or len(code) > MAX_OAUTH_CODE
            or not TOKEN.fullmatch(state)
            or not hmac.compare_digest(state, browser)
        ):
            raise AuthError
        exchange = self.store.take(self._flow_key(state))
        if exchange is None:
            raise AuthError
        verifier, _, marker = exchange.partition(":")
        viewer_artifact = ""
        linking = False
        if marker.startswith(VIEWER_FLOW_PREFIX):
            viewer_artifact = marker.removeprefix(VIEWER_FLOW_PREFIX)
        elif marker:
            if not hmac.compare_digest(marker, session_key):
                raise AuthError
            linking = True
        try:
            with httpx.Client(
                http2=self.transport is None, trust_env=False, transport=self.transport, timeout=8
            ) as client:
                return FlowOutcome(self._identify(client, code, verifier), linking, viewer_artifact)
        except httpx.HTTPError, KeyError, TypeError, ValueError:
            raise AuthError from None

    def finish(
        self, code: str, state: str, browser: str, session_key: str = ""
    ) -> tuple[Identity, bool]:
        """Consume the callback and verify the account with its provider."""
        outcome = self.finish_flow(code, state, browser, session_key)
        return outcome.user, outcome.linking

    def _identify(self, client: httpx.Client, code: str, verifier: str) -> Identity:
        raise NotImplementedError


class DiscordAuth(OAuthProvider):
    """Server-side Discord authorization for a dedicated Discord application."""

    authorization_url = "https://discord.com/oauth2/authorize"
    exchange_url = "https://discord.com/api/v10/oauth2/token"
    user_url: ClassVar[str] = "https://discord.com/api/v10/users/@me"
    callback = "/auth/callback"
    flow_cookie = "jarvis-discord"
    scope = "identify email"
    client_pattern = DISCORD

    @override
    def _identify(self, client: httpx.Client, code: str, verifier: str) -> Identity:
        token = client.post(
            self.exchange_url,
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
        response = client.get(self.user_url, headers={"Authorization": f"Bearer {access}"})
        response.raise_for_status()
        return _identity(response.json())


class GoogleAuth(OAuthProvider):
    """Verify a Google identity received from Google's TLS token endpoint."""

    authorization_url = "https://accounts.google.com/o/oauth2/v2/auth"
    exchange_url = "https://oauth2.googleapis.com/token"
    callback = "/auth/google/callback"
    flow_cookie = "jarvis-google"
    scope = "openid email profile"
    section = "web"
    client_pattern = re.compile(r"[A-Za-z0-9_-]{1,200}\.apps\.googleusercontent\.com")
    openid = True

    @override
    def _identify(self, client: httpx.Client, code: str, verifier: str) -> Identity:
        response = client.post(
            self.exchange_url,
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": self.redirect_uri,
            },
        )
        response.raise_for_status()
        token = response.json()["id_token"]
        # The OIDC code flow permits trusting direct TLS delivery from the token endpoint.
        # A browser-supplied ID token must never enter this path.
        if not isinstance(token, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,1024}\.[A-Za-z0-9_-]{1,8192}\.[A-Za-z0-9_-]{1,1024}", token
        ):
            raise AuthError
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(claims, dict):
            raise AuthError
        issuer = claims.get("iss")
        if (
            not isinstance(issuer, str)
            or issuer not in GOOGLE_ISSUERS
            or claims.get("aud") != self.client_id
            or claims.get("azp", self.client_id) != self.client_id
            or claims.get("nonce") != _digest("nonce:" + verifier)
        ):
            raise AuthError
        expiry, subject = claims.get("exp"), claims.get("sub")
        if (
            type(expiry) is not int
            or expiry <= _now()
            or not isinstance(subject, str)
            or not re.fullmatch(r"[!-~]{1,255}", subject)
        ):
            raise AuthError
        email, hosted_domain = claims.get("email"), claims.get("hd")
        if not isinstance(email, str) or claims.get("email_verified") is not True:
            raise AuthError
        address = _email(email)
        hosted = isinstance(hosted_domain, str) and bool(hosted_domain)
        if not (address.endswith("@gmail.com") or hosted):
            raise AuthError
        name, picture = claims.get("name"), claims.get("picture")
        label = " ".join(name.split())[:80] if isinstance(name, str) else ""
        avatar = (
            picture
            if isinstance(picture, str)
            and picture.startswith(GOOGLE_AVATAR_ORIGIN)
            and re.fullmatch(
                r"/a-?/[A-Za-z0-9_=-]{1,512}", picture.removeprefix(GOOGLE_AVATAR_ORIGIN)
            )
            else ""
        )
        return Identity(
            "google:" + _digest("google:" + subject),
            label or "Google tester",
            avatar,
            email=address,
        )


def _identity(data: object) -> Identity:
    if not isinstance(data, dict):
        raise TypeError
    discord = data.get("id")
    if not isinstance(discord, str) or not DISCORD.fullmatch(discord) or data.get("bot"):
        raise ValueError
    email = data.get("email")
    if not isinstance(email, str) or data.get("verified") is not True:
        raise ValueError
    name = data.get("global_name") or data.get("username")
    label = " ".join(name.split())[:80] if isinstance(name, str) else ""
    avatar = data.get("avatar")
    if isinstance(avatar, str) and re.fullmatch(r"(?:a_)?[a-f0-9]{32}", avatar):
        picture = f"{DISCORD_PICTURES}/avatars/{discord}/{avatar}.webp?size=64"
    else:
        discriminator = data.get("discriminator")
        index = (
            int(discriminator) % 5
            if isinstance(discriminator, str) and re.fullmatch(r"[0-9]{4}", discriminator)
            else (int(discord) >> 22) % 6
        )
        picture = f"{DISCORD_PICTURES}/embed/avatars/{index}.png"
    return Identity(discord, label or "Discord tester", picture, email=_email(email))
