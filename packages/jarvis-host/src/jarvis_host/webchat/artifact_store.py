"""Artifact sharing metadata and isolated view-only sessions (ADR 0061).

Kept in `artifacts.sqlite3` beside the web chat's state, completely separate from `access.sqlite3`.
A view-only session (`jarvis-viewer` cookie) authenticates a visitor ONLY for shared artifacts
whose per-artifact whitelist includes their verified Google email or Discord ID; it never grants
Jarvis web chat access or passes `AuthStore.session`.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from itertools import starmap
from typing import TYPE_CHECKING, Literal, get_args

from jarvis import contract
from jarvis.artifacts import validate_artifact_path
from jarvis_host.webchat.auth import DISCORD, EMAIL, MAX_EMAIL, TOKEN
from jarvis_host.webchat.waldb import write_ahead

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

ShareMode = Literal["private", "public", "whitelist"]
SHARE_MODES: tuple[ShareMode, ...] = get_args(ShareMode)
ViewerProvider = Literal["google", "discord"]
VIEWER_COOKIE = "jarvis-viewer"
VIEWER_AGE = 7 * 86_400
ARTIFACT_ID = re.compile(r"[A-Za-z0-9_-]{16,48}")
TEXTS = contract.TEXTS["artifacts"]
MAX_WHITELIST: int = contract.LIMITS["artifact"]["people"]
MAX_TITLE: int = contract.LIMITS["artifact"]["title_characters"]

_SCHEMA = (
    (
        "CREATE TABLE IF NOT EXISTS artifact_share ("
        "id TEXT PRIMARY KEY, "
        "profile TEXT NOT NULL, "
        "path TEXT NOT NULL, "
        "title TEXT NOT NULL DEFAULT '', "
        "mode TEXT NOT NULL DEFAULT 'private', "
        "created_at REAL NOT NULL, "
        "updated_at REAL NOT NULL, "
        "UNIQUE(profile, path))"
    ),
    (
        "CREATE TABLE IF NOT EXISTS artifact_content ("
        "artifact_id TEXT PRIMARY KEY REFERENCES artifact_share(id) ON DELETE CASCADE, "
        "digest TEXT NOT NULL)"
    ),
    (
        "CREATE TABLE IF NOT EXISTS artifact_whitelist ("
        "artifact_id TEXT NOT NULL REFERENCES artifact_share(id) ON DELETE CASCADE, "
        "provider TEXT NOT NULL, "
        "target TEXT NOT NULL, "
        "added_at REAL NOT NULL, "
        "PRIMARY KEY (artifact_id, provider, target))"
    ),
    (
        "CREATE TABLE IF NOT EXISTS viewer_session ("
        "token_hash TEXT PRIMARY KEY, "
        "provider TEXT NOT NULL, "
        "email TEXT NOT NULL DEFAULT '', "
        "discord_id TEXT NOT NULL DEFAULT '', "
        "name TEXT NOT NULL DEFAULT '', "
        "expires INTEGER NOT NULL)"
    ),
    # Since when only reports that our code builds are shown as pages (ADR 0085).
    "CREATE TABLE IF NOT EXISTS built_since (at REAL NOT NULL)",
)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def normalize_target(provider: str, raw: str) -> tuple[ViewerProvider, str]:
    """Validate and normalize one per-artifact whitelist entry (Google email or Discord ID).

    Raises:
        ValueError: the provider or account identifier is invalid.
    """
    cleaned = raw.strip()
    if provider == "google":
        lowered = cleaned.lower()
        if len(lowered) > MAX_EMAIL or not EMAIL.fullmatch(lowered):
            raise ValueError(TEXTS["google"])
        return "google", lowered
    if provider == "discord":
        if not DISCORD.fullmatch(cleaned):
            raise ValueError(TEXTS["discord"])
        return "discord", cleaned
    raise ValueError(TEXTS["provider"])


@dataclass(frozen=True, slots=True)
class WhitelistEntry:
    """One allowed Google email or Discord ID on a shared artifact."""

    provider: ViewerProvider
    target: str

    def entry(self) -> dict[str, str]:
        """Serialize for the owner's share panel."""
        return {"provider": self.provider, "target": self.target}


