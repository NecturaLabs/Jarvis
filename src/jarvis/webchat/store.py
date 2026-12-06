"""Conversations kept in a separate database for each authenticated profile."""

import contextlib
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, NotRequired, TypedDict
from uuid import UUID, uuid4

from jarvis.transcript import SESSION_ID, new_session_id
from jarvis.webchat.reply_images import MAX_KEPT_IMAGES, MAX_REPLY_IMAGE_BYTES, ReplyImage

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from pathlib import Path

    from jarvis.pictures import Picture

MAX_CHATS = 100
MAX_TURNS = 100
_READY_LOCK = threading.Lock()
_READY: set[tuple[Path, int, int]] = set()


class Message(TypedDict):
    """A line in a conversation."""

    role: str
    content: str
    reply_images: NotRequired[list[ReplyImage]]


def _archive_deleted_transcript(root: Path, session: str) -> bool:
    """Move a deleted chat's transcript under `transcripts/deleted/` without following symlinks."""
    folder = root / "state" / "jarvis" / "transcripts"
    src = folder / f"{session}.jsonl"
    archived = folder / "deleted"
    if not SESSION_ID.fullmatch(session) or not folder.is_dir() or folder.is_symlink():
        return False
    if src.is_symlink() or not src.is_file() or archived.is_symlink():
        return False
    try:
        archived.mkdir(mode=0o700, exist_ok=True)
        dst = archived / f"{session}.jsonl"
        if dst.is_symlink():
            return False
        src.replace(dst)
    except OSError:
        return False
    return True


def chat_id(value: object) -> str:
    """Accept only the opaque IDs issued by the chat service.

    Raises:
        TypeError: the supplied ID is not text.
        ValueError: the supplied ID is not a canonical identifier.
    """
    if not isinstance(value, str):
        raise TypeError
    if UUID(value).hex != value:
        raise ValueError
    return value


