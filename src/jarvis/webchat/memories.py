"""A web profile's long-term memories as its owner sees them: listed, searched and forgotten.

The memories are the ones the profile's sandboxed Jarvis keeps (`jarvis.longterm`, ADR 0040), in
the profile's own state folder. A memory is forgotten only as it was listed: its `stamp` must
still match, so one corrected or renumbered since is kept and reported back.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from jarvis.audit import AuditLog
from jarvis.longterm.store import MAX_ITEMS, ChangedError, MemoryStore
from jarvis.webchat.chat import state_folder

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.longterm.store import Memory

PAGE = 50  # memories one listing gives
MAX_FORGET = 100  # memories one request may forget
MAX_QUERY = 200  # characters of a search
_STAMP_CHARS = 64


def memory_store(root: Path) -> MemoryStore:
    """Return the store of the profile kept in `root`."""
    return MemoryStore(state_folder(root) / "memory.sqlite")


def _when(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


def entry(memory: Memory) -> dict[str, object]:
    """Return what the page shows of one memory, with the stamp a forget is held to."""
    return {
        "id": memory.id,
        "text": memory.text,
        "topics": list(memory.topics),
        "saved": _when(memory.saved),
        "changed": _when(memory.changed),
        "used": _when(memory.used),
        "recalled": len(memory.recalled),
        "outside": memory.outside,
        "stamp": memory.stamp,
    }


def listing(store: MemoryStore, query: str = "", offset: int = 0) -> dict[str, object]:
    """Return one page of memories: the newest first, or the best matches of `query`."""
    query = " ".join(query.split())[:MAX_QUERY]
    offset = max(0, offset)
    found = store.search(query, PAGE + 1, offset) if query else store.newest(PAGE + 1, offset)
    return {
        "count": store.count(),
        "limit": MAX_ITEMS,
        "query": query,
        "offset": offset,
        "more": len(found) > PAGE,
        "memories": [entry(memory) for memory in found[:PAGE]],
    }


@dataclass(frozen=True, slots=True)
class Held:
    """One memory to forget, as the page listed it."""

    id: int
    stamp: str


def held_items(raw: object) -> list[Held]:
    """Return the memories a request names, each as `{"id": int, "stamp": str}`.

    Raises:
        ValueError: the list is empty, too long or holds an entry of another shape.
    """
    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_FORGET:
        msg = "name between 1 and 100 memories"
        raise ValueError(msg)
    items: dict[int, Held] = {}
    for item in raw:
        number = item.get("id") if isinstance(item, dict) else None
        stamp = item.get("stamp") if isinstance(item, dict) else None
        if type(number) is not int or number <= 0 or not isinstance(stamp, str):
            msg = "a memory entry is not a number and a stamp"
            raise ValueError(msg)
        if len(stamp) != _STAMP_CHARS:
            msg = "a memory stamp is malformed"
            raise ValueError(msg)
        items[number] = Held(number, stamp)
    return list(items.values())


def forget(store: MemoryStore, root: Path, items: list[Held]) -> dict[str, object]:
    """Forget each memory still as it was listed; return which went and which were kept.

    The forgotten numbers go to the profile's audit log, never their words.
    """
    gone: list[int] = []
    kept: list[int] = []
    for item in items:
        try:
            store.forget(item.id, stamp=item.stamp)
        except LookupError:
            continue  # already gone: nothing to forget
        except ChangedError:
            kept.append(item.id)
        else:
            gone.append(item.id)
    if gone:
        log = AuditLog(state_folder(root) / "audit.jsonl", tags={"via": "web"})
        log.record("memory_forgotten", source="web", ids=gone)
    return {"forgotten": gone, "changed": kept, "count": store.count()}
