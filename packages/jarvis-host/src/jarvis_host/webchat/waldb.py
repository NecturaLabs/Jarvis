"""Switches a store's SQLite file to write-ahead logging, which each store does as it opens."""

import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3

_ONE_AT_A_TIME = threading.Lock()


def write_ahead(db: sqlite3.Connection) -> None:
    """Have readers and one writer work side by side.

    For the first switch of a new file SQLite needs the file for itself, and it does not wait for
    that as it does for other locks: two requests at once, and one fails with "database is locked".
    """
    with _ONE_AT_A_TIME:
        db.execute("PRAGMA journal_mode = WAL")
