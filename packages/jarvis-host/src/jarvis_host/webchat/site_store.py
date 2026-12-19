"""Site hosting metadata for Jarvis Web (public and private links into a workspace folder).

Kept in `sites.sqlite3` beside the other webchat state. Each site is a folder inside one
account's workspace served at `https://…/sites/<site_id>/`; public sites serve anyone with the
unguessable link, private sites only the owner. Views are counted per day for the owner's Sites
view.
"""

from __future__ import annotations

import datetime as dt
import secrets
import sqlite3
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from time import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


SITE_ID = r"[A-Za-z0-9_-]{16,48}"
VISIBILITY = frozenset({"public", "private"})
BAD_VISIBILITY = "Visibility must be public or private."
NOT_FOUND = "Site not found."

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS site (
        site_id    TEXT PRIMARY KEY,
        profile    TEXT NOT NULL,
        rel        TEXT NOT NULL,
        title      TEXT NOT NULL,
        visibility TEXT NOT NULL,
        created    REAL NOT NULL,
        UNIQUE(profile, rel)
    )""",
    "CREATE INDEX IF NOT EXISTS site_owner ON site(profile)",
    """CREATE TABLE IF NOT EXISTS site_view (
        site_id TEXT NOT NULL REFERENCES site(site_id) ON DELETE CASCADE,
        day     INTEGER NOT NULL,
        views   INTEGER NOT NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS site_view_day ON site_view(site_id, day)",
)


class SiteError(ValueError):
    """The requested site cannot be found or changed."""


@dataclass(frozen=True, slots=True)
class Site:
    """One hosted folder and its sharing mode."""

    site_id: str
    profile: str
    rel: str
    title: str
    visibility: str
    created: float = 0.0


@dataclass(frozen=True, slots=True)
class SiteStore:
    """Persistent site records and per-day view counts (standard-library sqlite)."""

    db_path: Path

    @contextmanager
    def _open(self) -> Generator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            with suppress(OSError):
                self.db_path.chmod(0o600)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            for stmt in _SCHEMA:
                db.execute(stmt)
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    def create(self, *, profile: str, rel: str, title: str, visibility: str) -> Site:
        """Register a workspace folder, or return the existing site for `(profile, rel)`.

        Raises:
            SiteError: `visibility` is not public or private.
        """
        if visibility not in VISIBILITY:
            raise SiteError(BAD_VISIBILITY)
        site_id = secrets.token_urlsafe(24)
        created = time()
        with self._open() as db:
            existing = db.execute(
                "SELECT * FROM site WHERE profile = ? AND rel = ?",
                (profile, rel),
            ).fetchone()
            if existing is not None:
                return _row_to_site(existing)
            db.execute(
                "INSERT INTO site VALUES (?, ?, ?, ?, ?, ?)",
                (site_id, profile, rel, title, visibility, created),
            )
        return Site(site_id, profile, rel, title, visibility, created)

    def list_for(self, profile: str) -> tuple[Site, ...]:
        """Every site the account hosts, oldest first."""
        with self._open() as db:
            rows = db.execute(
                "SELECT * FROM site WHERE profile = ? ORDER BY created", (profile,)
            ).fetchall()
        return tuple(_row_to_site(row) for row in rows)

    def get(self, site_id: str) -> Site | None:
        """One site by its link identifier, or None."""
        with self._open() as db:
            row = db.execute("SELECT * FROM site WHERE site_id = ?", (site_id,)).fetchone()
        return None if row is None else _row_to_site(row)

    def owner(self, profile: str, site_id: str) -> Site:
        """One site only when it belongs to the account.

        Raises:
            SiteError: the site does not exist or belongs to another account.
        """
        site = self.get(site_id)
        if site is None or site.profile != profile:
            raise SiteError(NOT_FOUND)
        return site

    def update(
        self, site_id: str, *, visibility: str | None = None, title: str | None = None
    ) -> Site:
        """Change a site's visibility or title.

        Raises:
            SiteError: the site does not exist, or `visibility` is invalid.
        """
        with self._open() as db:
            current = db.execute("SELECT * FROM site WHERE site_id = ?", (site_id,)).fetchone()
            if current is None:
                raise SiteError(NOT_FOUND)
            if visibility is not None:
                if visibility not in VISIBILITY:
                    raise SiteError(BAD_VISIBILITY)
                db.execute(
                    "UPDATE site SET visibility = ? WHERE site_id = ?", (visibility, site_id)
                )
            if title is not None:
                db.execute("UPDATE site SET title = ? WHERE site_id = ?", (title, site_id))
            row = db.execute("SELECT * FROM site WHERE site_id = ?", (site_id,)).fetchone()
        return _row_to_site(row)

    def delete(self, site_id: str) -> None:
        """Forget a site and its view counts."""
        with self._open() as db:
            db.execute("DELETE FROM site_view WHERE site_id = ?", (site_id,))
            db.execute("DELETE FROM site WHERE site_id = ?", (site_id,))

    def note_view(self, site_id: str) -> None:
        """Count one visit for today."""
        with self._open() as db:
            db.execute(
                "INSERT INTO site_view VALUES (?, ?, 1)"
                " ON CONFLICT(site_id, day)"
                " DO UPDATE SET views = views + 1",
                (site_id, _today()),
            )

    def views_today(self, site_id: str) -> int:
        """How many times the site was visited today."""
        with self._open() as db:
            row = db.execute(
                "SELECT views FROM site_view WHERE site_id = ? AND day = ?", (site_id, _today())
            ).fetchone()
        return 0 if row is None else int(row["views"])


def _today() -> int:
    return dt.datetime.now(dt.UTC).date().toordinal()


def _row_to_site(row: sqlite3.Row) -> Site:
    return Site(
        row["site_id"],
        row["profile"],
        row["rel"],
        row["title"],
        row["visibility"],
        float(row["created"]),
    )
