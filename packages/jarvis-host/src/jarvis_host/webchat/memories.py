"""A web profile's long-term memories as its owner sees them: listed, searched and forgotten.

The memories are the ones the profile's sandboxed Jarvis keeps (`jarvis.longterm`, ADR 0040), in
the profile's own state folder. A memory is forgotten only as it was listed: its `stamp` must
still match, so one corrected or renumbered since is kept and reported back.

The standing instructions `remember` keeps (`jarvis_host.notes`) are listed beside them, since
asking
Jarvis to remember how to act saves one; each is forgotten only while its number holds the words
the page listed.
"""

import logging
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from jarvis.audit import AuditLog
from jarvis.longterm.store import MAX_ITEMS, ChangedError, StoreError, UnknownError
from jarvis_host.memoryprogram import store as chosen_store
from jarvis_host.notes import MAX_NOTE, MAX_NOTES, NotesStore
from jarvis_host.persona import PersonaStore
from jarvis_host.rustmemory import memory_ops
from jarvis_host.webchat.profilefiles import checked
from jarvis_host.webchat.runs import state_folder

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config import ToolsConfig
    from jarvis.longterm.ops import Recalled
    from jarvis.longterm.store import Memory, MemoryStore

LOG = logging.getLogger(__name__)
PAGE = 50  # memories one listing gives
MAX_FORGET = 100  # memories one request may forget
MAX_QUERY = 200  # characters of a search
_STAMP_CHARS = 64


def _state(root: Path) -> Path:
    return checked(root, state_folder(root))


def memory_store(
    root: Path, tools: ToolsConfig, *, language: Callable[[], str] = lambda: ""
) -> MemoryStore:
    """Return the store of the profile kept in `root`, as `[tools] memory` says."""
    return chosen_store(_state(root) / "memory.sqlite", tools, language=language)


def recalled(root: Path, words: str, tools: ToolsConfig) -> Recalled:
    """Return what the profile's memory holds on the user's words, as its Jarvis looks it up."""
    language = PersonaStore(_state(root) / "persona.json").language
    ops = memory_ops(
        _state(root) / "memory.sqlite",
        tools,
        language=language,
        web=True,
        person="user",
    )
    return ops.recall(words, include_outside=False)


def notes_store(root: Path) -> NotesStore:
    """Return the standing instructions of the profile kept in `root` (`remember`)."""
    return NotesStore(_state(root) / "notes.json", person="user")


def entry(memory: Memory) -> dict[str, object]:
    """Return what the page shows of one memory, with the stamp a forget is held to."""
    return {**memory.entry(), "recalled": len(memory.recalled), "stamp": memory.stamp}


def _instructions(notes: NotesStore | None, query: str) -> list[dict[str, object]]:
    """Return the numbered instructions, those sharing a word with `query` when one is given."""
    words = query.casefold().split()
    return [
        {"number": number, "text": text}
        for number, text in enumerate(notes.notes() if notes is not None else [], 1)
        if not words or any(word in text.casefold() for word in words)
    ]


