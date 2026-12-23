"""Computers signed in to the web chat's model gateway by the device grant (RFC 8628, ADR 0061).

A tester's `jarvis login` asks for a code, the tester allows it on the web chat's `/device` page
while signed in, and the computer gets an access token (an hour) and a refresh token (thirty days,
replaced on every use). Only SHA-256 digests of the codes and tokens are kept. A refresh token used
a second time can only be a copy, so it ends its computer's sign-in.
"""

import hashlib
import secrets
import sqlite3
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import starmap
from typing import TYPE_CHECKING, Final, Literal

from jarvis import contract
from jarvis_host.webchat.waldb import write_ahead

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

CODE_SECONDS: Final[int] = contract.LIMITS["device_code"]["valid_s"]
POLL_SECONDS: Final[int] = contract.LIMITS["device_code"]["poll_s"]
SLOW_DOWN_SECONDS: Final[int] = contract.LIMITS["device_code"]["slow_down_s"]
ACCESS_SECONDS: Final[int] = contract.LIMITS["device_code"]["token_s"]
REFRESH_SECONDS: Final[int] = contract.LIMITS["computer"]["refresh_s"]
IDLE_SECONDS: Final[int] = contract.LIMITS["computer"]["idle_s"]
SEEN_INTERVAL: Final[int] = contract.LIMITS["session"]["seen_s"]
MAX_PENDING: Final[int] = contract.LIMITS["device_code"]["waiting"]
MAX_COMPUTERS: Final[int] = contract.LIMITS["computer"]["per_account"]
WRONG_CODES: Final[int] = contract.LIMITS["device_code"]["wrong"]
WRONG_WINDOW: Final[int] = contract.LIMITS["device_code"]["wrong_s"]
FIELD_CHARS: Final[int] = contract.LIMITS["computer"]["name_characters"]
# RFC 8628 section 6.1: consonants only, so no word can be spelled and no letter looks like a digit.
USER_ALPHABET: Final[str] = contract.CHOICES["device_code_letter"]
USER_LETTERS: Final[int] = contract.LIMITS["device_code"]["letters"]
MAX_TYPED: Final[int] = contract.LIMITS["device_code"]["typed_characters"]
DEVICE_GRANT: Final = "urn:ietf:params:oauth:grant-type:device_code"
REFRESH_GRANT: Final = "refresh_token"

type GrantError = Literal[
    "authorization_pending", "slow_down", "access_denied", "expired_token", "invalid_grant"
]

_READY_LOCK = threading.Lock()
_READY: set[tuple[Path, int, int]] = set()


class DevicesBusyError(Exception):
    """Too many sign-ins are waiting to be allowed, or the account has too many computers."""


class WrongCodesError(Exception):
    """This browser session typed too many wrong codes."""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def now() -> int:
    """The time in whole seconds, as the store reads it unless given another clock."""
    return int(time.time())


def clean_field(value: object) -> str:
    """Keep a computer's self-reported name, system or version short and printable."""
    if not isinstance(value, str):
        return ""
    kept = "".join(
        " " if ch.isspace() else ch
        for ch in value
        if ch.isspace() or not unicodedata.category(ch).startswith(("C", "Z"))
    )
    return " ".join(kept.split())[:FIELD_CHARS]


def user_code(value: object) -> str:
    """Return the eight letters of a code as typed (any case, dashes and spaces), or ""."""
    if not isinstance(value, str) or len(value) > MAX_TYPED:
        return ""
    letters = "".join(ch for ch in value.upper() if ch.isascii() and ch.isalpha())
    if len(letters) != USER_LETTERS or any(ch not in USER_ALPHABET for ch in letters):
        return ""
    return letters


def shown_code(letters: str) -> str:
    """Write a code as people read it: KXRT-4PQM."""
    return f"{letters[:4]}-{letters[4:]}"


@dataclass(frozen=True, slots=True)
class Computer:
    """One signed-in computer, as the web chat lists it."""

    id: str
    profile: str
    name: str
    system: str
    version: str
    created: int
    seen: int

    def entry(self) -> dict[str, object]:
        """The computer as the page shows it, without its profile."""
        return {
            "id": self.id,
            "name": self.name,
            "system": self.system,
            "version": self.version,
            "created": self.created,
            "seen": self.seen,
        }


