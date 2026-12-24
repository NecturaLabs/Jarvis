"""The accounts of a test's Jarvis Web, signed in and used as `jarvis-web` does it.

The product signs people in and counts their use in Rust alone (`host-rs/accounts`). A test
fills the same files with these before the program reads them.
"""

import hashlib
import math
import secrets
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from jarvis import contract
from jarvis_host.webchat.auth import DISCORD, AuthStore
from jarvis_host.webchat.usage import FIVE_HOURS, WEEK, Spent, UsageStore

if TYPE_CHECKING:
    import sqlite3

SESSION_IDLE: int = contract.LIMITS["session"]["idle_s"]
COOKIE_AGE: int = contract.LIMITS["session"]["cookie_s"]
MAX_SESSIONS: int = contract.LIMITS["session"]["per_sign_in"]
HOUR: int = contract.LIMITS["usage_window"]["transfer_s"]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _email(value: str) -> str:
    return value.strip().lower()


def _now() -> int:
    return int(time.time())


def _week_start(anchor: float, now: float) -> float:
    return anchor + math.floor((now - anchor) / WEEK) * WEEK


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


class Accounts(AuthStore):
    """The approvals and the sign-ins, with what the program does when somebody signs in."""

    __slots__ = ()

    def prepare(self) -> None:
        """Make the file and its tables."""
        with self._open():
            pass

    def session(self, token: str) -> Identity | None:
        """Return whose session a cookie is now."""
        with self._open() as db:
            row = db.execute(
                "SELECT s.principal, a.name, a.avatar, a.profile FROM email_session s "
                "JOIN email_account a ON a.principal = s.principal "
                "JOIN approved_profile e ON e.profile = a.profile "
                "WHERE s.token = ? AND s.expires > ?",
                (_digest(token), _now()),
            ).fetchone()
        if row is None:
            return None
        return Identity(row[0], row[1], row[2], self.is_owner(row[3]), linked_profile=row[3])

    def close(self, token: str) -> None:
        """End the session of a cookie."""
        with self._open() as db:
            db.execute("DELETE FROM email_session WHERE token = ?", (_digest(token),))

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

    def approved(self, profile: str) -> bool:
        """Say whether this profile may still use the service (a revoked one may not)."""
        with self._open() as db:
            return (
                db.execute(
                    "SELECT 1 FROM approved_profile WHERE profile = ?", (profile,)
                ).fetchone()
                is not None
            )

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

    def revoke_entry(self, provider: str, account: str) -> None:
        """Remove a tester: whoever signed in with this account is out."""
        change = self.allow if provider == "google" else self.allow_discord
        change(account, permitted=False)

    def approve_entry(self, provider: str, account: str) -> str:
        """Approve a tester Google email or Discord ID without granting owner status."""
        entry_id, _ = self.approve_entry_with_status(provider, account)
        return entry_id


def counted(spent: Spent, cached_weight: float) -> int:
    """Return what counts against a limit: a cached prompt token as `cached_weight` of one."""
    fresh = spent.prompt - spent.cached
    return math.ceil(fresh + spent.cached * cached_weight + spent.completion)


