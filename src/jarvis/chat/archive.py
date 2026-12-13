"""Every chat conversation, kept for reading back and for `/resume`.

Each conversation has three files in the archive folder (0700), all 0600: `<id>.memory.json`, the
conversation as `Conversation.save` writes it (its turns, summary and their provenance flags, so a
resumed one still treats outside text as data); `<id>.log.jsonl`, the full log of the window's own
events (requests, steps, results, replies, each with its time), one line each, added to at every
save and never rewritten; and `<id>.json`, its name, when it started and was last written, and how
many requests it holds, which is all that listing and the cap read. Only the newest `keep`
conversations are kept, and none that was last written more than `keep_days` days ago (`expire`).

A conversation is written only once something happened in it: a request, or a change to one
already in the archive. A chat that opens with the conversation it remembers and closes again
writes no copy of it.
"""

import contextlib
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from jarvis.acpstore import ForgetError
from jarvis.files import write_atomic
from jarvis.jsonutil import objs
from jarvis.posixutil import O_CLOEXEC, O_NOFOLLOW
from jarvis.statefile import BAD_MARK, NewerStateError, StateFile, set_aside_copies

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.memory import Conversation

log = logging.getLogger(__name__)
FILE_VERSION = 2
FIRST_VERSION = 1  # the log inside the meta file: read, and moved to its own file
MAX_NAME = 60  # characters of a name, given or taken from the first request
MEMORY_SUFFIX = ".memory.json"
LOG_SUFFIX = ".log.jsonl"
UNREADABLE = ".unreadable-"  # what `memory.py` added to a conversation file it could not read
# What a state file set aside now carries (`StateFile.set_aside`), and what releases before it used.
SET_ASIDE = (BAD_MARK, UNREADABLE)


@dataclass(frozen=True, slots=True)
class Archived:
    """One kept conversation, as `/resume` lists it."""

    id: str
    name: str
    created: datetime
    updated: datetime
    requests: int
    named: bool  # the owner named it (`/rename`), rather than its first request


def _now() -> datetime:
    return datetime.now(UTC)


def _short(text: str) -> str:
    words = " ".join(text.split())
    return words if len(words) <= MAX_NAME else words[: MAX_NAME - 1].rstrip() + "…"


def _lines(entries: list[dict[str, object]]) -> str:
    return "".join(json.dumps(e, ensure_ascii=False, default=str) + "\n" for e in entries)


def _append(path: Path, text: str) -> None:
    """Add `text` to the end of the private file `path`, made 0600 when it is new."""
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | O_NOFOLLOW | O_CLOEXEC
    with os.fdopen(os.open(path, flags, 0o600), "a+b") as handle:
        size = handle.seek(0, os.SEEK_END)
        if size:  # a write cut short left half a line: the next entry starts on its own line
            handle.seek(size - 1)
            if handle.read(1) != b"\n":
                handle.write(b"\n")
        handle.write(text.encode("utf-8"))


ORPHAN_AFTER_S = 3600.0  # a file no conversation's meta data owns is deleted once it is this old


def _is_meta(path: Path) -> bool:
    """Whether `path` is a conversation's meta data, or a copy of it set aside."""
    rest = path.name.partition(".")[2]
    return rest == "json" or rest.startswith(tuple(f"json{mark}" for mark in SET_ASIDE))


