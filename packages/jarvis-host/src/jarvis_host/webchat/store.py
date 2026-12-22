"""Conversations kept in a separate database for each authenticated profile."""

import contextlib
import json
import math
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from jarvis import contract
from jarvis.transcript import COLD_SUFFIX, SESSION_ID, SUFFIX, new_session_id, session_of
from jarvis_host.webchat.reply_images import MAX_KEPT_IMAGES, MAX_REPLY_IMAGE_BYTES, ReplyImage
from jarvis_host.webchat.steps import StepRow, read_trace
from jarvis_host.webchat.turn_memory import clean_summary, trim_tail_boundary
from jarvis_host.webchat.verification import without_echoes
from jarvis_host.webchat.wire import read_todos

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from jarvis.pictures import Picture

MAX_CHATS: int = contract.LIMITS["chat"]["listed"]
MAX_TURNS = 100
_READY_LOCK = threading.Lock()
_READY: set[tuple[Path, int, int]] = set()
_OPENING: WeakValueDictionary[Path, threading.Lock] = WeakValueDictionary()


class Message(TypedDict):
    """A line in a conversation."""

    role: str
    content: str
    request: NotRequired[str]
    deferred_steps: NotRequired[bool]
    sent: NotRequired[int]  # request submission or answer completion, Unix milliseconds
    timings: NotRequired[dict[str, float]]  # measured reply time and generation rate only
    site: NotRequired[dict[str, object]]
    reply_images: NotRequired[list[ReplyImage]]
    steps: NotRequired[list[StepRow]]
    todos: NotRequired[list[dict[str, str]]]  # the todo list the reply ended with
    memory: NotRequired[dict[str, Any]]  # a reply's: the turn its worker kept (`turn_memory`)
    stopped: NotRequired[bool]  # a reply's: the owner stopped its request; it is what was made


def _archive_deleted_transcript(root: Path, session: str) -> bool:
    """Move a deleted chat's transcript under `transcripts/deleted/` without following symlinks."""
    folder = root / "state" / "jarvis" / "transcripts"
    if SESSION_ID.fullmatch(session):
        with contextlib.suppress(OSError):
            (folder.parent / "checks" / f"{session}.json").unlink(missing_ok=True)
    src = folder / f"{session}{SUFFIX}"
    if not src.is_file() and not src.is_symlink():
        src = folder / f"{session}{COLD_SUFFIX}"  # compressed while its chat was quiet
    archived = folder / "deleted"
    if not SESSION_ID.fullmatch(session) or not folder.is_dir() or folder.is_symlink():
        return False
    if src.is_symlink() or not src.is_file() or archived.is_symlink():
        return False
    try:
        archived.mkdir(mode=0o700, exist_ok=True)
        dst = archived / src.name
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


_ACTIVITY = (
    "SELECT a.turn, a.snapshot FROM turn_activity a JOIN turn t ON t.seq = a.turn WHERE t.chat = ?"
)
_TODOS = (
    "SELECT a.turn, a.snapshot FROM turn_todos a JOIN turn t ON t.seq = a.turn WHERE t.chat = ?"
)


_MEMORY = (
    "SELECT m.turn, m.snapshot FROM turn_memory m JOIN turn t ON t.seq = m.turn WHERE t.chat = ?"
)


def _kept_turns(
    db: sqlite3.Connection, key: str, query: str = _MEMORY
) -> dict[int, dict[str, Any]]:
    """Read the turn each reply's worker kept, by turn; a damaged one reads as none."""
    found: dict[int, dict[str, Any]] = {}
    for seq, snapshot in db.execute(query, (key,)):
        try:
            kept = json.loads(snapshot)
        except ValueError:
            continue
        if isinstance(kept, dict):
            found[seq] = kept
    return found