class Use(UsageStore):
    """What each account used, counted as the program counts it."""

    __slots__ = ()

    def prepare(self) -> None:
        """Make the file and its tables."""
        with self._open():
            pass

    def record(self, profile: str, spent: Spent, *, device: str = "", channel: str = "cli") -> None:
        """Count a call's tokens against the account's windows.

        A window that had not started, or had ended, starts with this call.
        """
        now = self.clock()
        cost = counted(spent, self.limits.cached_weight)
        with self._open() as db:
            row = self._row(db, profile)
            five_start, five_used = row.five_start, row.five_used
            if five_start is None or now >= five_start + FIVE_HOURS:
                five_start, five_used = now, 0
            anchor = row.week_anchor if row.week_anchor is not None else now
            week_start = _week_start(anchor, now)
            week_used = row.week_used if row.week_start == week_start else 0
            db.execute(
                "INSERT INTO account (profile, five_start, five_used, week_anchor, week_start, "
                "week_used) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(profile) DO UPDATE SET "
                "five_start = excluded.five_start, five_used = excluded.five_used, "
                "week_anchor = excluded.week_anchor, week_start = excluded.week_start, "
                "week_used = excluded.week_used",
                (profile, five_start, five_used + cost, anchor, week_start, week_used + cost),
            )
            db.execute(
                "INSERT INTO call (at, profile, device, channel, prompt, completion, cached, "
                "counted) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now,
                    profile,
                    device,
                    channel,
                    spent.prompt,
                    spent.completion,
                    spent.cached,
                    cost,
                ),
            )

    def pause(self, profile: str, *, paused: bool, actor: str) -> None:
        """Pause or resume the account: a paused one makes no call, from the CLI or the web chat."""
        with self._open() as db:
            db.execute(
                "INSERT INTO account (profile, paused) VALUES (?, ?) "
                "ON CONFLICT(profile) DO UPDATE SET paused = excluded.paused",
                (profile, int(paused)),
            )
            self._change(db, actor, profile, "pause" if paused else "resume", "")

    def calls(self, profile: str | None = None, limit: int = 100) -> list[dict[str, object]]:
        """The newest calls, all or one account's: who, which computer, when, how many tokens."""
        with self._open() as db:
            rows = db.execute(
                "SELECT at, profile, device, channel, prompt, completion, cached, counted "
                "FROM call WHERE ? IS NULL OR profile = ? ORDER BY id DESC LIMIT ?",
                (profile, profile, limit),
            ).fetchall()
        keys = ("at", "profile", "device", "channel", "prompt", "completion", "cached", "counted")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def changes(self, limit: int = 100) -> list[dict[str, object]]:
        """The owner's newest changes to accounts: who changed what, and when."""
        with self._open() as db:
            rows = db.execute(
                "SELECT at, actor, profile, action, detail FROM change ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        keys = ("at", "actor", "profile", "action", "detail")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def record_transfer(
        self, profile: str, direction: str, amount: int, *, source: str = "agent"
    ) -> None:
        """Count bytes that went into a workspace (`upload`) or out of it, from now on."""
        now, (start, used) = self.clock(), (f"{direction}_start", f"{direction}_used")
        with self._open() as db:
            db.execute("INSERT OR IGNORE INTO account (profile) VALUES (?)", (profile,))
            db.execute(
                f"UPDATE account SET {used} = CASE WHEN {start} > ? THEN {used} ELSE 0 END + ?, "
                f"{start} = CASE WHEN {start} > ? THEN {start} ELSE ? END WHERE profile = ?",
                (now - HOUR, amount, now - HOUR, now, profile),
            )
            db.execute(
                "INSERT INTO transfer (at, profile, direction, bytes, source) "
                "VALUES (?, ?, ?, ?, ?)",
                (now, profile, direction, amount, source),
            )

    def transferred(self, profile: str, direction: str) -> int:
        """Return the bytes counted now, of whatever hour."""
        with self._open() as db:
            asked = f"SELECT {direction}_used FROM account WHERE profile = ?"
            row = db.execute(asked, (profile,)).fetchone()
        return row[0] if row else 0

    def transfers(self, profile: str | None = None, limit: int = 100) -> list[dict[str, object]]:
        """The newest workspace transfers, all or one account's (counts only, never paths)."""
        with self._open() as db:
            rows = db.execute(
                "SELECT at, profile, direction, bytes, source FROM transfer "
                "WHERE ? IS NULL OR profile = ? ORDER BY id DESC LIMIT ?",
                (profile, profile, limit),
            ).fetchall()
        keys = ("at", "profile", "direction", "bytes", "source")
        return [dict(zip(keys, row, strict=True)) for row in rows]
