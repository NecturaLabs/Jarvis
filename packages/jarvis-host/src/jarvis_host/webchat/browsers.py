"""The browsers signed in to an account, as its Devices list shows them.

Each is named by its browser and system only: the full User-Agent is never kept.
"""

import hashlib
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from jarvis import contract

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable
    from contextlib import AbstractContextManager

# A sign-in ends when it is unused for so long.
SESSION_IDLE: Final[int] = contract.LIMITS["session"]["idle_s"]
COOKIE_AGE: Final[int] = contract.LIMITS["session"]["cookie_s"]  # the most a browser keeps one
# Safari, and so every browser on an iPhone, keeps a cookie that comes with a background request no
# longer than this. The one that comes with the sign-in itself, opened as a page, it keeps in full.
COOKIE_LEAST: Final[int] = contract.LIMITS["session"]["cookie_least_s"]
COOKIE_EVERY: Final[int] = contract.LIMITS["session"]["cookie_every_s"]  # given no more often
# All with these engines; on an iPhone they say otherwise.
_KEEP_IN_FULL: Final[list[str]] = contract.CHOICES["cookie_engine"]
# The first match names the browser: most of them also claim to be Chrome or Safari.
_BROWSERS = (
    ("Edg", "Edge"),
    ("OPR/", "Opera"),
    ("Vivaldi/", "Vivaldi"),
    ("SamsungBrowser/", "Samsung Internet"),
    ("Firefox/", "Firefox"),
    ("FxiOS/", "Firefox"),
    ("CriOS/", "Chrome"),
    ("Chrome/", "Chrome"),
    ("Safari/", "Safari"),
)
_SYSTEMS = (
    ("iPhone", "iPhone"),
    ("iPad", "iPad"),
    ("Android", "Android"),
    ("Windows", "Windows"),
    ("CrOS", "ChromeOS"),
    ("Macintosh", "macOS"),
    ("Linux", "Linux"),
)


def browser_of(agent: str) -> tuple[str, str]:
    """Name the browser and the system in a User-Agent, each "" when it is not a known one."""

    def first(known: tuple[tuple[str, str], ...]) -> str:
        return next((name for mark, name in known if mark in agent), "")

    return first(_BROWSERS), first(_SYSTEMS)


def cookie_kept(agent: str) -> int:
    """Return for how many seconds a browser surely keeps a cookie from a background request."""
    return COOKIE_AGE if any(engine in agent for engine in _KEEP_IN_FULL) else COOKIE_LEAST


@dataclass(frozen=True, slots=True)
class Browser:
    """One signed-in browser session."""

    key: str
    name: str
    system: str
    seen: int

    @property
    def id(self) -> str:
        """What the page calls this session: it opens nothing, and is not the session's hash."""
        return "web-" + hashlib.sha256(f"browser:{self.key}".encode()).hexdigest()[:16]


class BrowserSessions:
    """The part of the account store that lists browser sessions and ends one."""

    __slots__ = ()

    def _open(self) -> AbstractContextManager[sqlite3.Connection]:
        raise NotImplementedError

    def saw_browser(self, key: str, agent: str) -> None:
        """Remember which browser a session is, by name and system only."""
        name, system = browser_of(agent)
        with self._open() as db:
            db.execute(
                "INSERT INTO session_browser "
                "SELECT token, ?, ?, ? FROM email_session WHERE token = ? "
                "ON CONFLICT(token) DO UPDATE SET name = excluded.name, system = excluded.system "
                "WHERE name <> excluded.name OR system <> excluded.system",
                (name, system, int(time.time()), key),
            )

    def browsers(self, profile: str) -> list[Browser]:
        """List the browsers signed in to a profile, the most recently used first."""
        with self._open() as db:
            rows = db.execute(
                "SELECT s.token, COALESCE(b.name, ''), COALESCE(b.system, ''), "
                "COALESCE(b.seen, s.expires - ?) AS seen FROM email_session s "
                "JOIN email_account a ON a.principal = s.principal "
                "LEFT JOIN session_browser b ON b.token = s.token "
                "WHERE a.profile = ? AND s.expires > ? ORDER BY seen DESC, s.rowid DESC",
                (SESSION_IDLE, profile, int(time.time())),
            ).fetchall()
        return [Browser(str(row[0]), str(row[1]), str(row[2]), int(row[3])) for row in rows]

    def signs_in_as(self, principal: str, addresses: Iterable[str]) -> bool:
        """Say whether a Google account signs in with one of `addresses`, kept only as hashes."""
        with self._open() as db:
            row = db.execute(
                "SELECT email FROM email_account WHERE principal = ? AND provider = 'google'",
                (principal,),
            ).fetchone()
        return row is not None and row[0] in {
            hashlib.sha256(address.encode()).hexdigest() for address in addresses
        }

    def close(self, token: str) -> None:
        """Expire the browser's current session."""
        if token:
            self.close_key(hashlib.sha256(token.encode()).hexdigest())

    def close_key(self, key: str) -> None:
        """End one browser session, known by the hash of its cookie."""
        with self._open() as db:
            db.execute("DELETE FROM email_session WHERE token = ?", (key,))
