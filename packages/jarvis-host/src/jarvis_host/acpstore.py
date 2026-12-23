"""The folder `jarvisctl acp` keeps its sessions in (ADR 0023), for the server and the chat window.

The chat's `/forget all` deletes what is kept here, so these helpers sit apart from the server
(`jarvis_host.acp`) and the window does not load it.

A `jarvisctl acp` that runs while the kept sessions are forgotten still holds its sessions' turns in
memory. So forgetting writes the time to `FORGOTTEN`, and a session opened before it neither
writes its files back nor goes on from what it remembered (`forgotten_at`). Forgetting holds
`locked` from writing the time to deleting the files, and a session reads its kept files under the
same lock, so none opens between the two and goes on from turns that are about to be deleted.
"""

import contextlib
import fcntl
import logging
import operator
import os
import re
import stat
import time
from typing import TYPE_CHECKING

from jarvis import contract
from jarvis.files import write_atomic

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

log = logging.getLogger(__name__)

MAX_KEPT: int = contract.ACP["limits"][
    "kept_sessions"
]  # sessions kept on disk for `session/load`, the newest
SESSION_ID = re.compile(r"jarvis-[0-9a-f]{12}")  # what `session/new` makes, and nothing else
FORGOTTEN = "forgotten"  # the file that holds when the kept sessions were last forgotten
# A temp file this old is no writer's: `write_atomic` renames within moments.
STALE_TEMP_S: float = contract.ACP["waits"]["stale_file_s"]
# What a writer leaves when a crash stops it: ".<file>.<random characters>.tmp", 8 of them from
# `write_atomic` and 16 from the program in Rust.
_TEMP = re.compile(
    rf"\.(?:jarvis-[0-9a-f]{{12}}\..+|{FORGOTTEN})\.(?:[a-z0-9_]{{8}}|[0-9a-f]{{16}})\.tmp"
)


class ForgetError(OSError):
    """A forget that deleted `gone` conversations before a file could not be deleted (`cause`)."""

    def __init__(self, gone: int, cause: OSError) -> None:
        """Keep how many were deleted and the error that stopped the rest."""
        super().__init__(cause.errno, cause.strerror, cause.filename)
        self.gone = gone
        self.cause = cause


def forgotten_at(store: Path) -> float:
    """Return when the kept sessions in `store` were last forgotten (`forget_kept`); 0 if never."""
    try:
        return float((store / FORGOTTEN).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return 0.0


@contextlib.contextmanager
def locked(store: Path) -> Generator[None]:
    """Hold the store's lock: one process forgets or reads the kept sessions at a time.

    An `OSError` passes when the folder cannot be made or opened.
    """
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)  # the folder is the lock
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def forget_kept(store: Path) -> int:
    """Delete every session kept in `store`; return how many there were (an `OSError` passes).

    The time is written first, so a session writing meanwhile sees that its conversation was
    forgotten. When the deletion fails before anything was deleted, the earlier time is put back:
    nothing was forgotten. When it fails after some files were deleted, the new time stays, as
    those sessions are forgotten, and the error says how many.

    Raises:
        ForgetError: a file could not be deleted after others were.
        OSError: the folder, the time or a file could not be written or deleted.
    """
    with locked(store):
        earlier = forgotten_at(store)
        write_atomic(store / FORGOTTEN, repr(time.time()), mode=0o600)
        try:
            return _delete_kept(store)
        except ForgetError:
            raise
        except OSError:
            if earlier:
                write_atomic(store / FORGOTTEN, repr(earlier), mode=0o600)
            else:
                (store / FORGOTTEN).unlink(missing_ok=True)
            raise


def forget_session(store: Path, session_id: str) -> None:
    """Delete every file of one session (an `OSError` passes)."""
    for path in store.glob(f"{session_id}.*"):
        path.unlink(missing_ok=True)


def _delete_kept(store: Path) -> int:
    """Delete every kept session's files; return how many sessions had any.

    A session counts by any of its files, so one whose meta file was set aside counts too.

    Raises:
        ForgetError: a file could not be deleted after some sessions' files were.
        OSError: none could be deleted.
    """
    gone: set[str] = set()
    try:
        for path in sorted(store.glob("jarvis-*")):
            session = path.name.split(".", 1)[0]
            if SESSION_ID.fullmatch(session):
                path.unlink(missing_ok=True)
                gone.add(session)
        _remove_temps(store, None)
    except OSError as exc:
        if gone:
            raise ForgetError(len(gone), exc) from exc
        raise
    return len(gone)


def _sessions(store: Path) -> dict[str, float]:
    """Return each session kept in `store` and when it was last written.

    That is its meta file's time; for a session with no meta file (set aside as damaged, say) it
    is the newest time of the files that are left.
    """
    newest: dict[str, float] = {}
    metas: dict[str, float] = {}
    for path in store.glob("jarvis-*"):
        session = path.name.split(".", 1)[0]
        if not SESSION_ID.fullmatch(session):
            continue
        try:
            written = path.lstat().st_mtime
        except FileNotFoundError:  # another process deleted it first
            continue
        newest[session] = max(written, newest.get(session, written))
        if path.name == f"{session}.json":
            metas[session] = written
    return newest | metas


def prune(store: Path) -> None:
    """Keep only the newest `MAX_KEPT` sessions' files in `store`."""
    try:
        oldest_first = sorted(_sessions(store).items(), key=operator.itemgetter(1))
        for session, _ in oldest_first[: max(0, len(oldest_first) - MAX_KEPT)]:
            forget_session(store, session)
    except OSError as exc:
        log.warning("old sessions could not be removed: %s", exc)
    try:
        _remove_temps(store, STALE_TEMP_S)
    except OSError as exc:
        log.warning("stale temp files could not be removed: %s", exc)


def expire(store: Path, cutoff: float) -> int:
    """Delete the sessions in `store` last written before `cutoff` (`_sessions`).

    Return how many went; a file that cannot be deleted is logged and left. A session is written
    after each reply, so one that is still used is never this old.
    """
    return sum(
        _expired(store, session)
        for session, written in _sessions(store).items()
        if written < cutoff
    )


def _expired(store: Path, session: str) -> bool:
    """Delete the old session `session`; return whether it went."""
    try:
        forget_session(store, session)
    except OSError as exc:
        log.warning("the old session %s could not be deleted: %s", session, exc)
        return False
    return True


def _remove_temps(store: Path, older_than_s: float | None) -> None:
    """Delete the temp files `write_atomic` left in `store`, all or those older than `older_than_s`.

    A writer renames its temp file within moments, so the age keeps a live one safe. No writer makes
    a link or a folder: those are left, and no link is followed.
    """
    now = time.time()
    for path in store.glob(".*.tmp"):
        if not _TEMP.fullmatch(path.name):
            continue
        try:
            found = path.lstat()
            if not stat.S_ISREG(found.st_mode):
                continue
            if older_than_s is None or now - found.st_mtime >= older_than_s:
                path.unlink(missing_ok=True)
        except FileNotFoundError:  # its writer finished meanwhile
            continue