def _snapshots[T](
    db: sqlite3.Connection, sql: str, key: str, read: Callable[[str], list[T]]
) -> dict[int, list[T]]:
    """Read what one kind of snapshot a chat's turns kept, by turn; damaged ones read as none.

    A list saved empty is kept: Jarvis cleared it, so no older one stands.
    """
    found: dict[int, list[T]] = {}
    for seq, snapshot in db.execute(sql, (key,)):
        if (rows := read(snapshot)) or snapshot == "[]":
            found[seq] = rows
    return found


@dataclass(frozen=True, slots=True)
class _ChatDatabase:
    """Open only the database assigned to this profile."""

    file: Path

    @contextmanager
    def _open(self) -> Generator[sqlite3.Connection]:
        self.file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        resolved = self.file.resolve()
        with _READY_LOCK:
            opening = _OPENING.setdefault(resolved, threading.Lock())
        with contextlib.closing(sqlite3.connect(self.file, timeout=5.0)) as db:
            # Two simultaneous WAL upgrades can fail immediately despite busy_timeout.
            # Check readiness inside the same lock as setup, then release it before use.
            with opening:
                self._configure(db, resolved)
            with db:
                yield db

    @staticmethod
    def _configure(db: sqlite3.Connection, resolved: Path) -> None:
        try:
            info = resolved.stat()
            key = (resolved, info.st_dev, info.st_ino) if info.st_size > 0 else None
        except FileNotFoundError:
            key = None
        with _READY_LOCK:
            ready = key is not None and key in _READY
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
                    CREATE TABLE IF NOT EXISTS turn_activity (
                        turn INTEGER PRIMARY KEY, snapshot TEXT NOT NULL,
                        FOREIGN KEY (turn) REFERENCES turn(seq) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS turn_todos (
                        turn INTEGER PRIMARY KEY, snapshot TEXT NOT NULL,
                        FOREIGN KEY (turn) REFERENCES turn(seq) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS turn_site (
                        turn INTEGER PRIMARY KEY, snapshot TEXT NOT NULL,
                        FOREIGN KEY (turn) REFERENCES turn(seq) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS turn_memory (
                        turn INTEGER PRIMARY KEY, snapshot TEXT NOT NULL,
                        FOREIGN KEY (turn) REFERENCES turn(seq) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS turn_stopped (
                        turn INTEGER PRIMARY KEY,
                        FOREIGN KEY (turn) REFERENCES turn(seq) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS turn_sent (
                        turn INTEGER PRIMARY KEY, at INTEGER NOT NULL,
                        FOREIGN KEY (turn) REFERENCES turn(seq) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS turn_completion (
                        turn INTEGER PRIMARY KEY, at INTEGER NOT NULL, reply_s REAL, tps REAL,
                        FOREIGN KEY (turn) REFERENCES turn(seq) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS chat_web_state (
                        chat TEXT PRIMARY KEY, snapshot TEXT NOT NULL,
                        FOREIGN KEY (chat) REFERENCES chat(id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS chat_title_job (
                        chat TEXT PRIMARY KEY, until INTEGER NOT NULL,
                        FOREIGN KEY (chat) REFERENCES chat(id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS chat_session (
                        chat TEXT PRIMARY KEY, session TEXT NOT NULL,
                        FOREIGN KEY (chat) REFERENCES chat(id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS chat_effort (
                        chat TEXT PRIMARY KEY, effort TEXT NOT NULL,
                        FOREIGN KEY (chat) REFERENCES chat(id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS chat_mode (
                        chat TEXT PRIMARY KEY, mode TEXT NOT NULL,
                        FOREIGN KEY (chat) REFERENCES chat(id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS chat_context (
                        chat TEXT PRIMARY KEY, used INTEGER NOT NULL, window INTEGER NOT NULL,
                        FOREIGN KEY (chat) REFERENCES chat(id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS turn_link (
                        turn INTEGER PRIMARY KEY REFERENCES turn(seq) ON DELETE CASCADE,
                        request TEXT NOT NULL, estimated INTEGER NOT NULL, active INTEGER
                    );
                    CREATE INDEX IF NOT EXISTS turn_request ON turn_link(request);
                    CREATE TABLE IF NOT EXISTS chat_memory_summary (
                        chat TEXT PRIMARY KEY, upto INTEGER NOT NULL, snapshot TEXT NOT NULL,
                        FOREIGN KEY (chat) REFERENCES chat(id) ON DELETE CASCADE
                    );
                    """)
            info = resolved.stat()
            with _READY_LOCK:
                _READY.add((resolved, info.st_dev, info.st_ino))

    def activity(self, key: str, request: str) -> list[StepRow]:
        """Fetch the saved activity of one identified reply."""
        with self._open() as db:
            row = db.execute(
                "SELECT a.snapshot FROM turn_activity a JOIN turn t ON t.seq=a.turn "
                "LEFT JOIN turn_link l ON l.turn=t.seq "
                "WHERE t.chat=? AND COALESCE(l.request,'legacy-'||t.seq)=?",
                (key, request),
            ).fetchone()
        return read_trace(row[0]) if row else []


@dataclass(frozen=True, slots=True)
class Chats(_ChatDatabase):
    """The retained conversations and per-turn state of one profile."""

    def recent(self) -> list[dict[str, str | bool]]:
        """Return recent conversations, marking first titles still being inferred."""
        with self._open() as db:
            return [
                {"id": key, "title": title, **({"title_pending": True} if pending else {})}
                for key, title, pending in db.execute(
                    "SELECT c.id, c.title, j.until > ? FROM chat c "
                    "LEFT JOIN chat_title_job j ON j.chat = c.id "
                    "ORDER BY c.updated DESC LIMIT ?",
                    (time.time_ns(), MAX_CHATS),
                )
            ]

    def rename(self, key: str, title: str) -> bool:
        """Set a title without changing recency, and retire any automatic title job."""
        with self._open() as db:
            found = db.execute("UPDATE chat SET title = ? WHERE id = ?", (title, key)).rowcount
            db.execute("DELETE FROM chat_title_job WHERE chat = ?", (key,))
            return bool(found)

    def wants_title(self, key: str, until: int) -> bool:
        """Say whether the first-turn title still owns this chat and has time left."""
        with self._open() as db:
            return (
                db.execute(
                    "SELECT 1 FROM chat_title_job WHERE chat = ? AND until = ? AND until > ?",
                    (key, until, time.time_ns()),
                ).fetchone()
                is not None
            )

    def finish_title(
        self,
        key: str,
        until: int,
        title: str | None,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        """Set a generated title only while the original job still owns it."""
        with self._open() as db:
            deleted = db.execute(
                "DELETE FROM chat_title_job WHERE chat = ? AND until = ?", (key, until)
            ).rowcount
            if (
                deleted
                and title is not None
                and until > time.time_ns()
                and (cancelled is None or not cancelled())
            ):
                db.execute("UPDATE chat SET title = ? WHERE id = ?", (title, key))

    def get(
        self,
        key: str,
        *,
        with_images: bool = False,
        with_memory: bool = False,
        identified: bool = False,
        paged: bool = False,
    ) -> tuple[str, list[Message]] | None:
        """Find a conversation by ID within this profile.

        `with_images` adds what only the page shows: reply images, steps and when each request
        was sent. `with_memory` adds what only the next request reads: the turn each reply's
        worker kept (`turn_memory`), which the page is never sent.
        """
        with self._open() as db:
            row = db.execute("SELECT title FROM chat WHERE id = ?", (key,)).fetchone()
            if row is None:
                return None
            messages: list[Message] = []
            images: dict[int, list[ReplyImage]] = {}
            activity: dict[int, list[StepRow]] = {}
            deferred: set[int] = set()
            todos: dict[int, list[dict[str, str]]] = {}
            sites = (
                _kept_turns(
                    db,
                    key,
                    "SELECT s.turn,s.snapshot FROM turn_site s "
                    "JOIN turn t ON t.seq=s.turn WHERE t.chat=?",
                )
                if with_images
                else {}
            )
            sent: dict[int, int] = {}
            memory = _kept_turns(db, key) if with_memory else {}
            stopped = _stopped_turns(db, key)
            if with_images:
                for seq, image, caption in db.execute(
                    "SELECT i.turn, i.id, i.caption FROM reply_image i "
                    "JOIN turn t ON t.seq = i.turn WHERE t.chat = ? ORDER BY i.pos",
                    (key,),
                ):
                    images.setdefault(seq, []).append(ReplyImage(id=image, caption=caption))
                activity, deferred = _activity_page(db, key, paged=paged)
                todos = _snapshots(db, _TODOS, key, read_todos)
                sent.update(
                    db.execute(
                        "SELECT s.turn, s.at FROM turn_sent s "
                        "JOIN turn t ON t.seq = s.turn WHERE t.chat = ?",
                        (key,),
                    )
                )
            for seq, message, reply, request, at_ms, elapsed, rate in db.execute(
                "SELECT seq,message,reply,l.request,c.at,c.reply_s,c.tps FROM turn t "
                "LEFT JOIN turn_link l ON t.seq=l.turn "
                "LEFT JOIN turn_completion c ON t.seq=c.turn "
                "WHERE t.chat=? ORDER BY seq",
                (key,),
            ):
                answer = Message(
                    role="assistant", content=without_echoes(str(reply), keep_first=not with_memory)
                )
                if with_images:
                    _show_completion(answer, _completion(at_ms, elapsed, rate))
                _identify(answer, request, seq, identified=identified)
                if seq in images:
                    answer["reply_images"] = images[seq]
                _attach_activity(answer, seq, activity, deferred)
                if seq in sites:
                    answer["site"] = sites[seq]
                if seq in todos:
                    answer["todos"] = todos[seq]
                _mark(answer, memory.get(seq), stopped=seq in stopped)
                asked = Message(role="user", content=str(message))
                if type(at := sent.get(seq)) is int and at > 0:
                    asked["sent"] = at
                messages.extend((asked, answer))
            return row[0], messages

    def committed(self, key: str, request: str) -> dict[str, object] | None:
        """Find exactly the committed reply, even if another run has started."""
        with self._open() as db:
            row = db.execute(
                "SELECT t.reply,s.turn IS NOT NULL,"
                "(SELECT COUNT(*) FROM turn WHERE chat=t.chat AND seq<t.seq), c.at,c.reply_s,c.tps "
                "FROM turn t JOIN turn_link l ON l.turn=t.seq "
                "LEFT JOIN turn_completion c ON c.turn=t.seq "
                "LEFT JOIN turn_stopped s ON s.turn=t.seq "
                "WHERE t.chat=? AND l.request=?",
                (key, request),
            ).fetchone()
        if row is None:
            return None
        return {
            **_completion(row[3], row[4], row[5]),
            "text": without_echoes(row[0], keep_first=True),
            "turn": row[2],
            "request": request,
            "recovered": True,
            "saved": True,
            "type": "stopped" if row[1] else "done",
        }

    def has_reply(self, key: str, session: str, sent_ms: int) -> bool:
        """Check for a committed turn left behind by a crash before the final event."""
        with self._open() as db:
            return (
                db.execute(
                    "SELECT 1 FROM turn_sent s JOIN turn t ON t.seq=s.turn "
                    "JOIN chat_session c ON c.chat=t.chat "
                    "WHERE t.chat=? AND c.session=? AND s.at=? LIMIT 1",
                    (key, session, sent_ms),
                ).fetchone()
                is not None
            )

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
                session = session_of(Path(entry.name))
                if not session or not entry.is_file(follow_symlinks=False):
                    continue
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

    def effort(self, key: str) -> str:
        """Return the thinking effort this chat's requests start at, "" when none was chosen."""
        with self._open() as db:
            row = db.execute("SELECT effort FROM chat_effort WHERE chat = ?", (key,)).fetchone()
        return str(row[0]) if row is not None else ""

    def set_effort(self, key: str, effort: str) -> bool:
        """Keep the thinking effort for a saved chat's next requests; False if it is not saved."""
        with self._open() as db:
            if db.execute("SELECT 1 FROM chat WHERE id = ?", (key,)).fetchone() is None:
                return False
            _keep_effort(db, key, effort)
        return True

    def mode(self, key: str) -> str:
        """Return the mode this chat's next request starts in: "normal" until Jarvis switched it."""
        with self._open() as db:
            row = db.execute("SELECT mode FROM chat_mode WHERE chat = ?", (key,)).fetchone()
        return "coding" if row is not None and row[0] == "coding" else "normal"

    def context(self, key: str) -> dict[str, int] | None:
        """Return the context window use this chat's last measured request reported, if any."""
        with self._open() as db:
            row = db.execute(
                "SELECT used, window FROM chat_context WHERE chat = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            result = {"used": int(row[0]), "window": int(row[1])}
            detail = db.execute(
                "SELECT estimated,active FROM turn_link l JOIN turn t ON t.seq=l.turn "
                "WHERE t.chat=? AND (active IS NOT NULL OR estimated) ORDER BY seq DESC LIMIT 1",
                (key,),
            ).fetchone()
            if detail and detail[0]:
                result["estimated"] = True
            if detail and detail[1] is not None:
                result["turns"] = int(detail[1])
            return result

    def web_state(self, key: str) -> str:
        """Return admitted link state for this profile and chat, or an empty start."""
        with self._open() as db:
            row = db.execute(
                "SELECT snapshot FROM chat_web_state WHERE chat = ?", (key,)
            ).fetchone()
        return str(row[0]) if row is not None else ""

    def memory_summary(self, key: str) -> dict[str, Any] | None:
        """Return the chat's persisted cross-turn summary and how many stored turns it covers."""
        with self._open() as db:
            row = db.execute(
                "SELECT upto, snapshot FROM chat_memory_summary WHERE chat = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            upto = int(row[0])
            try:
                parsed: object = json.loads(str(row[1]))
            except ValueError:
                return None
            cleaned = clean_summary(parsed)
            if cleaned is None or cleaned.get("clear"):
                return None
            folded_row = db.execute(
                "SELECT COUNT(*) FROM turn WHERE chat = ? AND seq <= ?", (key, upto)
            ).fetchone()
            cleaned["folded"] = int(folded_row[0]) if folded_row is not None else 0
            # Replies since then have moved the list on, or finished it.
            if cleaned.get("todos") and (
                newest := db.execute(_TODOS + " ORDER BY a.turn DESC LIMIT 1", (key,)).fetchone()
            ):
                cleaned["todos"] = read_todos(newest[1])
                return clean_summary(cleaned)
            return cleaned

    def add(  # ruff: ignore[too-many-parameters] - one turn and where its transcript is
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
        title_until: int = 0,
        activity: str = "",
        effort: str = "",
        sent: int = 0,
        timings: dict[str, float] | None = None,
        mode: str = "",
        site: dict[str, object] | None = None,
        todos: Sequence[dict[str, str]] | None = None,
        memory: dict[str, Any] | None = None,
        summary: dict[str, Any] | None = None,
        context: object = None,
        request: str = "",
        stopped: bool = False,
    ) -> list[ReplyImage]:
        """Save a completed turn as one transaction and bound how much each profile keeps.

        Supply `timings` on completion to retain the measured fields and completion time.
        `sent` is when the request was sent, in Unix milliseconds (0 when not known). `memory` is
        the turn the worker kept of it (`turn_memory`), which the chat's next request reads.
        `context` is the window use its request measured (`{"used", "window"}`), which the page
        shows when the chat is opened again; a turn without one keeps the chat's last.
        `stopped` marks a request the owner stopped: its reply is what it made before that.

        `effort`, the one the turn ran at, becomes the chat's thinking effort when it has none
        yet. Legacy imports may include `mode`. New Web requests ignore it.
        """
        with self._open() as db:
            db.execute(
                "INSERT INTO chat VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET updated = excluded.updated",
                (key, title, stamp),
            )
            if title_until:
                db.execute(
                    "INSERT INTO chat_title_job VALUES (?, ?) ON CONFLICT(chat) DO NOTHING",
                    (key, title_until),
                )
            if session:
                db.execute(
                    "INSERT INTO chat_session VALUES (?, ?) ON CONFLICT(chat) DO NOTHING",
                    (key, session),
                )
            if effort:
                db.execute(
                    "INSERT INTO chat_effort VALUES (?, ?) ON CONFLICT(chat) DO NOTHING",
                    (key, effort),
                )
            _legacy_mode(db, key, mode)
            if (measured := _measured(context)) is not None:
                db.execute(
                    "INSERT INTO chat_context VALUES (?, ?, ?) ON CONFLICT(chat) "
                    "DO UPDATE SET used = excluded.used, window = excluded.window",
                    (key, *measured),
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
            _keep_link(db, turn, request, context)
            _keep_turn_extras(db, turn, activity=activity, todos=todos, sent=sent)
            _keep_completion(db, turn, stamp, timings, stopped=stopped)
            _save_site(db, turn, site, stopped=stopped)
            if stopped:
                db.execute("INSERT INTO turn_stopped VALUES (?)", (turn,))
            if memory is not None:
                db.execute(
                    "INSERT INTO turn_memory VALUES (?, ?)",
                    (turn, json.dumps(memory, ensure_ascii=False)),
                )
            if summary is not None:
                _save_summary(db, key, turn, summary)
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
            _remember_eviction(db, key)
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


def _activity_page(
    db: sqlite3.Connection, key: str, *, paged: bool
) -> tuple[dict[int, list[StepRow]], set[int]]:
    if not paged:
        return _snapshots(db, _ACTIVITY, key, read_trace), set()
    recent = _snapshots(db, _ACTIVITY + " ORDER BY a.turn DESC LIMIT 8", key, read_trace)
    older = db.execute(
        "SELECT a.turn FROM turn_activity a JOIN turn t ON t.seq=a.turn "
        "WHERE t.chat=? ORDER BY a.turn DESC LIMIT -1 OFFSET 8",
        (key,),
    )
    return recent, {row[0] for row in older}


def _attach_activity(
    answer: Message, seq: int, rows: dict[int, list[StepRow]], older: set[int]
) -> None:
    if seq in rows:
        answer["steps"] = rows[seq]
    elif seq in older:
        answer["deferred_steps"] = True


def _keep_link(db: sqlite3.Connection, turn: int | None, request: str, context: object) -> None:
    if request:
        ctx = context if isinstance(context, dict) else {}
        db.execute(
            "INSERT INTO turn_link VALUES (?, ?, ?, ?)",
            (turn, request, int(ctx.get("estimated") is True), ctx.get("turns")),
        )


def _identify(answer: Message, request: str | None, seq: int, *, identified: bool) -> None:
    if identified:
        answer["request"] = request or f"legacy-{seq}"


def _mark(answer: Message, memory: dict[str, Any] | None, *, stopped: bool) -> None:
    """Add to a reply what only the next request reads, and whether its request was stopped."""
    if memory is not None:
        answer["memory"] = memory
    if stopped:
        answer["stopped"] = True


def _stopped_turns(db: sqlite3.Connection, key: str) -> set[int]:
    """Return the chat's turns whose request the owner stopped."""
    return {
        seq
        for (seq,) in db.execute(
            "SELECT s.turn FROM turn_stopped s JOIN turn t ON t.seq = s.turn WHERE t.chat = ?",
            (key,),
        )
    }


def _legacy_mode(db: sqlite3.Connection, key: str, mode: str) -> None:
    if mode:
        db.execute(
            "INSERT OR REPLACE INTO chat_mode VALUES (?,?)",
            (key, "coding" if mode == "coding" else "normal"),
        )


def _save_site(
    db: sqlite3.Connection, turn: int | None, site: dict[str, object] | None, *, stopped: bool
) -> None:
    if site and not stopped:
        db.execute("INSERT INTO turn_site VALUES (?,?)", (turn, json.dumps(site)))


class _Completion(TypedDict, total=False):
    sent: int
    timings: dict[str, float]


def _completion(at: object, elapsed: object, rate: object) -> _Completion:
    """Project measured fields only, including on recovery from an interrupted broadcast."""
    if type(at) is not int or at <= 0:
        return {}
    kept: _Completion = {"sent": at}
    metrics: dict[str, float] = {}
    if (
        isinstance(elapsed, int | float)
        and not isinstance(elapsed, bool)
        and math.isfinite(elapsed)
        and elapsed >= 0
    ):
        metrics["reply_s"] = elapsed
    if (
        isinstance(rate, int | float)
        and not isinstance(rate, bool)
        and math.isfinite(rate)
        and rate > 0
    ):
        metrics["tps"] = rate
    if metrics:
        kept["timings"] = metrics
    return kept


def _show_completion(answer: Message, values: _Completion) -> None:
    if "sent" in values:
        answer["sent"] = values["sent"]
    if "timings" in values:
        answer["timings"] = values["timings"]


def _keep_completion(
    db: sqlite3.Connection,
    turn: int | None,
    stamp: int,
    timings: dict[str, float] | None,
    *,
    stopped: bool,
) -> None:
    if timings is None or stopped:
        return
    ms = stamp // 1_000_000
    metrics = _completion(ms, timings.get("reply_s"), timings.get("tps")).get("timings", {})
    db.execute(
        "INSERT INTO turn_completion VALUES (?, ?, ?, ?)",
        (turn, ms, metrics.get("reply_s"), metrics.get("tps")),
    )


def _keep_turn_extras(
    db: sqlite3.Connection,
    turn: int | None,
    *,
    activity: str,
    todos: Sequence[dict[str, str]] | None,
    sent: int,
) -> None:
    """Save what the page shows of a turn besides its words: its steps, todos, when it was sent."""
    if activity:
        db.execute("INSERT INTO turn_activity VALUES (?, ?)", (turn, activity))
    if todos is not None:  # an emptied list is kept too: it ends the one before
        db.execute(
            "INSERT INTO turn_todos VALUES (?, ?)",
            (turn, json.dumps(list(todos), ensure_ascii=False)),
        )
    if sent > 0:
        db.execute("INSERT INTO turn_sent VALUES (?, ?)", (turn, sent))


def _measured(context: object) -> tuple[int, int] | None:
    """Return `(used, window)` of a measured context figure, or None for anything else."""
    if not isinstance(context, dict):
        return None
    used, window = context.get("used"), context.get("window")
    if type(used) is int and type(window) is int and used >= 0 and window > 0:
        return used, window
    return None


def _keep_effort(db: sqlite3.Connection, key: str, effort: str) -> None:
    db.execute(
        "INSERT INTO chat_effort VALUES (?, ?) "
        "ON CONFLICT(chat) DO UPDATE SET effort = excluded.effort",
        (key, effort),
    )


def _remember_eviction(db: sqlite3.Connection, key: str) -> None:
    """Cover the oldest exchange before it leaves the chat's bounded history."""
    row = db.execute(
        "SELECT seq,message,reply FROM turn WHERE chat=? ORDER BY seq DESC LIMIT 1 OFFSET ?",
        (key, MAX_TURNS),
    ).fetchone()
    if not row:
        return
    old = db.execute(
        "SELECT upto,snapshot FROM chat_memory_summary WHERE chat=?", (key,)
    ).fetchone()
    if old and old[0] >= row[0]:
        return
    previous = ""
    if old:
        with contextlib.suppress(ValueError, TypeError):
            previous = str((clean_summary(json.loads(old[1])) or {}).get("summary", ""))
    kept_prev = trim_tail_boundary(previous, 14000)
    prefix = f"{kept_prev}\n" if kept_prev else ""
    note = f"{prefix}Earlier exchange (excerpt): {row[1][:1000]}\n{row[2][:1000]}"
    db.execute(
        "INSERT OR REPLACE INTO chat_memory_summary VALUES (?,?,?)",
        (key, row[0], json.dumps({"summary": note, "outside": True, "private": True})),
    )


def turn_seqs(chats: Chats, key: str) -> list[int]:
    """Return the ordered SQLite sequence IDs of every turn currently saved in `key`."""
    with chats._open() as db:  # ruff: ignore[private-member-access] - store module helper
        return [
            int(row[0])
            for row in db.execute("SELECT seq FROM turn WHERE chat = ? ORDER BY seq", (key,))
        ]


def save_compaction(  # ruff: ignore[too-many-parameters] - exact history revision plus the new summary
    chats: Chats,
    key: str,
    upto_seq: int,
    summary: dict[str, Any],
    *,
    context: object = None,
    expected: list[int] | None = None,
) -> bool:
    """Persist a manual `/compact` boundary pinned by `upto_seq` without deleting visible turns."""
    cleaned = clean_summary({**summary, "folded": 1})
    if cleaned is None or cleaned.get("clear") or upto_seq <= 0:
        return False
    with chats._open() as db:  # ruff: ignore[private-member-access] - store module helper
        db.execute("BEGIN IMMEDIATE")
        if expected is not None and expected != [
            row[0] for row in db.execute("SELECT seq FROM turn WHERE chat = ? ORDER BY seq", (key,))
        ]:
            return False
        exists = db.execute(
            "SELECT 1 FROM turn WHERE chat = ? AND seq = ?", (key, upto_seq)
        ).fetchone()
        if exists is None:
            return False
        payload = {k: v for k, v in cleaned.items() if k != "folded"}
        updated = db.execute(
            "INSERT INTO chat_memory_summary VALUES (?, ?, ?) "
            "ON CONFLICT(chat) DO UPDATE SET upto = excluded.upto, "
            "snapshot = excluded.snapshot "
            "WHERE excluded.upto >= chat_memory_summary.upto",
            (key, upto_seq, json.dumps(payload, ensure_ascii=False)),
        ).rowcount
        if not updated:
            return False
        if (measured := _measured(context)) is not None:
            db.execute(
                "INSERT INTO chat_context VALUES (?, ?, ?) ON CONFLICT(chat) "
                "DO UPDATE SET used = excluded.used, window = excluded.window",
                (key, *measured),
            )
    return True


def _save_summary(
    db: sqlite3.Connection, key: str, new_turn: int | None, summary: dict[str, Any]
) -> None:
    """Persist or clear a chat's cross-turn memory summary."""
    cleaned = clean_summary(summary)
    if cleaned is None:
        return
    if cleaned.get("clear"):
        db.execute("DELETE FROM chat_memory_summary WHERE chat = ?", (key,))
        return
    folded = int(cleaned["folded"])
    if folded <= 0 or new_turn is None:
        return
    row = db.execute(
        "SELECT seq FROM turn WHERE chat = ? AND seq < ? ORDER BY seq LIMIT 1 OFFSET ?",
        (key, new_turn, folded - 1),
    ).fetchone()
    if row is None:
        return
    payload = {k: v for k, v in cleaned.items() if k != "folded"}
    db.execute(
        "INSERT INTO chat_memory_summary VALUES (?, ?, ?) "
        "ON CONFLICT(chat) DO UPDATE SET upto = excluded.upto, snapshot = excluded.snapshot "
        "WHERE excluded.upto > chat_memory_summary.upto",
        (key, int(row[0]), json.dumps(payload, ensure_ascii=False)),
    )
