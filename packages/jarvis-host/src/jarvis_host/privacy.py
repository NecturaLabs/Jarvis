"""What Jarvis keeps about the owner: who can read it, for how long, and how to delete it all."""

import contextlib
import logging
import shlex
import shutil
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Final

from jarvis import contract, logfiles, paths
from jarvis.audit import AuditLog
from jarvis.statefile import set_aside_copies
from jarvis_host.session import Session

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

    from jarvis.config import PrivacyConfig

from jarvis.transcript import PICTURES, forget_all

log = logging.getLogger(__name__)

GROUP_AND_OTHERS = 0o077
# What the owner types to confirm `jarvisctl forget --everything`.
FORGET_PHRASE: Final[str] = contract.kept()["phrase"]
SAID: Final[dict[str, str]] = contract.kept()["said"]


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


def doctor_check() -> tuple[bool, str, str]:
    """Return the doctor's check that only the owner can read what Jarvis keeps.

    The doctor never changes anything: the fix it names is the command that narrows what it found
    (the voice service narrows them too when it starts).
    """
    said: dict[str, str] = contract.doctor()["said"]
    found = open_to_others()
    if not found:
        return True, said["private"], ""
    shown = ", ".join(f"{place} ({_mode(place) or 0:04o})" for place in found)
    fix = "chmod go-rwx " + " ".join(shlex.quote(str(place)) for place in found)
    return False, said["not_private"].format(places=shown), fix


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


def forget_transcripts() -> int:
    """Delete every session transcript and its pictures; return how many sessions there were.

    In live that is the sandbox's transcripts too, in the sandbox only its own (ADR 0043). A file
    that cannot be deleted stops it with an `OSError`.
    """
    return sum(forget_all(folder) for _, folder in paths.transcript_folders())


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


@dataclass(frozen=True, slots=True)
class Kept:
    """One kind of thing Jarvis keeps about the owner, where it is, and how forgetting treats it."""

    what: str
    places: tuple[Path, ...]


def _with_copies(places: Iterable[Path]) -> tuple[Path, ...]:
    """Return `places`, each followed by the copies of it that were set aside."""
    return tuple(found for place in places for found in (place, *set_aside_copies(place)))


def kept() -> list[Kept]:
    """Return everything `forget` deletes: what Jarvis keeps about the owner, by kind.

    A file comes with the copies of it that were set aside because it could not be used. Left
    out are the owner's config, the model and voice files, Strata's key and the install, which
    Jarvis cannot work without, the workspace and files made for the owner, and any copy the
    owner exported (`jarvisctl archive`, the chat's export).
    """
    kinds = contract.kept()["goes"]
    return [
        Kept(
            kind["what"],
            _with_copies(
                (paths.live_state_dir() if kind.get("of") == paths.LIVE else paths.state_dir())
                / place
                for place in kind["places"]
            ),
        )
        for kind in kinds
        if kind.get("in", paths.profile()) == paths.profile()
    ]


def present(items: Iterable[Kept] | None = None) -> list[Kept]:
    """Return `kept()` with the places that are not there left out, and the kinds with none."""
    found = [
        Kept(item.what, tuple(p for p in item.places if p.exists() or p.is_symlink()))
        for item in (kept() if items is None else items)
    ]
    return [item for item in found if item.places]


def forget_everything() -> tuple[list[str], list[str]]:
    """Delete everything `kept` lists; return what was deleted and what could not be.

    A folder goes with what is in it, a link is removed and never followed. Every kind is tried
    even when one fails. Nothing may be writing: `jarvisctl forget` refuses while Jarvis or the
    model server runs, so the model's log has no writer to lose it to.
    """
    deleted: list[str] = []
    failed: list[str] = []
    for item in present():
        try:
            for place in item.places:
                _delete(place)
        except OSError as exc:
            failed.append(f"{item.what}: {exc}")
        else:
            deleted.append(item.what)
    return deleted, failed


def forget_voice_library(root: Path) -> int:
    """Delete the whole voice library (ADR 0044); return how many recordings it held.

    A link in its place is removed and never followed. Something in it that cannot be deleted
    stops it with an `OSError`. It is here, not beside the library's writer, so the chat's
    `/forget all` loads no audio to delete it.
    """
    if root.is_symlink():
        root.unlink()
        return 0
    if not root.is_dir():
        return 0
    count = sum(1 for _ in root.glob("*/*.json"))  # one sidecar an activation
    shutil.rmtree(root)
    return count


def forget_logs(root: Path) -> int:
    """Delete the diagnostic logs (#126); return how many log files they held.

    A link in its place is removed and never followed. The file this process has open is let go,
    so what it logs next starts a new one. It is here, not beside the writer, so the chat's
    `/forget all` loads nothing to delete them.
    """
    if root.is_symlink():
        root.unlink()
        return 0
    if not root.is_dir():
        return 0
    count = sum(1 for _ in root.glob("*/*.jsonl"))
    shutil.rmtree(root)
    logfiles.reopen()
    return count


def _delete(path: Path) -> None:
    folder = path.parent
    if folder not in {paths.state_dir(), paths.live_state_dir()} and folder.is_symlink():
        raise OSError(SAID["behind_link"].format(folder=folder))
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(str(path))  # an error names what it is given, a `Path` as code
    else:
        path.unlink(missing_ok=True)
