"""Which profiles accepted the current terms of use, kept apart from their chats."""

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

# The date of the terms in ui/terms.html. A new date asks every profile to accept them again.
TERMS_VERSION = "2026-12-05"


@dataclass(frozen=True, slots=True)
class Consent:
    """Record each profile's acceptance of a terms version, with when it was given."""

    file: Path

    @contextmanager
    def _open(self) -> Generator[sqlite3.Connection]:
        self.file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(self.file)
        try:
            with db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS consent ("
                    "profile TEXT NOT NULL, version TEXT NOT NULL, accepted INTEGER NOT NULL, "
                    "PRIMARY KEY (profile, version))"
                )
                yield db
        finally:
            db.close()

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
