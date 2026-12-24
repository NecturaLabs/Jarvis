"""Who may enter Jarvis Web, for `jarvisctl webchat`.

`jarvis-web` signs people in and keeps the same file (`host-rs/accounts/src/access.rs`).
"""

import hashlib
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jarvis import contract
from jarvis_host.webchat.waldb import write_ahead

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

# The tables of the file, and the columns that one of an earlier release may lack.
_MADE: dict[str, list[Any]] = contract.accounts()["access"]
DISCORD = re.compile(contract.PATTERNS["discord_id"])
EMAIL = re.compile(contract.PATTERNS["email"])
MAX_EMAIL: int = contract.LIMITS["account"]["email_characters"]
_READY_LOCK = threading.Lock()
_READY: set[tuple[Path, int, int]] = set()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _now() -> int:
    return int(time.time())


def _email(value: str) -> str:
    address = value.strip().lower()
    if len(address) > MAX_EMAIL or not EMAIL.fullmatch(address):
        raise ValueError
    return address


@dataclass(frozen=True, slots=True)
class AuthStore:
    """The approvals, and the sign-ins that they let in."""

    file: Path

    @contextmanager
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
                    db.executescript(";\n".join(_MADE["tables"]))
                    self._ensure_columns(db)
                info = resolved.stat()
                with _READY_LOCK:
                    _READY.add((resolved, info.st_dev, info.st_ino))
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _ensure_columns(db: sqlite3.Connection) -> None:
        existing: dict[str, set[str]] = {}
        for table, column, spec in _MADE["columns"]:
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

    def is_owner(self, profile: str) -> bool:
        """Say whether this profile is the owner's (an `--owner` approval lets it in)."""
        with self._open() as db:
            return profile in self._owner_profiles(db)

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
                int(joined or 0),
                int(seen or 0),
            )
            for email, prov, principal, prof, name, joined, seen in db.execute(
                "SELECT email, provider, principal, profile, name, joined_at, last_seen_at "
                "FROM email_account ORDER BY rowid"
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

    def accounts(self) -> list[tuple[dict[str, object], list[str]]]:
        """Return each approved person, the owner first, with the profiles they sign in to."""
        with self._open() as db:
            people = [(person.entry(), sorted(person.profiles)) for person in self._people(db)]
        return sorted(people, key=lambda listed: _rank(listed[0]))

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
    joined_at: int
    last_seen_at: int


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
        """Describe this person for the owner."""
        approvals = sorted(self.approvals, key=lambda a: (a.provider != "google", a.invited_at))
        # Name and picture come from a Google sign-in first, then the earliest other one.
        shown = min(
            self.accounts,
            key=lambda a: (a.provider != "google", a.joined_at or 1 << 62),
            default=None,
        )
        seen = [a.last_seen_at for a in self.accounts if a.last_seen_at]
        return {
            "id": approvals[0].id,
            "label": shown.name if shown else "",
            "owner": self.owner,
            "active": bool(self.accounts),
            "last_seen_at": max(seen, default=None),
        }
