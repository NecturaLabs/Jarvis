"""The messages a web chat profile queued to send after the reply that runs (ADR 0055).

Each profile's queue is kept per chat, in order, in the service's own state folder
(`queues/<profile>.json`), outside the profile's workspace and its `runs/` files, so it outlives
the page, a reload and a restart. The browser session that queued a message is kept in memory
only: after a restart nobody knows which browser queued one, so a sign-out of any browser drops
those (`drop_session`). A revoked profile loses its whole queue (`clear`). A chat's queue is held
after its run failed (`held`), until it is sent again or emptied.
"""

import json
import logging
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, TypedDict
from uuid import uuid4

from jarvis import config
from jarvis_host.webchat.images import MAX_IMAGES_PER_TURN, image_id
from jarvis_host.webchat.run_meta import request_words
from jarvis_host.webchat.runs import write_private
from jarvis_host.webchat.store import chat_id

if TYPE_CHECKING:
    from pathlib import Path

LOG = logging.getLogger(__name__)
MAX_QUEUED = 20  # messages one chat may hold
MAX_QUEUED_ALL = 40  # and the whole profile
MAX_WORDS = 10_000  # each message, as `/api/send` takes them (`chat.MAX_INPUT`)
VERSION = 1


class QueueView(TypedDict):
    """A chat's queue as a page shows it: its messages in order, and whether it is held."""

    items: list[dict[str, str]]
    held: bool


class QueueFullError(Exception):
    """The chat or the profile holds as many queued messages as it may."""


