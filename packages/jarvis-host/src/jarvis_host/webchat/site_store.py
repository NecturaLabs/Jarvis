"""Site hosting metadata for Jarvis Web (public and private links into a workspace folder).

Kept in `sites.sqlite3` beside the other webchat state. Each site is a folder inside one
account's workspace served at `https://…/sites/<site_id>/`; public sites serve anyone with the
unguessable link, private sites only the owner. Views are counted per day for the owner's Sites
view.
"""

from __future__ import annotations

import datetime as dt
import json
import secrets
import sqlite3
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from time import time
from typing import TYPE_CHECKING

from jarvis import contract
from jarvis_host.webchat.waldb import write_ahead

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path


SITE_ID = r"[A-Za-z0-9_-]{16,48}"
SAID = contract.TEXTS["sites"]
VISIBILITY = frozenset(contract.CHOICES["site_visibility"])
BAD_VISIBILITY = "Visibility must be public or private."
DEFAULT_TTL_HOURS: int = contract.LIMITS["site"]["hours_default"]
MIN_TTL_HOURS: int = contract.LIMITS["site"]["hours_min"]
MAX_TTL_HOURS: int = contract.LIMITS["site"]["hours_max"]
BAD_TTL = SAID["hours"].format(least=MIN_TTL_HOURS, most=MAX_TTL_HOURS)
NOT_FOUND = SAID["missing"]