def listing(
    store: MemoryStore, query: str = "", offset: int = 0, notes: NotesStore | None = None
) -> dict[str, object]:
    """Return one page of memories: the newest first, or the best matches of `query`.

    The first page also carries the instructions in `notes`; later pages carry none.
    """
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
        "notes": _instructions(notes, query) if not offset else [],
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

    The forgotten numbers go to the profile's audit log, never their words. For one that got
    no answer it says so.

    Raises:
        StoreError: the file cannot be used, or a copy from before could not be deleted.
        UnknownError: a forget was sent and got no answer.
    """
    gone: list[int] = []
    kept: list[int] = []
    missing = False
    log = AuditLog(_state(root) / "audit.jsonl", tags={"via": "web"})
    try:
        for item in items:
            try:
                store.forget(item.id, stamp=item.stamp)
            except LookupError:
                missing = True  # already gone, maybe by a request that got no answer
            except ChangedError:
                kept.append(item.id)
            except UnknownError:
                log.record("memory_forget_unknown", source="web", ids=[item.id])
                if left := store.drop_copy():
                    LOG.warning("After a change that got no answer, %s.", left)
                raise
            else:
                gone.append(item.id)
    finally:  # also when a later one fails
        if gone:
            log.record("memory_forgotten", source="web", ids=gone)
    # Not all of it is gone while a copy stays, and the page says so.
    if (gone or missing) and (left := store.drop_copy()):
        raise StoreError(left)
    return {"forgotten": gone, "changed": kept, "count": store.count()}


def held_notes(raw: object) -> list[tuple[int, str]]:
    """Return the instructions a request names, each as `{"number": int, "text": str}`.

    Raises:
        ValueError: the list is empty, too long or holds an entry of another shape.
    """
    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_NOTES:
        msg = f"name between 1 and {MAX_NOTES} instructions"
        raise ValueError(msg)
    items: dict[int, str] = {}
    for item in raw:
        number = item.get("number") if isinstance(item, dict) else None
        text = item.get("text") if isinstance(item, dict) else None
        if type(number) is not int or not 0 < number <= MAX_NOTES or not isinstance(text, str):
            msg = "an instruction entry is not a number and its words"
            raise ValueError(msg)
        if not 0 < len(text) <= MAX_NOTE:
            msg = "an instruction's words are malformed"
            raise ValueError(msg)
        items[number] = text
    return list(items.items())


def forget_notes(notes: NotesStore, root: Path, items: list[tuple[int, str]]) -> dict[str, object]:
    """Forget each instruction still as it was listed; return which went and which were kept.

    The forgotten numbers go to the profile's audit log, never their words. An `OSError` means
    the notes were busy or could not be saved.
    """
    gone, kept = notes.forget_listed(items)
    if gone:
        log = AuditLog(_state(root) / "audit.jsonl", tags={"via": "web"})
        log.record("notes_forgotten", source="web", numbers=gone)
    return {"forgotten": gone, "changed": kept}


@dataclass(frozen=True, slots=True)
class Answer:
    """What a memory request gives the page: `data` as JSON, or `error` with its `status`."""

    data: dict[str, object] = field(default_factory=dict)
    status: HTTPStatus = HTTPStatus.OK
    error: str = ""


def list_reply(root: Path, query: str, tools: ToolsConfig) -> Answer:
    """List the profile's memories and instructions, newest first or matching a search."""
    try:
        params = parse_qs(query, max_num_fields=4) if query else {}
        (words,) = params.get("q", [""])
        (start,) = params.get("offset", ["0"])
        offset = int(start) if start.isascii() and start.isdigit() else -1
    except ValueError:
        offset, words = -1, ""
    if not 0 <= offset <= MAX_ITEMS:
        return Answer(status=HTTPStatus.BAD_REQUEST, error="Invalid memory listing.")
    try:
        return Answer(listing(memory_store(root, tools), words, offset, notes_store(root)))
    except StoreError, OSError:
        LOG.exception("Could not read a profile's memories.")
        return Answer(
            status=HTTPStatus.INTERNAL_SERVER_ERROR, error="Jarvis couldn't read its memories."
        )


def forget_reply(root: Path, body: dict[str, object], tools: ToolsConfig) -> Answer:
    """Forget the memories the page listed, each only if it is still as listed."""
    try:
        items = held_items(body.get("memories"))
    except ValueError:
        return Answer(status=HTTPStatus.BAD_REQUEST, error="Choose the memories to forget.")
    try:
        return Answer(forget(memory_store(root, tools), root, items))
    except UnknownError:
        LOG.exception("The memory program gave no answer to a change.")
        return Answer(
            status=HTTPStatus.INTERNAL_SERVER_ERROR,
            error="Jarvis doesn't know if those memories are forgotten. Open the list again.",
        )
    except StoreError, OSError:
        LOG.exception("Could not change a profile's memories.")
        return Answer(
            status=HTTPStatus.INTERNAL_SERVER_ERROR, error="Jarvis couldn't forget those memories."
        )


def forget_notes_reply(root: Path, body: dict[str, object]) -> Answer:
    """Forget the instructions the page listed, each only if it is still as listed."""
    try:
        items = held_notes(body.get("notes"))
    except ValueError:
        return Answer(status=HTTPStatus.BAD_REQUEST, error="Choose the instructions to forget.")
    try:
        return Answer(forget_notes(notes_store(root), root, items))
    except OSError:
        LOG.exception("Could not change a profile's instructions.")
        return Answer(
            status=HTTPStatus.INTERNAL_SERVER_ERROR,
            error="Jarvis couldn't forget those instructions.",
        )
