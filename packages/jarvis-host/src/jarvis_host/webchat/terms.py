"""Which profiles accepted the current terms of use, kept apart from their chats."""

import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis_host.webchat.waldb import write_ahead

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

# The version of the terms in ui/terms.html: their date, with a number when they change twice in a
# day. A new version asks every profile to accept them again.
TERMS_VERSION = "2026-12-22"
_READY_LOCK = threading.Lock()
_READY: set[tuple[Path, int, int]] = set()


@dataclass(frozen=True, slots=True)
class Consent:
    """Record each profile's acceptance of a terms version, with when it was given."""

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
            if not ready:
                with db:
                    write_ahead(db)
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS consent ("
                        "profile TEXT NOT NULL, version TEXT NOT NULL, accepted INTEGER NOT NULL, "
                        "PRIMARY KEY (profile, version))"
                    )
                info = resolved.stat()
                with _READY_LOCK:
                    _READY.add((resolved, info.st_dev, info.st_ino))
            with db:
                yield db
        finally:
            db.close()

    def prepare(self) -> None:
        """Make the file and its table, which the Rust server uses but never makes."""
        with self._open():
            pass

    def accepted(self, profile: str) -> bool:
        """Say whether this profile accepted the terms in force."""
        with self._open() as db:
            row = db.execute(
                "SELECT 1 FROM consent WHERE profile = ? AND version = ?", (profile, TERMS_VERSION)
            ).fetchone()
        return row is not None

    def accept(self, profile: str, version: object) -> None:
        """Keep this profile's acceptance of the terms it was shown.

        Raises:
            ValueError: the page showed terms other than those in force.
        """
        if version != TERMS_VERSION:
            raise ValueError
        with self._open() as db:
            db.execute(
                "INSERT INTO consent VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (profile, TERMS_VERSION, int(time.time())),
            )