@dataclass(frozen=True, slots=True)
class Waiting:
    """A sign-in waiting for its code to be allowed: what the page shows before Allow."""

    name: str
    system: str
    version: str
    expires: int


@dataclass(frozen=True, slots=True)
class Tokens:
    """A fresh access and refresh token for one computer."""

    access: str
    refresh: str
    device: str
    expires_in: int = ACCESS_SECONDS

    def reply(self) -> dict[str, object]:
        """The token response the CLI reads."""
        return {
            "access_token": self.access,
            "refresh_token": self.refresh,
            "token_type": "Bearer",
            "expires_in": self.expires_in,
            "device": self.device,
        }


@dataclass(frozen=True, slots=True)
class DeviceStore:
    """Keep pending sign-ins and signed-in computers apart from the account list."""

    file: Path
    clock: Callable[[], int] = now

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
                    db.executescript("""
                        CREATE TABLE IF NOT EXISTS pending (
                            code TEXT PRIMARY KEY, user TEXT NOT NULL UNIQUE,
                            name TEXT NOT NULL, system TEXT NOT NULL, version TEXT NOT NULL,
                            expires INTEGER NOT NULL, interval INTEGER NOT NULL,
                            polled INTEGER NOT NULL DEFAULT 0,
                            state TEXT NOT NULL DEFAULT 'pending', profile TEXT NOT NULL DEFAULT ''
                        );
                        CREATE TABLE IF NOT EXISTS computer (
                            id TEXT PRIMARY KEY, profile TEXT NOT NULL,
                            name TEXT NOT NULL, system TEXT NOT NULL, version TEXT NOT NULL,
                            created INTEGER NOT NULL, seen INTEGER NOT NULL,
                            refresh TEXT NOT NULL UNIQUE, previous TEXT NOT NULL DEFAULT '',
                            refresh_expires INTEGER NOT NULL
                        );
                        CREATE INDEX IF NOT EXISTS computer_profile ON computer(profile);
                        CREATE INDEX IF NOT EXISTS computer_previous ON computer(previous);
                        CREATE TABLE IF NOT EXISTS access (
                            token TEXT PRIMARY KEY,
                            computer TEXT NOT NULL REFERENCES computer(id) ON DELETE CASCADE,
                            expires INTEGER NOT NULL
                        );
                        CREATE INDEX IF NOT EXISTS access_computer ON access(computer);
                        CREATE TABLE IF NOT EXISTS miss (
                            session TEXT NOT NULL, at INTEGER NOT NULL
                        );
                        CREATE INDEX IF NOT EXISTS miss_session ON miss(session);
                        """)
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
    def _sweep(db: sqlite3.Connection, now: int) -> None:
        db.execute("DELETE FROM pending WHERE expires <= ?", (now,))
        db.execute("DELETE FROM access WHERE expires <= ?", (now,))
        db.execute("DELETE FROM miss WHERE at <= ?", (now - WRONG_WINDOW,))
        db.execute(
            "DELETE FROM computer WHERE seen <= ? OR refresh_expires <= ?",
            (now - IDLE_SECONDS, now),
        )

    def start(self, name: object, system: object, version: object) -> tuple[str, str]:
        """Open a sign-in for a computer and return its device code and its user code.

        Raises:
            DevicesBusyError: too many sign-ins are already waiting.
        """
        now = self.clock()
        device = secrets.token_urlsafe(32)
        with self._open() as db:
            self._sweep(db, now)
            (count,) = db.execute("SELECT COUNT(*) FROM pending").fetchone()
            if count >= MAX_PENDING:
                raise DevicesBusyError
            while True:
                letters = "".join(secrets.choice(USER_ALPHABET) for _ in range(USER_LETTERS))
                try:
                    db.execute(
                        "INSERT INTO pending"
                        " (code, user, name, system, version, expires, interval)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            _digest(device),
                            _digest(letters),
                            clean_field(name) or "A computer",
                            clean_field(system),
                            clean_field(version),
                            now + CODE_SECONDS,
                            POLL_SECONDS,
                        ),
                    )
                except sqlite3.IntegrityError:
                    continue
                return device, shown_code(letters)

    @staticmethod
    def _issue(db: sqlite3.Connection, computer: str, now: int) -> Tokens:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO access VALUES (?, ?, ?)", (_digest(access), computer, now + ACCESS_SECONDS)
        )
        db.execute(
            "UPDATE computer SET previous = refresh, refresh = ?, refresh_expires = ?, seen = ?"
            " WHERE id = ?",
            (_digest(refresh), now + REFRESH_SECONDS, now, computer),
        )
        return Tokens(access, refresh, computer)

    def poll(self, device_code: object) -> Tokens | GrantError:
        """Answer the CLI's poll for its device code: tokens once allowed, else why not yet."""
        if not isinstance(device_code, str) or not device_code:
            return "invalid_grant"
        now = self.clock()
        code = _digest(device_code)
        with self._open() as db:
            db.execute("BEGIN IMMEDIATE")  # what it reads stays true until it is used up
            row = db.execute(
                "SELECT expires, interval, polled, state, profile, name, system, version"
                " FROM pending WHERE code = ?",
                (code,),
            ).fetchone()
            answer = self._answer(row, now)
            if answer in {"expired_token", "access_denied"}:
                db.execute("DELETE FROM pending WHERE code = ?", (code,))
            elif answer == "slow_down":
                db.execute(
                    "UPDATE pending SET interval = interval + ?, polled = ? WHERE code = ?",
                    (SLOW_DOWN_SECONDS, now, code),
                )
            elif answer == "authorization_pending":
                db.execute("UPDATE pending SET polled = ? WHERE code = ?", (now, code))
            if answer is not None:
                return answer
            db.execute("DELETE FROM pending WHERE code = ?", (code,))
            computer = secrets.token_hex(8)
            profile, name, system, version = row[4:]
            db.execute(
                "INSERT INTO computer (id, profile, name, system, version, created, seen, refresh,"
                " refresh_expires) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (computer, profile, name, system, version, now, now, "new:" + computer, now + 1),
            )
            return self._issue(db, computer, now)

    @staticmethod
    def _answer(row: tuple[object, ...] | None, now: int) -> GrantError | None:
        """Why a poll gets no tokens yet, or None when the sign-in was allowed."""
        if row is None:
            return "invalid_grant"
        expires, interval, polled = (int(str(value)) for value in row[:3])
        state = row[3]
        if expires <= now:
            return "expired_token"
        if state == "denied":
            return "access_denied"
        if now - polled < interval:
            return "slow_down"
        return None if state == "allowed" else "authorization_pending"

    def holder(self, refresh_token: object) -> tuple[str, str] | None:
        """Return the computer and account a current refresh token belongs to, using it up not."""
        if not isinstance(refresh_token, str) or not refresh_token:
            return None
        with self._open() as db:
            row = db.execute(
                "SELECT id, profile FROM computer WHERE refresh = ? AND refresh_expires > ?",
                (_digest(refresh_token), self.clock()),
            ).fetchone()
        return (row[0], row[1]) if row else None

    def refresh(self, refresh_token: object) -> Tokens | GrantError:
        """Replace a refresh token with a new pair; a token used twice ends its computer."""
        if not isinstance(refresh_token, str) or not refresh_token:
            return "invalid_grant"
        now = self.clock()
        token = _digest(refresh_token)
        with self._open() as db:
            self._sweep(db, now)
            row = db.execute("SELECT id FROM computer WHERE refresh = ?", (token,)).fetchone()
            if row is None:
                db.execute("DELETE FROM computer WHERE previous = ?", (token,))
                return "invalid_grant"
            db.execute("DELETE FROM access WHERE computer = ?", (row[0],))
            return self._issue(db, row[0], now)

    def check(self, access_token: str) -> Computer | None:
        """Return the signed-in computer an access token belongs to, or None."""
        if not access_token:
            return None
        now = self.clock()
        with self._open() as db:
            row = db.execute(
                "SELECT c.id, c.profile, c.name, c.system, c.version, c.created, c.seen"
                " FROM access a JOIN computer c ON c.id = a.computer"
                " WHERE a.token = ? AND a.expires > ? AND c.seen > ? AND c.refresh_expires > ?",
                (_digest(access_token), now, now - IDLE_SECONDS, now),
            ).fetchone()
            if row is None:
                return None
            if now - row[6] >= SEEN_INTERVAL:
                db.execute("UPDATE computer SET seen = ? WHERE id = ?", (now, row[0]))
        return Computer(*row)

    def waiting(self, code: object, session: str) -> Waiting | None:
        """Look up a pending sign-in by the code the tester typed.

        Raises:
            WrongCodesError: this browser session typed too many wrong codes.
        """
        now = self.clock()
        letters = user_code(code)
        with self._open() as db:
            self._sweep(db, now)
            (misses,) = db.execute(
                "SELECT COUNT(*) FROM miss WHERE session = ?", (_digest(session),)
            ).fetchone()
            if misses >= WRONG_CODES:
                raise WrongCodesError
            row = (
                db.execute(
                    "SELECT name, system, version, expires FROM pending"
                    " WHERE user = ? AND state = 'pending'",
                    (_digest(letters),),
                ).fetchone()
                if letters
                else None
            )
            if row is None:
                db.execute("INSERT INTO miss VALUES (?, ?)", (_digest(session), now))
                return None
        return Waiting(*row)

    def decide(self, code: object, session: str, profile: str, *, allow: bool) -> bool:
        """Allow or deny a pending sign-in for this account; False when the code is not waiting.

        Raises:
            WrongCodesError: this browser session typed too many wrong codes.
            DevicesBusyError: the account already has the most computers it may have.
        """  # ruff: ignore[extraneous-docstring-exception] -- `waiting` raises WrongCodesError
        if self.waiting(code, session) is None:
            return False
        letters = user_code(code)
        with self._open() as db:
            db.execute("BEGIN IMMEDIATE")
            if allow:
                # One allowed and not yet signed in counts: otherwise many could wait and all do so.
                (count,) = db.execute(
                    "SELECT (SELECT COUNT(*) FROM computer WHERE profile = ?1) + "
                    "(SELECT COUNT(*) FROM pending WHERE profile = ?1 AND state = 'allowed')",
                    (profile,),
                ).fetchone()
                if count >= MAX_COMPUTERS:
                    raise DevicesBusyError
            changed = db.execute(
                "UPDATE pending SET state = ?, profile = ? WHERE user = ? AND state = 'pending'",
                ("allowed" if allow else "denied", profile, _digest(letters)),
            ).rowcount
        return changed == 1

    def computers(self, profile: str | None = None) -> list[Computer]:
        """List signed-in computers, one account's or everyone's, most recently seen first."""
        now = self.clock()
        with self._open() as db:
            self._sweep(db, now)
            rows = db.execute(
                "SELECT id, profile, name, system, version, created, seen FROM computer"
                " WHERE ? IS NULL OR profile = ? ORDER BY seen DESC",
                (profile, profile),
            ).fetchall()
        return list(starmap(Computer, rows))

    def revoke(self, computer: str, profile: str | None = None) -> bool:
        """End one computer's sign-in; with a profile, only if it is that account's."""
        with self._open() as db:
            deleted = db.execute(
                "DELETE FROM computer WHERE id = ? AND (? IS NULL OR profile = ?)",
                (computer, profile, profile),
            ).rowcount
        return deleted == 1

    def revoke_profile(self, profile: str) -> int:
        """End every computer's sign-in for an account and drop its waiting sign-ins."""
        with self._open() as db:
            db.execute("DELETE FROM pending WHERE profile = ?", (profile,))
            return db.execute("DELETE FROM computer WHERE profile = ?", (profile,)).rowcount

    def sign_out(self, token: object) -> bool:
        """End the sign-in of the computer an access or refresh token belongs to (logout)."""
        if not isinstance(token, str) or not token:
            return False
        digest = _digest(token)
        with self._open() as db:
            row = db.execute(
                "SELECT computer FROM access WHERE token = ?"
                " UNION SELECT id FROM computer WHERE refresh = ?",
                (digest, digest),
            ).fetchone()
            if row is None:
                return False
            db.execute("DELETE FROM computer WHERE id = ?", (row[0],))
        return True