@dataclass(frozen=True, slots=True)
class ArtifactShare:
    """Sharing settings for one workspace artifact."""

    id: str
    profile: str
    path: str
    title: str
    mode: ShareMode
    whitelist: tuple[WhitelistEntry, ...]
    created_at: float
    updated_at: float

    def entry(self) -> dict[str, object]:
        """Serialize for the owner's artifact manager."""
        return {
            "id": self.id,
            "path": self.path,
            "title": self.title,
            "mode": self.mode,
            "share_url": f"/a/{self.id}" if self.mode != "private" else "",
            "whitelist": [item.entry() for item in self.whitelist],
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class ViewerIdentity:
    """An isolated view-only viewer verified through Google or Discord."""

    provider: ViewerProvider
    email: str = ""
    discord_id: str = ""
    name: str = ""

    def matches(self, whitelist: tuple[WhitelistEntry, ...]) -> bool:
        """Return whether this viewer matches any entry on `whitelist`."""
        for item in whitelist:
            if (
                item.provider == "google"
                and self.provider == "google"
                and self.email
                and item.target == self.email.lower()
            ):
                return True
            if (
                item.provider == "discord"
                and self.provider == "discord"
                and self.discord_id
                and item.target == self.discord_id
            ):
                return True
        return False


def can_view(
    share: ArtifactShare,
    *,
    owner_profile: str = "",
    web_discord: str = "",
    viewer: ViewerIdentity | None = None,
) -> bool:
    """Decide whether a request may read `share` (read-only viewer access check)."""
    if (owner_profile and owner_profile == share.profile) or share.mode == "public":
        return True
    if share.mode != "whitelist":
        return False
    return (viewer is not None and viewer.matches(share.whitelist)) or bool(
        web_discord
        and any(
            item.provider == "discord" and item.target == web_discord for item in share.whitelist
        )
    )


@dataclass(frozen=True, slots=True)
class Publication:
    """The title and fingerprint of the exact content approved for sharing."""

    title: str | None = None
    digest: str = ""


@dataclass(frozen=True, slots=True)
class ArtifactStore:
    """Persistence for artifact sharing rules and isolated view-only sessions."""

    file: Path
    clock: Callable[[], float] = time.time

    def prepare(self) -> None:
        """Make the file and its tables when they are missing."""
        with self._open():
            pass

    @contextmanager
    def _open(self) -> Generator[sqlite3.Connection]:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.file, timeout=10, isolation_level=None)
        try:
            with suppress(OSError):
                self.file.chmod(0o600)
            write_ahead(db)
            db.execute("PRAGMA foreign_keys=ON")
            for stmt in _SCHEMA:
                db.execute(stmt)
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "INSERT INTO built_since SELECT ? WHERE NOT EXISTS (SELECT 1 FROM built_since)",
                    (self.clock(),),
                )
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    def since(self) -> float:
        """Return when this version first opened the file: HTML from before is shown as it was."""
        with self._open() as db:
            return float(db.execute("SELECT min(at) FROM built_since").fetchone()[0])

    @staticmethod
    def _load_whitelist(db: sqlite3.Connection, artifact_id: str) -> tuple[WhitelistEntry, ...]:
        rows = db.execute(
            "SELECT provider, target FROM artifact_whitelist WHERE artifact_id = ? "
            "ORDER BY provider, target",
            (artifact_id,),
        ).fetchall()
        return tuple(WhitelistEntry(row[0], row[1]) for row in rows)

    def _hydrate(self, db: sqlite3.Connection, row: tuple[object, ...]) -> ArtifactShare:
        artifact_id = str(row[0])
        mode_raw = str(row[4])
        mode: ShareMode = (
            mode_raw if mode_raw in SHARE_MODES else "private"  # type: ignore[assignment]
        )
        return ArtifactShare(
            id=artifact_id,
            profile=str(row[1]),
            path=str(row[2]),
            title=str(row[3]),
            mode=mode,
            whitelist=self._load_whitelist(db, artifact_id),
            created_at=float(str(row[5])),
            updated_at=float(str(row[6])),
        )

    def ensure(self, profile: str, path: str, *, title: str = "") -> ArtifactShare:
        """Return the share record for `(profile, path)`, creating a private one if absent."""
        validate_artifact_path(path)
        now = self.clock()
        with self._open() as db:
            found = db.execute(
                "SELECT id, profile, path, title, mode, created_at, updated_at "
                "FROM artifact_share WHERE profile = ? AND path = ?",
                (profile, path),
            ).fetchone()
            if found is not None:
                return self._hydrate(db, found)
            artifact_id = secrets.token_urlsafe(18)
            clean_title = title.strip()[:MAX_TITLE]
            db.execute(
                "INSERT INTO artifact_share "
                "(id, profile, path, title, mode, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'private', ?, ?)",
                (artifact_id, profile, path, clean_title, now, now),
            )
            return ArtifactShare(artifact_id, profile, path, clean_title, "private", (), now, now)

    def get_by_id(self, artifact_id: str) -> ArtifactShare | None:
        """Look up one artifact share by its opaque public ID."""
        if not ARTIFACT_ID.fullmatch(artifact_id):
            return None
        with self._open() as db:
            found = db.execute(
                "SELECT id, profile, path, title, mode, created_at, updated_at "
                "FROM artifact_share WHERE id = ?",
                (artifact_id,),
            ).fetchone()
            return self._hydrate(db, found) if found is not None else None

    def get_by_path(self, profile: str, path: str) -> ArtifactShare | None:
        """Look up one artifact share owned by `profile` at `path`."""
        with self._open() as db:
            found = db.execute(
                "SELECT id, profile, path, title, mode, created_at, updated_at "
                "FROM artifact_share WHERE profile = ? AND path = ?",
                (profile, path),
            ).fetchone()
            return self._hydrate(db, found) if found is not None else None

    def for_profile(self, profile: str) -> dict[str, ArtifactShare]:
        """Return all share records owned by `profile`, keyed by workspace path."""
        with self._open() as db:
            rows = db.execute(
                "SELECT id, profile, path, title, mode, created_at, updated_at "
                "FROM artifact_share WHERE profile = ?",
                (profile,),
            ).fetchall()
            return {str(row[2]): self._hydrate(db, row) for row in rows}

    def set_share(
        self,
        profile: str,
        path: str,
        *,
        mode: str,
        whitelist: list[tuple[str, str]] | None = None,
        publication: Publication = Publication(),
    ) -> ArtifactShare:
        """Update sharing mode and optional per-artifact whitelist for one owned artifact.

        Raises:
            ValueError: `path`, `mode`, or a whitelist entry is invalid, or whitelist is too large.
        """
        validate_artifact_path(path)
        title = publication.title
        if mode not in SHARE_MODES:
            raise ValueError(TEXTS["mode"])
        cleaned_list: list[tuple[ViewerProvider, str]] | None = None
        if whitelist is not None:
            if len(whitelist) > MAX_WHITELIST:
                raise ValueError(TEXTS["many"].format(most=MAX_WHITELIST))
            cleaned_list = list(dict.fromkeys(starmap(normalize_target, whitelist)))
        now = self.clock()
        with self._open() as db:
            found = db.execute(
                "SELECT id, title FROM artifact_share WHERE profile = ? AND path = ?",
                (profile, path),
            ).fetchone()
            if found is None:
                artifact_id = secrets.token_urlsafe(18)
                new_title = (title or "").strip()[:MAX_TITLE]
                db.execute(
                    "INSERT INTO artifact_share "
                    "(id, profile, path, title, mode, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (artifact_id, profile, path, new_title, mode, now, now),
                )
            else:
                artifact_id = str(found[0])
                new_title = str(found[1]) if title is None else title.strip()[:MAX_TITLE]
                db.execute(
                    "UPDATE artifact_share SET mode = ?, title = ?, updated_at = ? WHERE id = ?",
                    (mode, new_title, now, artifact_id),
                )
            db.execute(
                "INSERT OR REPLACE INTO artifact_content (artifact_id, digest) VALUES (?, ?)",
                (artifact_id, publication.digest),
            )
            if cleaned_list is not None:
                db.execute("DELETE FROM artifact_whitelist WHERE artifact_id = ?", (artifact_id,))
                db.executemany(
                    "INSERT INTO artifact_whitelist (artifact_id, provider, target, added_at) "
                    "VALUES (?, ?, ?, ?)",
                    [(artifact_id, prov, target, now) for prov, target in cleaned_list],
                )
            row = db.execute(
                "SELECT id, profile, path, title, mode, created_at, updated_at "
                "FROM artifact_share WHERE id = ?",
                (artifact_id,),
            ).fetchone()
            return self._hydrate(db, row)

    def matches_content(self, share: ArtifactShare, content: bytes) -> bool:
        """Never publish a replacement file through an earlier grant for the same path."""
        with self._open() as db:
            row = db.execute(
                "SELECT digest FROM artifact_content JOIN artifact_share ON artifact_id = id "
                "WHERE id = ? AND mode = ? AND updated_at = ?",
                (share.id, share.mode, share.updated_at),
            ).fetchone()
        return row is not None and row[0] == hashlib.sha256(content).hexdigest()

    def remove(self, profile: str, path: str) -> None:
        """Delete any share record and whitelist for `(profile, path)`."""
        with self._open() as db:
            db.execute("DELETE FROM artifact_share WHERE profile = ? AND path = ?", (profile, path))

    def grant_viewer(
        self,
        provider: ViewerProvider,
        *,
        email: str = "",
        discord_id: str = "",
        name: str = "",
    ) -> str:
        """Create an isolated view-only session token (never grants Jarvis web chat access)."""
        raw = secrets.token_urlsafe(32)
        expires = int(self.clock()) + VIEWER_AGE
        with self._open() as db:
            db.execute("DELETE FROM viewer_session WHERE expires <= ?", (int(self.clock()),))
            db.execute(
                "INSERT INTO viewer_session "
                "(token_hash, provider, email, discord_id, name, expires) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    _digest(raw),
                    provider,
                    email.strip().lower(),
                    discord_id.strip(),
                    name[:120],
                    expires,
                ),
            )
        return raw

    def viewer_session(self, token: str) -> ViewerIdentity | None:
        """Return the view-only viewer identity for `token`, or None when missing/expired."""
        if not TOKEN.fullmatch(token):
            return None
        now = int(self.clock())
        with self._open() as db:
            row = db.execute(
                "SELECT provider, email, discord_id, name FROM viewer_session "
                "WHERE token_hash = ? AND expires > ?",
                (_digest(token), now),
            ).fetchone()
        if row is None:
            return None
        provider: ViewerProvider = "google" if row[0] == "google" else "discord"
        return ViewerIdentity(provider=provider, email=row[1], discord_id=row[2], name=row[3])

    def close_viewer(self, token: str) -> None:
        """Revoke one view-only session token."""
        if not TOKEN.fullmatch(token):
            return
        with self._open() as db:
            db.execute("DELETE FROM viewer_session WHERE token_hash = ?", (_digest(token),))