class ChatArchive:
    """The archive folder: the conversation being written, and the ones kept before it.

    The window records events and the request's worker may save at close, so every method
    holds the archive's lock.
    """

    def __init__(
        self,
        folder: Path,
        keep: int,
        *,
        keep_days: int = 0,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """Keep at most `keep` conversations in `folder`, none older than `keep_days` (0: any age).

        `clock` says what time it is, for the times written and for what has expired.
        """
        super().__init__()
        self._folder = folder
        self._keep = keep
        self._keep_days = keep_days
        self._clock = clock
        self._lock = threading.Lock()
        self.current = self._new_id()
        self._unwritten: list[dict[str, object]] = []  # log entries not yet in its file
        self._requests = 0
        self._name = ""
        self._named = False
        self._created = self._clock()
        self._kept = False  # the current conversation is in the archive already
        self._changed = False  # something happened in it since it was last written

    def _new_id(self) -> str:
        return f"{self._clock():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"

    def _meta(self, conversation_id: str) -> Path:
        return self._folder / f"{conversation_id}.json"

    def _memory(self, conversation_id: str) -> Path:
        return self._folder / f"{conversation_id}{MEMORY_SUFFIX}"

    def _log(self, conversation_id: str) -> Path:
        return self._folder / f"{conversation_id}{LOG_SUFFIX}"

    @property
    def folder(self) -> Path:
        """The folder the conversations are kept in."""
        return self._folder

    @property
    def name(self) -> str:
        """The current conversation's name."""
        return self._name or f"{self._created.astimezone():%b %d %H:%M}"

    @property
    def kept(self) -> bool:
        """Whether the current conversation is in the archive already."""
        return self._kept

    def record(self, entry: dict[str, object]) -> None:
        """Add one of the window's own events to the current conversation's log."""
        with self._lock:
            self._unwritten.append(entry)
            request = entry.get("event") == "request"
            self._requests += request
            self._changed = self._changed or request or self._kept
            if not self._name and request:
                self._name = _short(str(entry.get("text", "")))

    def rename(self, name: str) -> None:
        """Name the current conversation; it keeps the name when it is resumed.

        One not in the archive yet is written under that name once it has a request.
        """
        with self._lock:
            self._name = _short(name)
            self._named = True
            self._changed = self._changed or self._kept

    def touch(self) -> None:
        """Note that the current conversation changed (a request ended): the next save writes it."""
        with self._lock:
            self._changed = True

    def save(self, memory: Conversation) -> None:
        """Write the current conversation if something happened in it, then apply the cap.

        Something happened once a request was recorded in it or it was `touch`ed, or, once it is
        in the archive, any change to it.
        """
        with self._lock:
            if not self._changed or not (self._requests or memory.turns or memory.summary):
                return
            try:
                self._write(memory)
            except OSError as exc:
                log.warning("the chat archive could not be written: %s", exc)
                return
            self._kept, self._changed = True, False
            self._prune()

    def _write(self, memory: Conversation) -> None:
        """Write the conversation, add the new log entries to its log, then its meta data."""
        self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        memory.save(self._memory(self.current))
        if self._unwritten:
            _append(self._log(self.current), _lines(self._unwritten))
            self._unwritten = []
        data = {
            "id": self.current,
            "name": self.name,
            "named": self._named,
            "created": self._created.isoformat(),
            "updated": self._clock().isoformat(),
            "requests": self._requests,
        }
        self._meta_file(self.current).write(data, ensure_ascii=False)

    def start(self) -> None:
        """Begin a new conversation; the one before stays as it was last saved."""
        with self._lock:
            self._begin()

    def _begin(self) -> None:
        self.current = self._new_id()
        self._unwritten = []
        self._requests = 0
        self._name = ""
        self._named = False
        self._created = self._clock()
        self._kept = self._changed = False

    def _meta_file(self, conversation_id: str) -> StateFile:
        """Return the reader and writer of a conversation's meta data (`FIRST_VERSION` up)."""

        def upgrade(data: dict[str, Any]) -> dict[str, Any]:
            return self._upgrade(conversation_id, data)

        return StateFile(
            self._meta(conversation_id),
            FILE_VERSION,
            "an archived conversation",
            steps=(upgrade,),
            first=FIRST_VERSION,
        )

    def _read(self, conversation_id: str) -> dict[str, object] | None:
        """Return a conversation's meta data, its log moved out of a file in the first format.

        One that cannot be read, or that a newer Jarvis wrote, is skipped and stays as it is; a
        damaged one is set aside (`StateFile`).
        """
        try:
            return self._meta_file(conversation_id).read_strict()
        except (OSError, NewerStateError) as exc:
            log.warning("skipped an archived conversation that could not be read: %s", exc)
            return None

    def _upgrade(self, conversation_id: str, data: dict[str, Any]) -> dict[str, Any]:
        """Move a first-format conversation's log into its own file; return its new meta data.

        Meta data with no log in it (it has no version, so it reads as the first format) leaves
        the log file as it is.

        Raises:
            OSError: the log or the meta data could not be written; the first-format file stays.
        """
        entries = objs(data.get("log"))
        upgraded = {key: value for key, value in data.items() if key != "log"}
        if "log" in data:
            upgraded["requests"] = sum(e.get("event") == "request" for e in entries)
        log_file = self._log(conversation_id)
        try:
            # Written whole or not at all, and before the meta data lets go of the entries: a
            # move that was cut short is made again from the first-format file.
            if entries or not log_file.exists():
                write_atomic(log_file, _lines(entries), mode=0o600)
            self._meta_file(conversation_id).write(upgraded, ensure_ascii=False)
        except OSError as exc:
            log.warning("an archived conversation could not be moved to the new format: %s", exc)
            raise
        return upgraded

    def listed(self) -> list[Archived]:
        """Return the kept conversations, the most recently written first."""
        with self._lock:
            return self._listed()

    def _listed(self) -> list[Archived]:
        if not self._folder.is_dir():
            return []
        kept: list[Archived] = []
        for path in self._folder.glob("*.json"):
            if path.name.endswith(MEMORY_SUFFIX):
                continue
            data = self._read(path.stem)
            if data is None:
                continue
            try:
                created = datetime.fromisoformat(str(data.get("created")))
                updated = datetime.fromisoformat(str(data.get("updated")))
            except ValueError:
                continue
            requests = data.get("requests")
            kept.append(
                Archived(
                    path.stem,
                    str(data.get("name", "")),
                    created,
                    updated,
                    requests if isinstance(requests, int) else 0,
                    data.get("named") is True,
                )
            )
        return sorted(kept, key=lambda a: a.updated, reverse=True)

    def resume(self, conversation_id: str, load: Callable[[Path], bool]) -> bool:
        """Continue an archived conversation; return whether `load` took its conversation file.

        `load` (the agent's) reads the conversation, provenance and all. The log, name and start
        carry on, so it stays one conversation in the archive.
        """
        with self._lock:
            data = self._read(conversation_id)
            if data is None or not load(self._memory(conversation_id)):
                return False
            self.current = conversation_id
            self._unwritten = []
            requests = data.get("requests")
            self._requests = requests if isinstance(requests, int) else 0
            self._name = str(data.get("name", ""))
            self._named = data.get("named") is True
            try:
                self._created = datetime.fromisoformat(str(data.get("created")))
            except ValueError:
                self._created = self._clock()
            self._kept, self._changed = True, False
            return True

    def forget(self) -> int:
        """Delete every kept conversation and begin a new one; return how many there were.

        The copies of a conversation that could not be read (`memory.py` sets them aside as
        `<file>.bad-<time>`, before that `<file>.unreadable-<time>`) go too.

        Raises:
            ForgetError: a file could not be deleted after others were; it says how many
                conversations are gone, and no new one begins.
            OSError: the first file could not be deleted.
        """
        with self._lock:
            gone = files = 0
            if self._folder.is_dir():
                paths = sorted(
                    [
                        *self._folder.glob("*.json"),
                        *self._folder.glob(f"*{LOG_SUFFIX}"),
                        *(p for mark in SET_ASIDE for p in self._folder.glob(f"*.json{mark}*")),
                    ]
                )
                try:
                    for path in paths:
                        path.unlink(missing_ok=True)
                        files += 1
                        gone += path.suffix == ".json" and not path.name.endswith(MEMORY_SUFFIX)
                except OSError as exc:
                    if files:
                        raise ForgetError(gone, exc) from exc
                    raise
            self._begin()
            return gone

    def expire(self) -> int:
        """Delete the conversations last written more than `keep_days` ago; return how many.

        The conversation being written stays. A copy set aside because it could not be read
        (`<file>.bad-<time>` or, from an earlier release, `.unreadable-`) goes once it is that
        old by the time its file says, and so do the files of a conversation that cannot be
        listed, once all of them are (those are not counted). With no `keep_days` nothing is
        deleted.
        """
        with self._lock:
            return self._expire(self._listed())

    def _expire(self, listed: list[Archived]) -> int:
        """Delete the listed conversations past `keep_days`, and what else is that old."""
        if not self._keep_days or not self._folder.is_dir():
            return 0
        now = self._clock()
        kept_for = timedelta(days=self._keep_days)
        gone = 0
        for old in listed:
            if old.updated < now - kept_for and old.id != self.current:
                self._delete(old.id)
                gone += 1

        def past(path: Path) -> bool:
            return now - datetime.fromtimestamp(path.lstat().st_mtime, UTC) > kept_for

        for path in (p for mark in SET_ASIDE for p in self._folder.glob(f"*.json{mark}*")):
            with contextlib.suppress(OSError):
                if past(path):
                    path.unlink(missing_ok=True)
        # One that cannot be listed (damaged, not private, a newer Jarvis's) goes by its files.
        spared = {kept.id for kept in listed} | {self.current}
        for conversation_id, files in self._files().items():
            with contextlib.suppress(OSError):
                if conversation_id not in spared and all(past(path) for path in files):
                    for path in files:
                        path.unlink(missing_ok=True)
        return gone

    def _files(self) -> dict[str, list[Path]]:
        """Return the archive's files, set-aside copies too, by the conversation each is of."""
        found: dict[str, list[Path]] = {}
        for path in self._folder.glob("*"):
            conversation_id, _, rest = path.name.partition(".")
            if conversation_id and rest.startswith(("json", "memory.json", "log.jsonl")):
                found.setdefault(conversation_id, []).append(path)
        return found

    def _delete(self, conversation_id: str) -> None:
        """Delete a conversation's files, and the copies of them that were set aside."""
        for path in (
            self._meta(conversation_id),
            self._memory(conversation_id),
            self._log(conversation_id),
        ):
            for found in (path, *set_aside_copies(path)):
                found.unlink(missing_ok=True)

    def _prune(self) -> None:
        """Delete the conversations past the cap or the days kept, and files nothing owns.

        A write cut short leaves a conversation file or a log with no meta data. A conversation
        that has meta data, listed or not (set aside, or a newer Jarvis's), keeps its files.
        """
        listed = self._listed()
        for old in listed[self._keep :]:
            self._delete(old.id)
        self._expire(listed[: self._keep])
        old_enough = time.time() - ORPHAN_AFTER_S  # another window may be writing its own now
        for conversation_id, files in self._files().items():
            if conversation_id == self.current or any(map(_is_meta, files)):
                continue
            for path in files:
                if path.name.endswith((MEMORY_SUFFIX, LOG_SUFFIX)):
                    with contextlib.suppress(OSError):
                        if path.stat().st_mtime < old_enough:
                            path.unlink(missing_ok=True)
