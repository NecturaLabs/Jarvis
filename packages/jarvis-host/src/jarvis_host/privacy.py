"""What Jarvis keeps about the owner: who can read it, and for how long."""

import contextlib
import logging
import stat
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

from jarvis import paths
from jarvis.audit import AuditLog
from jarvis.statefile import set_aside_copies
from jarvis.transcript import PICTURES
from jarvis_host.session import Session

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

    from jarvis.config import PrivacyConfig

log = logging.getLogger(__name__)

GROUP_AND_OTHERS = 0o077


def _mode(path: Path) -> int | None:
    """Return the permission bits of `path` (through a link), None when it cannot be read."""
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None


def open_to_others() -> list[Path]:
    """Return the private places of Jarvis that group or others can use.

    They are the config folder and the files in it (never the owner's skills inside it), the state
    folder and the model server's log. What else Jarvis writes in the state folder is private
    where it is written; these are checked because versions before made them open.
    """
    config_dir = paths.config_dir()
    places = [config_dir, paths.state_dir()]
    with contextlib.suppress(OSError):
        places += sorted(p for p in config_dir.iterdir() if p.is_file() and not p.is_symlink())
    places.append(paths.strata_log_file())
    return [
        place for place in places if (mode := _mode(place)) is not None and mode & GROUP_AND_OTHERS
    ]


def narrow() -> list[Path]:
    """Take the group and others access off every place `open_to_others` lists; return them.

    A place that cannot be changed (it is not the owner's) is left and not returned.
    """
    narrowed: list[Path] = []
    for place in open_to_others():
        mode = _mode(place)
        if mode is None:
            continue
        try:
            place.chmod(mode & ~GROUP_AND_OTHERS)
        except OSError:
            continue
        narrowed.append(place)
    return narrowed


def _expire_files(files: Iterable[Path], cutoff: float) -> int:
    """Delete the regular files last written before `cutoff` (epoch seconds); return how many."""
    gone = 0
    for path in files:
        try:
            status = path.lstat()
            if stat.S_ISREG(status.st_mode) and status.st_mtime < cutoff:
                path.unlink(missing_ok=True)
                gone += 1
        except FileNotFoundError:
            continue  # not kept (never written, or already gone): nothing to delete
        except OSError as exc:
            log.warning("a file past the days kept could not be deleted: %s", exc)
    return gone


def _folder(path: Path) -> list[Path]:
    """Return what is in the folder at `path`, nothing when it is not there.

    Nothing too when the folder, or one between it and the state folder, is a link: what a link
    points at is not Jarvis's to delete.
    """
    state = paths.state_dir()
    if any(part.is_symlink() for part in (path, path.parent) if part != state):
        return []
    try:
        return list(path.iterdir())
    except OSError:
        return []


def _expire_transcripts(folder: Path, cutoff: float) -> int:
    """Delete the old session transcripts in `folder` and the pictures kept beside them."""
    return _expire_files(_folder(folder), cutoff) + _expire_files(
        _folder(folder / PICTURES), cutoff
    )


def expire_kept(privacy: PrivacyConfig, *, now: datetime | None = None) -> int:
    """Delete what Jarvis kept for over `privacy.keep_days` days (0: all stays); return how many.

    That is the audit log's old events (not counted), the chat's archived conversations, what the
    removed T3 Code front end left (ADR 0088), the shared and the chat's own conversation file with
    the copies of them set aside, the typed history, the shown pictures, the output recordings, the
    wake clips and the session transcripts, each by when it was last written. Notes, reminders, the
    persona, the voice library and the settings are kept until the owner removes them. It runs when
    Jarvis starts; the audit log and the chat archive apply it again as they rotate and save.
    Nothing is raised: what cannot be deleted is logged and left. `now` is the time to count from.
    """
    if not privacy.keep_days:
        return 0

    when = now or datetime.now(UTC)
    cutoff = (when - timedelta(days=privacy.keep_days)).timestamp()

    def clock() -> datetime:
        return when

    gone = 0
    AuditLog(paths.audit_file(), privacy=privacy, clock=clock).expire()
    steps: tuple[Callable[[], int], ...] = (
        lambda: _expire_files(_folder(paths.chat_archive_dir()), cutoff),
        lambda: _expire_files(_folder(paths.acp_sessions_dir()), cutoff),
        lambda: Session(paths.conversation_file(), "voice").expire(cutoff),
        lambda: _expire_files([paths.chat_conversation_file(), paths.chat_history_file()], cutoff),
        lambda: _expire_files(set_aside_copies(paths.conversation_file()), cutoff),
        lambda: _expire_files(set_aside_copies(paths.chat_conversation_file()), cutoff),
        lambda: _expire_files(_folder(paths.chat_pictures_dir()), cutoff),
        lambda: _expire_files(_folder(paths.recordings_dir()), cutoff),
        lambda: _expire_files(_folder(paths.wake_clips_dir()), cutoff),
        *(partial(_expire_transcripts, folder, cutoff) for _, folder in paths.transcript_folders()),
    )
    for step in steps:
        try:
            gone += step()
        except OSError:
            log.warning("old files could not be deleted", exc_info=True)
    if gone:
        log.info("deleted %d kept items older than %d days", gone, privacy.keep_days)
    return gone