MAX_STORAGE: int = contract.LIMITS["site"]["account_bytes"]
_SELECT = """SELECT site.*, coalesce(head.version,0) AS version,
    coalesce(head.previous,0) AS previous, coalesce(head.revision,0) AS revision,
    coalesce(head.updated,0) AS updated
    FROM site LEFT JOIN head USING(site_id)"""
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS site_turn(
        profile TEXT NOT NULL, run TEXT NOT NULL, started REAL NOT NULL,
        snapshot TEXT NOT NULL, claimed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(profile,run)
    )""",
    """CREATE TABLE IF NOT EXISTS head (
        site_id TEXT PRIMARY KEY REFERENCES site(site_id) ON DELETE CASCADE,
        version INTEGER NOT NULL, previous INTEGER NOT NULL, revision INTEGER NOT NULL,
        updated REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS asset (
        site_id TEXT REFERENCES site(site_id) ON DELETE CASCADE,
        version INTEGER NOT NULL, path TEXT NOT NULL, data BLOB NOT NULL,
        PRIMARY KEY(site_id, version, path)
    )""",
    """CREATE TABLE IF NOT EXISTS site (
        site_id    TEXT PRIMARY KEY,
        profile    TEXT NOT NULL,
        rel        TEXT NOT NULL,
        title      TEXT NOT NULL,
        visibility TEXT NOT NULL,
        created    REAL NOT NULL,
        expires    REAL NOT NULL DEFAULT 0,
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


class SiteConflictError(SiteError):
    """The existing site differs from the requested one."""


@dataclass(frozen=True, slots=True)
class Site:
    """One hosted folder and its sharing mode."""

    site_id: str
    profile: str
    rel: str
    title: str
    visibility: str
    created: float = 0.0
    version: int = 0
    previous: int = 0
    revision: int = 0
    updated: float = 0.0
    expires: float = 0.0

    def expired(self, now: float | None = None) -> bool:
        """Whether this site's serving window has elapsed."""
        return self.expires > 0 and (time() if now is None else now) >= self.expires


def validate_ttl_hours(value: object) -> float:
    """Validate serving duration in hours (1 to 72).

    Raises:
        SiteError: `value` is not a finite number inside [1, 72].
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SiteError(BAD_TTL)
    hours = float(value)
    if not (MIN_TTL_HOURS <= hours <= MAX_TTL_HOURS):
        raise SiteError(BAD_TTL)
    return hours


@dataclass(frozen=True, slots=True)
class SiteStore:
    """Persistent site records and per-day view counts (standard-library sqlite)."""

    db_path: Path
    verify: Callable[[Site, bytes, sqlite3.Connection], None] | None = None
    probe: sqlite3.Connection | None = None

    def prepare(self) -> None:
        """Make the tables, for a program that never makes them itself."""
        with self._open():
            pass

    def start(
        self, profile: str, run: str, rows: list[dict[str, object]], *, recovering: bool
    ) -> list[dict[str, object]]:
        """Pin the starting inventory outside the worker. Missing recovery state cannot publish."""
        with self._open() as db:
            db.execute("DELETE FROM site_turn WHERE started < ?", (time() - 7 * 86400,))
            if not recovering:
                db.execute(
                    "INSERT OR IGNORE INTO site_turn VALUES (?,?,?,?,0)",
                    (profile, run, time(), json.dumps(rows)),
                )
            row = db.execute(
                "SELECT snapshot FROM site_turn WHERE profile=? AND run=?", (profile, run)
            ).fetchone()
            return json.loads(row[0]) if row else []

    def claimed(self, profile: str, run: str) -> bool:
        """Whether a run has begun to change a site."""
        asked = "SELECT 1 FROM site_turn WHERE profile=? AND run=? AND claimed=1"
        with self._open() as db:
            return db.execute(asked, (profile, run)).fetchone() is not None

    def claim(self, profile: str, run: str) -> bool:
        """Reserve one attempt before applying it. Recovery cannot repeat an uncertain effect."""
        with self._open() as db:
            return (
                db.execute(
                    "UPDATE site_turn SET claimed=1 WHERE profile=? AND run=? AND claimed=0",
                    (profile, run),
                ).rowcount
                == 1
            )

    @contextmanager
    def _open(self) -> Generator[sqlite3.Connection]:
        if self.probe is not None:
            yield self.probe
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            with suppress(OSError):
                self.db_path.chmod(0o600)
            write_ahead(db)
            db.execute("PRAGMA foreign_keys=ON")
            for stmt in _SCHEMA:
                db.execute(stmt)
            cols = {row["name"] for row in db.execute("PRAGMA table_info(site)").fetchall()}
            if "expires" not in cols:
                db.execute("ALTER TABLE site ADD COLUMN expires REAL NOT NULL DEFAULT 0")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    def create(  # ruff: ignore[too-many-parameters] - keyword-only release options
        self,
        *,
        profile: str,
        rel: str,
        title: str,
        visibility: str,
        files: dict[str, bytes] | None = None,
        cancelled: Callable[[], bool] | None = None,
        new_only: bool = False,
        ttl_hours: float | None = None,
    ) -> Site:
        """Register a workspace folder, or return the existing site for `(profile, rel)`.

        Raises:
            SiteConflictError: the folder already has a different site.
            SiteError: `visibility` is not public or private, or `ttl_hours` is out of range.
        """
        if visibility not in VISIBILITY:
            raise SiteError(BAD_VISIBILITY)
        ttl = validate_ttl_hours(DEFAULT_TTL_HOURS if ttl_hours is None else ttl_hours)
        site_id = secrets.token_urlsafe(24)
        created = time()
        expires = created + ttl * 3600
        with self._open() as db:
            existing = db.execute(
                _SELECT + " WHERE profile = ? AND rel = ?",
                (profile, rel),
            ).fetchone()
            if existing is not None:
                if new_only or existing["visibility"] != visibility or existing["title"] != title:
                    raise SiteConflictError(SAID["taken"].format(visibility=existing["visibility"]))
                return _row_to_site(existing)
            db.execute(
                "INSERT INTO site (site_id, profile, rel, title, visibility, created, expires) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (site_id, profile, rel, title, visibility, created, expires),
            )
            initial = Site(site_id, profile, rel, title, visibility, created, expires=expires)
            if files is None:
                return initial
            return self._switch(db, initial, files, rollback=False, cancelled=cancelled)

    def _switch(  # ruff: ignore[too-many-parameters] - internal state transition options
        self,
        db: sqlite3.Connection,
        current: Site,
        files: dict[str, bytes] | None,
        *,
        rollback: bool,
        cancelled: Callable[[], bool] | None,
        resume: bool = False,
    ) -> Site:
        key = current.site_id
        revision = current.revision + 1
        version, previous = current.version, current.previous
        updated = current.updated
        if rollback:
            if not previous:
                raise SiteError(SAID["no_earlier"])
            version, previous = previous, version
            updated = time()
        elif files is not None:
            if not files.get("index.html"):
                raise SiteError(SAID["empty"])
            previous, version = version, revision
            db.execute("DELETE FROM asset WHERE site_id=? AND version<>?", (key, previous))
            used = db.execute(
                "SELECT coalesce(sum(length(data)),0) FROM asset JOIN site USING(site_id) "
                "WHERE profile=?",
                (current.profile,),
            ).fetchone()[0]
            if used + sum(map(len, files.values())) > MAX_STORAGE:
                raise SiteError(SAID["full"])
            db.executemany(
                "INSERT INTO asset VALUES (?,?,?,?)",
                ((key, version, path, data) for path, data in files.items()),
            )
            updated = time()
        db.execute(
            "INSERT OR REPLACE INTO head VALUES (?,?,?,?,?)",
            (key, version, previous, revision, updated),
        )
        row = _row_to_site(db.execute(_SELECT + " WHERE site_id=?", (key,)).fetchone())
        if version:
            live = db.execute(
                "SELECT data FROM asset WHERE site_id=? AND version=? AND path='index.html'",
                (key, row.version),
            ).fetchone()
            if not live or not live[0] or (files and live[0] != files["index.html"]):
                raise SiteError(SAID["unverified"])
            published = current.visibility == "private" and row.visibility == "public"
            needs_verify = bool(files or rollback or resume) or published
            if self.verify and needs_verify:
                self.verify(row, live[0], db)
        if cancelled and cancelled():
            raise SiteError(SAID["cancelled"])
        return row

    def asset(self, record: Site, path: str) -> bytes | None:
        """Serve only a release that still has the checked audience and revision."""
        with self._open() as db:
            row = db.execute(
                "SELECT data FROM asset JOIN head USING(site_id,version) "
                "WHERE site_id=? AND revision=? AND path=?",
                (record.site_id, record.revision, path),
            ).fetchone()
            return row[0] if row else None

    def counts(self, profile: str) -> dict[str, int]:
        """Daily page requests for all sites in one account."""
        with self._open() as db:
            return dict(
                db.execute(
                    "SELECT site_id,views FROM site_view JOIN site USING(site_id) "
                    "WHERE profile=? AND day=?",
                    (profile, _today()),
                )
            )

    def list_for(self, profile: str) -> tuple[Site, ...]:
        """Every site the account hosts, oldest first."""
        with self._open() as db:
            rows = db.execute(
                _SELECT + " WHERE profile = ? ORDER BY created", (profile,)
            ).fetchall()
        return tuple(_row_to_site(row) for row in rows)

    def get(self, site_id: str) -> Site | None:
        """One site by its link identifier, or None."""
        with self._open() as db:
            row = db.execute(_SELECT + " WHERE site_id = ?", (site_id,)).fetchone()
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

    def update(  # ruff: ignore[too-many-parameters] - keyword-only release options
        self,
        site_id: str,
        *,
        visibility: str | None = None,
        title: str | None = None,
        expected: int | None = None,
        files: dict[str, bytes] | None = None,
        rollback: bool = False,
        resume: bool = False,
        ttl_hours: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Site:
        """Change a site's visibility, title, release or serving duration.

        Raises:
            SiteConflictError: another update won.
            SiteError: the site does not exist, or an argument is invalid.
        """
        with self._open() as db:
            current = db.execute(_SELECT + " WHERE site_id = ?", (site_id,)).fetchone()
            if current is None:
                raise SiteError(NOT_FOUND)
            if expected is not None and current["revision"] != expected:
                raise SiteConflictError(SAID["changed"])
            if resume and not current["version"]:
                raise SiteError(SAID["nothing_to_resume"])
            if visibility is not None:
                if visibility not in VISIBILITY:
                    raise SiteError(BAD_VISIBILITY)
                db.execute(
                    "UPDATE site SET visibility = ? WHERE site_id = ?", (visibility, site_id)
                )
            if title is not None:
                db.execute("UPDATE site SET title = ? WHERE site_id = ?", (title, site_id))
            # New content keeps the time already chosen. An expired site gets the default time.
            changed = files is not None or rollback
            running = current["expires"] > time()
            if resume or ttl_hours is not None or (changed and not running):
                ttl = validate_ttl_hours(DEFAULT_TTL_HOURS if ttl_hours is None else ttl_hours)
                db.execute(
                    "UPDATE site SET expires = ? WHERE site_id = ?",
                    (time() + ttl * 3600, site_id),
                )
            return self._switch(
                db,
                _row_to_site(current),
                files,
                rollback=rollback,
                resume=resume,
                cancelled=cancelled,
            )

    def delete(
        self,
        site_id: str,
        *,
        expected: int | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        """Forget a site, its releases and its view counts.

        Raises:
            SiteConflictError: another update won.
        """
        with self._open() as db:
            row = db.execute(_SELECT + " WHERE site_id=?", (site_id,)).fetchone()
            if expected is not None and (not row or row["revision"] != expected):
                raise SiteConflictError(SAID["changed_stop"])
            db.execute("DELETE FROM site WHERE site_id = ?", (site_id,))
            if cancelled and cancelled():
                raise SiteConflictError("Hosting cancellation received.")

    def note_view(self, site_id: str) -> None:
        """Count one visit for today."""
        with self._open() as db:
            db.execute(
                "INSERT INTO site_view SELECT site_id, ?, 1 FROM site WHERE site_id=?"
                " ON CONFLICT(site_id, day)"
                " DO UPDATE SET views = views + 1",
                (_today(), site_id),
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
        row["version"],
        row["previous"],
        row["revision"],
        row["updated"],
        float(row["expires"]),
    )
