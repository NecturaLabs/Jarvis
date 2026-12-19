"""What a web chat keeps of each request's work, so the next request remembers it.

Each request runs in a fresh worker, which rebuilds the conversation from the chat. With only the
requests' and replies' words, a follow-up had lost the pages, search results and tool results an
earlier request read, and looked them up again. The worker now sends the turn it kept of a request
(`Turn`, as `asdict` writes it) with its reply; the server keeps it with that reply and gives the
newest back with the next request, where `saved_turn` reads it as a saved conversation's turn.
"""

import json
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any, cast

from jarvis.memory import Conversation, Turn, saved_turn

if TYPE_CHECKING:
    from jarvis_host.webchat.store import Message

MAX_TURN_MEMORY = 96 * 1024  # characters of one kept turn, as JSON
MAX_SENT_MEMORY = 384 * 1024  # characters of kept turns one request carries, newest first
MAX_SUMMARY_CHARS = 16 * 1024  # characters of a persisted cross-turn conversation summary
MAX_FOLDED_TURNS = 10_000


def _size(memory: dict[str, Any]) -> int:
    return len(json.dumps(memory, ensure_ascii=False))


def snapshot_turn(turn: Turn) -> dict[str, Any] | None:
    """Return `turn` as the chat keeps it; without its work when that would pass the cap."""
    kept = asdict(turn)
    if _size(kept) <= MAX_TURN_MEMORY:
        return kept
    kept = asdict(replace(turn, work=[]))
    return kept if _size(kept) <= MAX_TURN_MEMORY else None


def clean_turn_memory(raw: object) -> dict[str, Any] | None:
    """Return a kept turn the server may store: a JSON object `saved_turn` can read, within the cap.

    The worker that sent it is the chat's own, and what it kept is read again with `saved_turn`
    when the next request starts, so only its shape and size are checked here.
    """
    if not isinstance(raw, dict) or not all(isinstance(key, str) for key in raw):
        return None
    if _size(raw) > MAX_TURN_MEMORY:
        return None
    try:
        saved_turn(raw)
    except TypeError, ValueError, OverflowError:
        return None
    return raw


def remembered_turn(user: Message, assistant: Message) -> Turn:
    """Return the turn a request starts from: the kept one, in the words the chat shows.

    The request and reply are the chat's own (an edit there stands); what was done, looked up and
    read comes from the kept turn. A reply kept without one is remembered by its words alone.
    """
    kept = assistant.get("memory")
    if isinstance(kept, dict):
        try:
            turn = saved_turn(kept)
        except TypeError, ValueError, OverflowError:
            pass
        else:
            return replace(turn, request=user["content"], reply=assistant["content"], at=0.0)
    return Turn(user["content"], assistant["content"])


def sent_memory(history: list[Message]) -> list[Message]:
    """Return `history` with the newest kept turns that fit `MAX_SENT_MEMORY`, the rest without."""
    room = MAX_SENT_MEMORY
    sent: list[Message] = []
    for message in reversed(history):
        kept = message.get("memory")
        line = message
        if kept is not None:
            size = _size(kept)
            if size <= room:
                room -= size
            else:
                room = 0  # older turns go without theirs, so a kept turn never skips a newer one
                line = cast("Message", {k: v for k, v in message.items() if k != "memory"})
        sent.append(line)
    sent.reverse()
    return sent


def snapshot_summary(
    memory: Conversation,
    folded: int,
    *,
    had_summary: bool = False,
) -> dict[str, Any] | None:
    """Return a chat's updated cross-turn summary when turns folded or the summary was cleared."""
    text = memory.summary.strip()
    if not text:
        return {"clear": True} if had_summary else None
    if folded <= 0 or len(text) > MAX_SUMMARY_CHARS:
        return None
    return {
        "summary": text,
        "outside": bool(memory.summary_outside),
        "private": bool(memory.summary_private),
        "folded": folded,
    }


def clean_summary(raw: object) -> dict[str, Any] | None:
    """Return a bounded, valid cross-turn summary payload from a worker or database."""
    if not isinstance(raw, dict):
        return None
    if raw.get("clear") is True:
        return {"clear": True}
    text = raw.get("summary")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_SUMMARY_CHARS:
        return None
    outside, private, folded = (
        raw.get("outside", False),
        raw.get("private", False),
        raw.get("folded", 0),
    )
    if (
        not isinstance(outside, bool)
        or not isinstance(private, bool)
        or type(folded) is not int
        or not (0 <= folded <= MAX_FOLDED_TURNS)
    ):
        return None
    return {
        "summary": text.strip(),
        "outside": outside,
        "private": private,
        "folded": folded,
    }
