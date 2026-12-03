"""What Jarvis keeps about the owner: who can read it, for how long, and how to delete it all."""

import contextlib
import logging
import shlex
import shutil
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

from jarvis import acpstore, logfiles, paths
from jarvis.audit import GENERATIONS, AuditLog
from jarvis.session import Session
from jarvis.statefile import set_aside_copies

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

    from jarvis.config import PrivacyConfig

from jarvis.transcript import PICTURES, forget_all

log = logging.getLogger(__name__)

GROUP_AND_OTHERS = 0o077
FORGET_PHRASE = "forget everything"  # what the owner types to confirm `jarvis forget --everything`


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
    found = open_to_others()
    if not found:
        return True, "config folder, state folder and model log are private", ""
    shown = ", ".join(f"{place} ({_mode(place) or 0:04o})" for place in found)
    fix = "chmod go-rwx " + " ".join(shlex.quote(str(place)) for place in found)
    return False, f"other users can read {shown}", fix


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
            log.warning("%s is past the days kept and could not be deleted: %s", path, exc)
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

    That is the audit log's old events (not counted), the chat's archived conversations, T3 Code's
    kept sessions, the shared and the chat's own conversation file with the copies of them set
    aside, the typed history, the shown pictures, the output recordings, the wake clips and the
    session transcripts, each by when it was last written. Notes, reminders, the persona, the
    voice library and the settings are kept until the owner removes them. It runs when Jarvis
    starts; the audit log and the chat archive apply it again as they rotate and save. Nothing is
    raised: what cannot be deleted is logged and left. `now` is the time to count from.
    """
    if not privacy.keep_days:
        return 0
    from jarvis.chat.archive import ChatArchive  # ruff: ignore[import-outside-top-level] - the chat package stays unloaded until a start applies the days kept

    when = now or datetime.now(UTC)
    cutoff = (when - timedelta(days=privacy.keep_days)).timestamp()

    def clock() -> datetime:
        return when

    gone = 0
    AuditLog(paths.audit_file(), privacy=privacy, clock=clock).expire()
    steps: tuple[Callable[[], int], ...] = (
        lambda: ChatArchive(
            paths.chat_archive_dir(), 0, keep_days=privacy.keep_days, clock=clock
        ).expire(),
        lambda: acpstore.expire(paths.acp_sessions_dir(), cutoff),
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


def _with_lock(path: Path) -> tuple[Path, Path]:
    return path, path.with_name(f"{path.name}.lock")


def _with_copies(places: Iterable[Path]) -> tuple[Path, ...]:
    """Return `places`, each followed by the copies of it that were set aside."""
    return tuple(found for place in places for found in (place, *set_aside_copies(place)))


def kept() -> list[Kept]:
    """Return everything `forget` deletes: what Jarvis keeps about the owner, by kind.

    A file comes with the copies of it that were set aside because it could not be used. Left
    out are the owner's config, the model and voice files, Strata's key and the install, which
    Jarvis cannot work without, the workspace and files made for the owner, and any copy the
    owner exported (`jarvis archive`, the chat's export).
    """
    audit = paths.audit_file()
    items = [
        Kept(
            "the audit log",
            (audit, *(audit.with_name(f"{audit.name}.{n}") for n in range(1, GENERATIONS + 1))),
        ),
        Kept(
            "the conversation, shared by voice and chat",
            (
                *_with_lock(paths.conversation_file()),
                paths.chat_conversation_file(),
                paths.shared_turns_file(),
            ),
        ),
        Kept("the chat archive", (paths.chat_archive_dir(),)),
        Kept("the session transcripts", (paths.transcripts_dir(),)),
        *(
            Kept("the sandbox's session transcripts", (folder,))
            for where, folder in paths.transcript_folders()
            if where == paths.SANDBOX and paths.environment() == paths.LIVE
        ),
        Kept("T3 Code sessions", (paths.acp_sessions_dir(),)),
        Kept(
            "what you typed in the chat, and the pictures it showed",
            (paths.chat_history_file(), paths.chat_pictures_dir()),
        ),
        Kept("output recordings", (paths.recordings_dir(),)),
        Kept("wake clips", (paths.wake_clips_dir(),)),
        # Never expired by `keep_days` (`expire_kept`): a library is meant to last (ADR 0044).
        Kept("the voice library", (paths.voice_library_dir(),)),
        Kept(
            "notes, reminders and the style you asked for",
            (
                *_with_lock(paths.notes_file()),
                *_with_lock(paths.schedule_file()),
                paths.persona_file(),
            ),
        ),
        Kept(
            "long-term memory",
            # SQLite keeps a journal beside the file while a change is being written; the log
            # and its index are another journal mode's, which the store does not use but a
            # program that opened the file may have left.
            (
                paths.memory_file(),
                *(
                    paths.memory_file().with_name(f"{paths.memory_file().name}{end}")
                    for end in ("-journal", "-wal", "-shm")
                ),
            ),
        ),
        Kept(
            "lists of what Jarvis did",
            (
                paths.workspace_ledger_file(),
                paths.actions_file(),
                paths.audio_authority_file(),
                paths.t3_pushed_file(),
            ),
        ),
        Kept("your Spotify login", _with_lock(paths.spotify_token_file())),
        Kept("the model server's log", (paths.strata_log_file(),)),
        Kept("the diagnostic logs", (paths.logs_dir(),)),
    ]
    return [Kept(item.what, _with_copies(item.places)) for item in items]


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
    even when one fails. Nothing may be writing: `jarvis forget` refuses while Jarvis or the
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
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)