@dataclass(frozen=True, slots=True)
class Chats:
    """Open only the database assigned to this profile."""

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
            db.execute("PRAGMA foreign_keys = ON")
            if not ready:
                with db:
                    db.execute("PRAGMA journal_mode = WAL")
                    db.executescript("""
                        CREATE TABLE IF NOT EXISTS chat (
                            id TEXT PRIMARY KEY, title TEXT NOT NULL, updated INTEGER NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS turn (
                            seq INTEGER PRIMARY KEY, chat TEXT NOT NULL,
                            message TEXT NOT NULL, reply TEXT NOT NULL,
                            FOREIGN KEY (chat) REFERENCES chat(id) ON DELETE CASCADE
                        );
                        CREATE INDEX IF NOT EXISTS chat_turn ON turn(chat, seq);
                        CREATE TABLE IF NOT EXISTS reply_image (
                            id TEXT PRIMARY KEY, turn INTEGER NOT NULL, pos INTEGER NOT NULL,
                            caption TEXT NOT NULL, mime TEXT NOT NULL, data BLOB NOT NULL,
                            FOREIGN KEY (turn) REFERENCES turn(seq) ON DELETE CASCADE
                        );
                        CREATE TABLE IF NOT EXISTS chat_web_state (
                            chat TEXT PRIMARY KEY, snapshot TEXT NOT NULL,
                            FOREIGN KEY (chat) REFERENCES chat(id) ON DELETE CASCADE
                        );
                        CREATE TABLE IF NOT EXISTS chat_session (
                            chat TEXT PRIMARY KEY, session TEXT NOT NULL,
                            FOREIGN KEY (chat) REFERENCES chat(id) ON DELETE CASCADE
                        );
                        """)
                info = resolved.stat()
                with _READY_LOCK:
                    _READY.add((resolved, info.st_dev, info.st_ino))
            with db:
                yield db
        finally:
            db.close()

    def recent(self) -> list[dict[str, str]]:
        """Return the most recently active conversations."""
        with self._open() as db:
            return [
                {"id": key, "title": title}
                for key, title in db.execute(
                    "SELECT id, title FROM chat ORDER BY updated DESC LIMIT ?", (MAX_CHATS,)
                )
            ]

    def get(self, key: str, *, with_images: bool = False) -> tuple[str, list[Message]] | None:
        """Find a conversation by ID within this profile."""
        with self._open() as db:
            row = db.execute("SELECT title FROM chat WHERE id = ?", (key,)).fetchone()
            if row is None:
                return None
            messages: list[Message] = []
            images: dict[int, list[ReplyImage]] = {}
            if with_images:
                for seq, image, caption in db.execute(
                    "SELECT i.turn, i.id, i.caption FROM reply_image i "
                    "JOIN turn t ON t.seq = i.turn WHERE t.chat = ? ORDER BY i.pos",
                    (key,),
                ):
                    images.setdefault(seq, []).append(ReplyImage(id=image, caption=caption))
            for seq, message, reply in db.execute(
                "SELECT seq, message, reply FROM turn WHERE chat = ? ORDER BY seq", (key,)
            ):
                answer = Message(role="assistant", content=str(reply))
                if seq in images:
                    answer["reply_images"] = images[seq]
                messages.extend((Message(role="user", content=str(message)), answer))
            return row[0], messages

    def reply_image(self, key: str) -> tuple[str, bytes] | None:
        """Read a saved image only from this authenticated profile's database."""
        with self._open() as db:
            row = db.execute(
                "SELECT mime, data FROM reply_image "
                "WHERE id = ? AND typeof(data) = 'blob' AND length(data) BETWEEN 1 AND ?",
                (key, MAX_REPLY_IMAGE_BYTES),
            ).fetchone()
        return (str(row[0]), row[1]) if row is not None and isinstance(row[1], bytes) else None

    def delete(self, key: str) -> bool:
        """Remove a conversation and its turns from this profile's list; say if it was there.

        Its transcript moves under `transcripts/deleted/` so the record stays on disk while Jarvis
        no longer indexes or recalls it.
        """
        with self._open() as db:
            row = db.execute("SELECT session FROM chat_session WHERE chat = ?", (key,)).fetchone()
            deleted = db.execute("DELETE FROM chat WHERE id = ?", (key,)).rowcount > 0
        if deleted and row is not None:
            _archive_deleted_transcript(self.file.parent, str(row[0]))
        return deleted

    def delete_many(self, keys: Sequence[str]) -> list[str]:
        """Remove these conversations in one transaction; return the ones that were there.

        Like `delete`, their transcripts move under `transcripts/deleted/` so records stay on disk
        without being indexed or recalled by Jarvis.
        """
        removed: list[str] = []
        sessions: list[str] = []
        with self._open() as db:
            for key in dict.fromkeys(keys):
                row = db.execute(
                    "SELECT session FROM chat_session WHERE chat = ?", (key,)
                ).fetchone()
                if db.execute("DELETE FROM chat WHERE id = ?", (key,)).rowcount > 0:
                    removed.append(key)
                    if row is not None:
                        sessions.append(str(row[0]))
        for session in sessions:
            _archive_deleted_transcript(self.file.parent, session)
        return removed

    def active_sessions(self) -> frozenset[str]:
        """Return transcript session IDs for conversations currently in this profile's list."""
        with self._open() as db:
            rows = db.execute(
                "SELECT s.session FROM chat_session s INNER JOIN chat c ON c.id = s.chat"
            ).fetchall()
        return frozenset(str(row[0]) for row in rows)

    def archive_orphan_transcripts(self, *, keep: str = "") -> int:
        """Move transcripts of already-deleted chats into `transcripts/deleted/`."""
        folder = self.file.parent / "state" / "jarvis" / "transcripts"
        if not folder.is_dir() or folder.is_symlink():
            return 0
        active = self.active_sessions()
        moved = 0
        with contextlib.suppress(OSError):
            for entry in os.scandir(folder):
                if not entry.name.endswith(".jsonl") or not entry.is_file(follow_symlinks=False):
                    continue
                session = entry.name[:-6]
                if session == keep or session in active or not SESSION_ID.fullmatch(session):
                    continue
                if _archive_deleted_transcript(self.file.parent, session):
                    moved += 1
        return moved

    def session(self, key: str) -> str:
        """Return the transcript session a saved chat is kept in, giving an older chat one.

        Returns "" for a chat that is not saved.
        """
        with self._open() as db:
            if db.execute("SELECT 1 FROM chat WHERE id = ?", (key,)).fetchone() is None:
                return ""
            db.execute(
                "INSERT INTO chat_session VALUES (?, ?) ON CONFLICT(chat) DO NOTHING",
                (key, new_session_id()),
            )
            row = db.execute("SELECT session FROM chat_session WHERE chat = ?", (key,)).fetchone()
        return str(row[0])

    def web_state(self, key: str) -> str:
        """Return admitted link state for this profile and chat, or an empty start."""
        with self._open() as db:
            row = db.execute(
                "SELECT snapshot FROM chat_web_state WHERE chat = ?", (key,)
            ).fetchone()
        return str(row[0]) if row is not None else ""

    def add(  # ruff: ignore[too-many-arguments] - one turn and where its transcript is
        self,
        key: str,
        title: str,
        message: str,
        reply: str,
        stamp: int,
        *,
        session: str = "",
        web_state: str | None = None,
        images: Sequence[Picture] = (),
    ) -> list[ReplyImage]:
        """Save a completed turn as one transaction and bound how much each profile keeps."""
        with self._open() as db:
            db.execute(
                "INSERT INTO chat VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET updated = excluded.updated",
                (key, title, stamp),
            )
            if session:
                db.execute(
                    "INSERT INTO chat_session VALUES (?, ?) ON CONFLICT(chat) DO NOTHING",
                    (key, session),
                )
            if web_state is not None:
                db.execute(
                    "INSERT INTO chat_web_state VALUES (?, ?) "
                    "ON CONFLICT(chat) DO UPDATE SET snapshot = excluded.snapshot",
                    (key, web_state),
                )
            turn = db.execute(
                "INSERT INTO turn(chat, message, reply) VALUES (?, ?, ?)", (key, message, reply)
            ).lastrowid
            refs = [ReplyImage(id=uuid4().hex, caption=image.name) for image in images]
            if refs:
                db.executemany(
                    "INSERT INTO reply_image(id, turn, pos, caption, mime, data) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (ref["id"], turn, pos, ref["caption"], image.mime, image.data)
                        for pos, (ref, image) in enumerate(zip(refs, images, strict=True))
                    ],
                )
                db.execute(
                    "DELETE FROM reply_image WHERE id IN ("
                    "SELECT id FROM reply_image ORDER BY turn DESC, pos DESC LIMIT -1 OFFSET ?)",
                    (MAX_KEPT_IMAGES,),
                )
            db.execute(
                "DELETE FROM turn WHERE chat = ? AND seq IN ("
                "SELECT seq FROM turn WHERE chat = ? ORDER BY seq DESC LIMIT -1 OFFSET ?)",
                (key, key, MAX_TURNS),
            )
            db.execute(
                "DELETE FROM chat WHERE id IN ("
                "SELECT id FROM chat ORDER BY updated DESC LIMIT -1 OFFSET ?)",
                (MAX_CHATS,),
            )
        return refs
