"""The folder `jarvis acp` keeps its sessions in (ADR 0023), for the server and the chat window.

The chat's `/forget all` deletes what is kept here, so these helpers sit apart from the server
(`jarvis.acp`) and the window does not load it.

A `jarvis acp` that runs while the kept sessions are forgotten still holds its sessions' turns in
memory. So forgetting writes the time to `FORGOTTEN`, and a session opened before it neither
writes its files back nor goes on from what it remembered (`forgotten_at`). Forgetting holds
`locked` from writing the time to deleting the files, and a session reads its kept files under the
same lock, so none opens between the two and goes on from turns that are about to be deleted.
"""

import contextlib
import fcntl
import logging
import os
import re
import time
from typing import TYPE_CHECKING

from jarvis.files import write_atomic

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

log = logging.getLogger(__name__)

MAX_KEPT = 200  # sessions kept on disk for `session/load`, the newest
SESSION_ID = re.compile(r"jarvis-[0-9a-f]{12}")  # what `session/new` makes, and nothing else
FORGOTTEN = "forgotten"  # the file that holds when the kept sessions were last forgotten
STALE_TEMP_S = 3600.0  # a temp file this old is no writer's: `write_atomic` renames within moments
# What `write_atomic` leaves when a crash stops it: ".<file>.<8 random characters>.tmp".
_TEMP = re.compile(rf"\.(?:jarvis-[0-9a-f]{{12}}\..+|{FORGOTTEN})\.[a-z0-9_]{{8}}\.tmp")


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
    gone = files = 0
    try:
        for path in sorted(store.glob("jarvis-*")):
            if SESSION_ID.fullmatch(path.name.split(".", 1)[0]):
                path.unlink(missing_ok=True)
                files += 1
                gone += path.name.count(".") == 1  # the meta file, one per session
        _remove_temps(store, None)
    except OSError as exc:
        if files:
            raise ForgetError(gone, exc) from exc
        raise
    return gone


def prune(store: Path) -> None:
    """Keep only the newest `MAX_KEPT` sessions' files in `store`."""
    try:
        metas = sorted(
            (p for p in store.glob("jarvis-*.json") if SESSION_ID.fullmatch(p.stem)),
            key=lambda p: p.stat().st_mtime,
        )
        for old in metas[: max(0, len(metas) - MAX_KEPT)]:
            for path in store.glob(f"{old.stem}.*"):
                path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("old sessions could not be removed: %s", exc)
    try:
        _remove_temps(store, STALE_TEMP_S)
    except OSError as exc:
        log.warning("stale temp files could not be removed: %s", exc)


def expire(store: Path, cutoff: float) -> int:
    """Delete the sessions in `store` whose meta file was last written before `cutoff`.

    Return how many went; a file that cannot be deleted is logged and left. A session is written
    after each reply, so one that is still used is never this old.
    """
    metas = [p for p in store.glob("jarvis-*.json") if SESSION_ID.fullmatch(p.stem)]
    return sum(_expired(store, meta, cutoff) for meta in metas)


def _expired(store: Path, meta: Path, cutoff: float) -> bool:
    """Delete the session whose meta file is `meta` when it is older than `cutoff`."""
    try:
        if meta.stat().st_mtime >= cutoff:
            return False
        forget_session(store, meta.stem)
    except FileNotFoundError:  # another process deleted it first
        return False
    except OSError as exc:
        log.warning("the old session %s could not be deleted: %s", meta.stem, exc)
        return False
    return True


def _remove_temps(store: Path, older_than_s: float | None) -> None:
    """Delete the temp files `write_atomic` left in `store`, all or those older than `older_than_s`.

    A writer renames its temp file within moments, so the age keeps a live one safe.
    """
    now = time.time()
    for path in store.glob(".*.tmp"):
        if not _TEMP.fullmatch(path.name):
            continue
        try:
            if older_than_s is None or now - path.stat().st_mtime >= older_than_s:
                path.unlink(missing_ok=True)
        except FileNotFoundError:  # its writer finished meanwhile
            continue
