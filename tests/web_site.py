"""What a test's Jarvis Web is served with, and the files of its accounts as a test fills them.

The product has these in Rust alone (`host-rs/accounts`, `host-rs/web/src/store`). The tables are
those of `contracts/accounts.json`, which the program makes, too.
"""

import hashlib
import secrets
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from itertools import starmap
from typing import TYPE_CHECKING, ClassVar, Final

from web_accounts import Accounts, Use

from jarvis import contract
from jarvis.config import ResearchConfig, TestersConfig, ToolsConfig

if TYPE_CHECKING:
    import os
    from collections.abc import Generator, Mapping
    from pathlib import Path

    from jarvis_host.webchat.chat import ChatService

TERMS_VERSION: Final[str] = contract.page()["terms"]
SESSION_COOKIE: Final = "jarvis-chat"
COMPLETIONS, MODELS, USAGE = (
    f"/gateway/v1/{name}" for name in ("chat/completions", "models", "usage")
)
REFRESH_GRANT: Final = "refresh_token"
DAY_S: Final = 24 * 3600
READS: Final = (sys.executable, "-I", "-m", "jarvis_host.reader")
_LIMITS: Final = contract.LIMITS
MAX_COMPUTERS: Final[int] = _LIMITS["computer"]["per_account"]
MAX_QUEUED: Final[int] = _LIMITS["queue"]["chat"]
MAX_PENDING_IMAGES: Final[int] = _LIMITS["picture"]["waiting"]
UPLOADS_PER_WINDOW: Final[int] = _LIMITS["picture"]["uploads"]
MAX_STORAGE: Final[int] = _LIMITS["site"]["account_bytes"]
MAX_CALL_BODY: Final[int] = _LIMITS["model_call"]["bytes"]
MAX_BODY: Final[int] = _LIMITS["json_body"]["bytes"]
MAX_PREVIEW_BYTES: Final = 131_072
MAX_EDIT_BYTES: Final = MAX_PREVIEW_BYTES
MAX_EDIT_BODY: Final = MAX_EDIT_BYTES * 2 + 4096
MAX_DOCUMENT_BODY: Final[int] = 4 * ((_LIMITS["document"]["bytes"] + 2) // 3) + 4096
MAX_UPLOAD_BYTES: Final = 50 * 1024 * 1024


def queue_file(root: Path) -> Path:
    """Return where the queue of the profile in `root` is kept."""
    return root.parent.parent / "queues" / f"{root.name}.json"


def spotify_path(root: Path) -> Path:
    """Return where the Spotify login of the profile in `root` is kept."""
    return root / "state" / "jarvis" / "spotify-token.json"


def fingerprint(files: Mapping[str, bytes]) -> str:
    """Return the name of a build with these files, as Python's worker made it, too."""
    digest = hashlib.sha256()
    for path, data in sorted(files.items()):
        digest.update(path.encode() + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def file_revision(info: os.stat_result) -> str:
    """Return the name of a file as it is now, for a change that must not undo another."""
    fields = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return hashlib.sha256(":".join(map(str, fields)).encode()).hexdigest()


def digest(value: str) -> str:
    """Return what is kept of a token."""
    return hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def opened(file: Path, what: str) -> Generator[sqlite3.Connection]:
    """Open one of the site's files, which is made with its tables when it is missing."""
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(file, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA foreign_keys = ON")
        for statement in contract.accounts()[what]["tables"]:
            db.execute(statement)
        with db:
            yield db
    finally:
        db.close()


@dataclass(frozen=True)
class SignIn:
    """An app at a provider, whose addresses a test may put another in the place of."""

    client_id: str
    client_secret: str
    redirect_uri: str
    store: Accounts
    exchange_url: ClassVar[str] = "https://provider.invalid/token"


class DiscordAuth(SignIn):
    """Sign-in with Discord."""

    user_url: ClassVar[str] = "https://provider.invalid/me"


class GoogleAuth(SignIn):
    """Sign-in with Google."""

    callback: ClassVar[str] = "/auth/google/callback"


@dataclass(frozen=True)
class SpotifyLink:
    """The app that accounts link at Spotify, and the address of a test's own Spotify."""

    client_id: str
    stand_in: str = ""


@dataclass(frozen=True)
class Research:
    """The look-ups of computers: the owner's settings, and the tools that are switched off."""

    research: ResearchConfig = field(default_factory=ResearchConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    denied: frozenset[str] = frozenset()
    command: tuple[str, ...] = READS


@dataclass(frozen=True)
class Consent:
    """Who accepted the terms."""

    file: Path

    def accept(self, profile: str, version: str) -> None:
        with opened(self.file, "consent") as db:
            values = (profile, version, int(time.time()))
            db.execute("INSERT INTO consent VALUES (?, ?, ?) ON CONFLICT DO NOTHING", values)

    def accepted(self, profile: str) -> bool:
        with opened(self.file, "consent") as db:
            asked = "SELECT 1 FROM consent WHERE profile = ? AND version = ?"
            return db.execute(asked, (profile, TERMS_VERSION)).fetchone() is not None


@dataclass(frozen=True)
class Computer:
    """A computer that is signed in."""

    id: str
    profile: str
    name: str


@dataclass(frozen=True)
class Tokens:
    """What a computer that signed in was given."""

    access: str
    refresh: str
    device: str


@dataclass(frozen=True)
class Computers:
    """The computers that are signed in."""

    file: Path

    def prepare(self) -> None:
        with opened(self.file, "devices"):
            pass

    def sign_in(
        self, profile: str, name: str = "laptop", system: str = "Linux", version: str = "1.0"
    ) -> Tokens:
        """Sign a computer in, as its owner allowed it on the page a moment ago."""
        tokens = Tokens(secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_hex(8))
        now, soon = int(time.time()), int(time.time()) + 30 * DAY_S
        row = (
            tokens.device,
            profile,
            name,
            system,
            version,
            now,
            now,
            digest(tokens.refresh),
            f"new:{secrets.token_hex(8)}",  # its access tokens were not renewed yet
            soon,
        )
        names = (
            "id, profile, name, system, version, created, seen, refresh, previous, refresh_expires"
        )
        with opened(self.file, "devices") as db:
            db.execute(f"INSERT INTO computer ({names}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
            until = now + contract.LIMITS["device_code"]["token_s"]
            db.execute(
                "INSERT INTO access VALUES (?, ?, ?)", (digest(tokens.access), tokens.device, until)
            )
        return tokens

    def computers(self, profile: str) -> list[Computer]:
        with opened(self.file, "devices") as db:
            asked = "SELECT id, profile, name FROM computer WHERE profile = ? ORDER BY seen DESC"
            return list(starmap(Computer, db.execute(asked, (profile,))))

    def knows(self, access: str) -> bool:
        """Whether an access token is one of a computer that is still signed in."""
        with opened(self.file, "devices") as db:
            asked = "SELECT 1 FROM access WHERE token = ? AND expires > ?"
            return db.execute(asked, (digest(access), int(time.time()))).fetchone() is not None

    def revoke(self, computer: str) -> bool:
        with opened(self.file, "devices") as db:
            return db.execute("DELETE FROM computer WHERE id = ?", (computer,)).rowcount == 1


@dataclass(frozen=True)
class Share:
    """An artifact as it is shared."""

    id: str
    profile: str
    path: str
    title: str
    mode: str
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class Artifacts:
    """The artifacts that accounts shared."""

    file: Path

    def prepare(self) -> None:
        with opened(self.file, "artifacts"):
            pass

    def _get(self, where: str, *values: str) -> Share | None:
        names = ", ".join(one.name for one in fields(Share))
        with opened(self.file, "artifacts") as db:
            row = db.execute(f"SELECT {names} FROM artifact_share WHERE {where}", values).fetchone()
        return None if row is None else Share(*row)

    def get_by_id(self, key: str) -> Share | None:
        return self._get("id = ?", key)

    def get_by_path(self, profile: str, path: str) -> Share | None:
        return self._get("profile = ? AND path = ?", profile, path)

    def matches_content(self, share: Share, content: bytes) -> bool:
        """Whether this is what the account shared, and not another file at the same path."""
        with opened(self.file, "artifacts") as db:
            asked = "SELECT digest FROM artifact_content WHERE artifact_id = ?"
            row = db.execute(asked, (share.id,)).fetchone()
        return row is not None and row[0] == hashlib.sha256(content).hexdigest()


@dataclass(frozen=True)
class Hosted:
    """A site that an account serves."""

    site_id: str
    profile: str
    rel: str
    title: str
    visibility: str
    created: float
    expires: float
    version: int
    previous: int
    revision: int
    updated: float


@dataclass(frozen=True)
class Sites:
    """The sites that accounts serve."""

    db_path: Path

    def prepare(self) -> None:
        with opened(self.db_path, "sites"):
            pass

    @staticmethod
    def _rows(db: sqlite3.Connection, where: str, value: str) -> list[Hosted]:
        names = ("version", "previous", "revision", "updated")
        head = ", ".join(f"coalesce(head.{name}, 0) AS {name}" for name in names)
        asked = f"SELECT site.*, {head} FROM site LEFT JOIN head USING (site_id) WHERE {where} = ?"
        return [Hosted(**row) for row in db.execute(f"{asked} ORDER BY created", (value,))]

    def get(self, key: str) -> Hosted | None:
        with opened(self.db_path, "sites") as db:
            return next(iter(self._rows(db, "site_id", key)), None)

    def list_for(self, profile: str) -> list[Hosted]:
        with opened(self.db_path, "sites") as db:
            return self._rows(db, "profile", profile)

    def create(  # ruff: ignore[too-many-parameters] - what a test may choose
        self,
        profile: str,
        rel: str,
        title: str,
        visibility: str,
        *,
        files: Mapping[str, bytes] | None = None,
        hours: float = 12,
    ) -> Hosted:
        """Serve a folder for some hours, with its first release when there are `files`."""
        key, now = secrets.token_urlsafe(24), time.time()
        with opened(self.db_path, "sites") as db:
            db.execute(
                "INSERT INTO site (site_id, profile, rel, title, visibility, created, expires)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key, profile, rel, title, visibility, now, now + hours * 3600),
            )
        if files is not None:
            self.update(key, files=files)
        return self.list_for(profile)[-1]

    def update(
        self,
        key: str,
        *,
        files: Mapping[str, bytes] | None = None,
        visibility: str = "",
        title: str = "",
    ) -> Hosted:
        """Change a site, and release `files` as its next version."""
        with opened(self.db_path, "sites") as db:
            (now,) = self._rows(db, "site_id", key)
            for name, value in (("visibility", visibility), ("title", title)):
                if value:
                    db.execute(f"UPDATE site SET {name} = ? WHERE site_id = ?", (value, key))
            revision, version, previous = now.revision + 1, now.version, now.previous
            if files is not None:
                version, previous = revision, version
                rows = [(key, version, path, data) for path, data in files.items()]
                db.execute("DELETE FROM asset WHERE site_id = ? AND version <> ?", (key, previous))
                db.executemany("INSERT INTO asset VALUES (?, ?, ?, ?)", rows)
            head = (key, version, previous, revision, time.time())
            db.execute("INSERT OR REPLACE INTO head VALUES (?, ?, ?, ?, ?)", head)
            return self._rows(db, "site_id", key)[0]

    def delete(self, key: str) -> None:
        with opened(self.db_path, "sites") as db:
            db.execute("DELETE FROM site WHERE site_id = ?", (key,))

    def views_today(self, key: str) -> int:
        with opened(self.db_path, "sites") as db:
            asked = "SELECT views FROM site_view WHERE site_id = ? ORDER BY day DESC"
            row = db.execute(asked, (key,)).fetchone()
        return 0 if row is None else row[0]


@dataclass(frozen=True)
class Site:
    """What a site is served with."""

    origin: str
    root: Path
    chat: ChatService
    auth: DiscordAuth | None = None
    loopback: str = ""
    spotify: SpotifyLink | None = None
    page: str = ""
    google: GoogleAuth | None = None
    usage: Use | None = None
    testers: TestersConfig = field(default_factory=TestersConfig)
    research: Research = field(default_factory=Research)
    slots: int = 1  # requests that may use the model at once
    search: str = ""  # the address of a test's own search service, for Diagnostics

    @property
    def auth_store(self) -> Accounts | None:
        """The accounts, None for a site without."""
        provider = self.auth or self.google
        return provider.store if provider else None

    def terms(self) -> Consent:
        return Consent(self.root / "consent.sqlite3")

    def computers(self) -> Computers:
        return Computers(self.root / "devices.sqlite3")

    def artifact_store(self) -> Artifacts:
        return Artifacts(self.root / "artifacts.sqlite3")

    def site_store(self) -> Sites:
        return Sites(self.root / "sites.sqlite3")

    def usage_store(self) -> Use:
        """What each account used, by the owner's limits."""
        store = self.auth_store
        owner = store.is_owner if store is not None else lambda _profile: True
        return self.usage or Use(self.root / "usage.sqlite3", self.testers, owner)