@dataclass(frozen=True, slots=True)
class Queued:
    """One message waiting to be sent, and how its reply is to be made."""

    text: str
    id: str = field(default_factory=lambda: uuid4().hex)
    at: int = field(default_factory=lambda: time.time_ns() // 1_000_000)
    speak: bool = False
    opus: bool = False
    effort: str = ""
    web_owner: bool = False
    session: str = ""  # the browser session that queued it: never written to disk

    kind: str = "message"
    priority: bool = False
    images: tuple[str, ...] = ()

    def selected(self, session: str, *, owner: bool) -> Queued:
        """Only an explicit selection can authorize a restored, sessionless entry."""
        if self.session:
            return self
        return replace(self, session=session, web_owner=self.web_owner and owner)

    def shown(self) -> dict[str, str]:
        """What a page is told of it."""
        return {
            "id": self.id,
            "text": request_words(self.text, len(self.images))[0],
            **({"kind": "compact"} if self.kind == "compact" else {}),
        }


@dataclass(slots=True)
class _Chat:
    items: list[Queued] = field(default_factory=list[Queued])
    held: bool = False


def queue_file(root: Path) -> Path:
    """Return where a profile's queue is kept; `root` is `<state>/profiles/<profile>`."""
    return root.parent.parent / "queues" / f"{root.name}.json"


class Queues:
    """Every profile's queued messages, per chat; each call names the profile by its folder."""

    def __init__(self) -> None:
        """Start with nothing read: a profile's file is read the first time it is used."""
        self._lock = threading.Lock()
        self._profiles: dict[str, dict[str, _Chat]] = {}
        self._starting: dict[str, list[str]] = {}  # profile: the chats whose next message starts
        self._sent: dict[tuple[str, str], Queued] = {}  # (profile, request): what the run sends

    def view(self, root: Path, chat: str) -> QueueView:
        """Return a chat's queue as a page shows it: its messages in order, and whether held."""
        with self._lock:
            found = self._chats(root).get(chat)
            return {
                "items": [item.shown() for item in found.items] if found else [],
                "held": bool(found and found.held and found.items),
            }

    def has(self, root: Path, chat: str) -> bool:
        """Whether the chat has messages that will send when its run ends (none held)."""
        with self._lock:
            found = self._chats(root).get(chat)
            return bool(found and found.items and not found.held)

    def expects(self, root: Path, chat: str) -> bool:
        """Whether a run is about to start in `chat`: its queue will send, or is sending now."""
        with self._lock:
            found = self._chats(root).get(chat)
            sending = bool(found and found.items and not found.held)
            return sending or chat in self._starting.get(root.name, ())

    def add(
        self, root: Path, chat: str, item: Queued, *, front: bool = False, at: int | None = None
    ) -> None:
        """Queue `item` in `chat`: last, first with `front`, or at index `at` (clamped).

        Raises:
            QueueFullError: the chat or the profile holds as many as it may.
        """
        with self._lock:
            chats = self._chats(root)
            found = chats.setdefault(chat, _Chat())
            if len(found.items) >= MAX_QUEUED or _count(chats) >= MAX_QUEUED_ALL:
                if not found.items:
                    del chats[chat]
                raise QueueFullError
            if found.held and not found.items and at is None and not front:
                found.held = False  # a new message, not one put back where the pause left it
            if front:
                found.items.insert(
                    int(bool(found.items and found.items[0].priority and not item.priority)), item
                )
            elif at is None:
                found.items.append(item)
            else:
                found.items.insert(max(0, min(at, len(found.items))), item)
            self._save(root)

    def waiting(self, root: Path) -> list[tuple[str, Queued, int]]:
        """Return each chat with messages waiting as `(chat, its first message, how many)`.

        The chat whose first message was queued last comes first.
        """
        with self._lock:
            found = [
                (chat, c.items[0], len(c.items)) for chat, c in self._chats(root).items() if c.items
            ]
        return sorted(found, key=lambda row: row[1].at, reverse=True)

    def edit(self, root: Path, chat: str, key: str, text: str) -> bool:
        """Change a queued message's words; False when it is not there."""
        with self._lock:
            found = self._chats(root).get(chat)
            for n, item in enumerate(found.items if found else []):
                if item.id == key and found is not None:
                    if item.kind == "compact" and not compact_text(text):
                        return False
                    found.items[n] = replace(item, text=text)
                    self._save(root)
                    return True
            return False

    def prioritize(self, root: Path, chat: str, key: str, *, session: str, owner: bool) -> bool:
        """Move one entry without a remove/reinsert race against dispatch."""
        with self._lock:
            found = self._chats(root).get(chat)
            if found is None:
                return False
            for index, item in enumerate(found.items):
                if item.id == key:
                    found.items.pop(index)
                    found.items.insert(
                        0, replace(item.selected(session, owner=owner), priority=True)
                    )
                    self._save(root)
                    return True
            return False

    def remove(self, root: Path, chat: str, key: str) -> Queued | None:
        """Take a queued message out; None when it is not there."""
        with self._lock:
            chats = self._chats(root)
            found = chats.get(chat)
            item = next((i for i in found.items if i.id == key), None) if found else None
            if found is None or item is None:
                return None
            found.items.remove(item)
            if not found.items and not found.held:  # a held queue stays held for what comes back
                del chats[chat]
            self._save(root)
            return item

    def pop(self, root: Path, chat: str, *, require_session: bool = False) -> Queued | None:
        """Take the chat's first message to start it, unless its queue is held.

        Until `started`, the chat still `expects` a run, so a page waits for it to follow it.
        """
        with self._lock:
            chats = self._chats(root)
            found = chats.get(chat)
            if found is None or found.held or not found.items:
                return None
            # Only a direct Send now can reauthorize a sessionless entry.
            # Leave it visible throughout, including across competing tabs.
            if require_session and not found.items[0].session:
                found.held = True
                self._save(root)
                return None
            self._starting.setdefault(root.name, []).append(chat)
            item = found.items.pop(0)
            if not found.items:
                del chats[chat]
            self._save(root)
            return item

    def oldest(self, root: Path) -> str | None:
        """Return the chat whose first message waits longest, among queues not held."""
        with self._lock:
            ready = [(c.items[0].at, chat) for chat, c in self._chats(root).items() if not c.held]
            return min(ready)[1] if ready else None

    def started(self, root: Path, chat: str) -> None:
        """The message `pop` took from `chat` has started as a run, or was put back."""
        with self._lock:
            pending = self._starting.get(root.name, [])
            if chat in pending:
                pending.remove(chat)

    def began(self, root: Path, request: str, item: Queued) -> None:
        """Note that `item` runs as `request`, so a failed run can give it back (`finished`)."""
        with self._lock:
            self._sent[root.name, request] = item

    def finished(self, root: Path, request: str) -> Queued | None:
        """Return the message the run `request` sent from the queue, if any, and forget it."""
        with self._lock:
            return self._sent.pop((root.name, request), None)

    def hold(self, root: Path, chat: str, *, held: bool) -> None:
        """Hold a chat's queue (its run failed) or let it send again."""
        with self._lock:
            chats = self._chats(root)
            found = chats.get(chat)
            if found is not None and found.held != held:
                found.held = held
                if not held and not found.items:
                    del chats[chat]
                self._save(root)

    def drop(self, root: Path, chat: str) -> bool:
        """Forget a chat's queue: the chat was deleted. Say whether it held one."""
        with self._lock:
            if self._chats(root).pop(chat, None) is None:
                return False
            self._save(root)
            return True

    def drop_session(self, root: Path, session: str) -> None:
        """Forget what a browser session queued, and what no session is known for: it signed out."""
        if not session:
            return
        with self._lock:
            chats = self._chats(root)
            for chat, found in list(chats.items()):
                found.items = [i for i in found.items if i.session not in {session, ""}]
                if not found.items:
                    del chats[chat]
            self._save(root)

    def clear(self, root: Path) -> None:
        """Forget a profile's whole queue and its file: the profile was revoked."""
        with self._lock:
            self._profiles[root.name] = {}
            self._save(root)

    def _chats(self, root: Path) -> dict[str, _Chat]:
        if (found := self._profiles.get(root.name)) is None:
            found = self._profiles[root.name] = _read(queue_file(root))
        return found

    def _save(self, root: Path) -> None:
        chats = self._profiles.get(root.name, {})
        file = queue_file(root)
        kept = {
            chat: {
                "held": found.held,
                "items": [
                    {k: v for k, v in asdict(i).items() if k != "session"} for i in found.items
                ],
            }
            for chat, found in chats.items()
        }
        try:
            if chats:
                write_private(file, json.dumps({"version": VERSION, "chats": kept}).encode())
            else:
                file.unlink(missing_ok=True)
        except OSError:
            LOG.error("Could not save a web chat queue.")  # ruff: ignore[logging-error-instead-of-exception] - paths are private


def _count(chats: dict[str, _Chat]) -> int:
    return sum(len(found.items) for found in chats.values())


def _read(file: Path) -> dict[str, _Chat]:
    """Read a profile's kept queue; a damaged or forged one reads as what of it is valid."""
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except OSError, ValueError, RecursionError:
        return {}
    chats: dict[str, _Chat] = {}
    kept = raw.get("chats") if isinstance(raw, dict) and raw.get("version") == VERSION else None
    for chat, found in (kept if isinstance(kept, dict) else {}).items():
        items = [i for i in map(_item, _list(found)) if i is not None][:MAX_QUEUED]
        if _chat_key(chat) and items and _count(chats) + len(items) <= MAX_QUEUED_ALL:
            chats[chat] = _Chat(items, held=isinstance(found, dict) and found.get("held") is True)
    return chats


def _list(found: object) -> list[object]:
    items = found.get("items") if isinstance(found, dict) else None
    return items if isinstance(items, list) else []


def _chat_key(chat: object) -> bool:
    try:
        return chat_id(chat) == chat
    except TypeError, ValueError:
        return False


def compact_text(words: str) -> bool:
    """Validate the syntax of an explicitly typed command."""
    return words.split(maxsplit=1)[:1] == ["/compact"]


def _image_ids(raw: object) -> tuple[str, ...] | None:
    if not isinstance(raw, list) or len(raw) > MAX_IMAGES_PER_TURN:
        return None
    try:
        return tuple(image_id(image) for image in raw)
    except TypeError, ValueError:
        return None


def _item(raw: object) -> Queued | None:
    if not isinstance(raw, dict):
        return None
    text, key, at, effort = raw.get("text"), raw.get("id"), raw.get("at"), raw.get("effort")
    flags = [raw.get(name) for name in ("speak", "opus", "web_owner")]
    images = _image_ids(raw.get("images", []))
    if (
        images is None
        or not isinstance(text, str)
        or (not text.strip() and not images)
        or len(text) > MAX_WORDS
    ):
        return None
    if (
        not _chat_key(key)
        or type(at) is not int
        or not isinstance(effort, str)
        or effort not in {"", *config.EFFORTS}
    ):
        return None
    if not all(isinstance(flag, bool) for flag in flags):
        return None
    speak, opus, web_owner = (bool(flag) for flag in flags)
    kind = raw.get("kind", "message")
    if (
        not isinstance(kind, str)
        or kind not in {"message", "compact"}
        or (kind == "compact" and (images or not compact_text(text)))
    ):
        return None
    return Queued(
        text,
        str(key),
        at,
        speak,
        opus,
        str(effort),
        web_owner,
        kind=str(kind),
        priority=raw.get("priority") is True,
        images=images,
    )
