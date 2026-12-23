"""A web chat's kept conversation as the Rust engine reads it, and what the engine adds to it.

The engine and the Python agent keep a turn in the same fields (`jarvis.memory.Turn`), so either can
go on with a chat the other answered. What only the engine knows is kept beside them; the Python
agent leaves it out when it reads the turn.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from itertools import starmap
from typing import TYPE_CHECKING, Any

from jarvis.agent.content import remembered_marks
from jarvis.jsonutil import obj, objs
from jarvis.memory import Conversation, Turn
from jarvis.redact import untyped_message
from jarvis_host.webchat.turn_memory import (
    MAX_TURN_MEMORY,
    clean_summary,
    clean_todos,
    remembered_turn,
    sent_memory,
    turn_marks,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jarvis_host.webchat.store import Message

_WORK_KEYS = ("work", "work_summary", "work_through", "work_metrics", "activity")
_UNFINISHED = frozenset({"stopped", "failed"})


def _turn(user: Message, assistant: Message) -> dict[str, Any]:
    turn = asdict(remembered_turn(user, assistant))
    kept = obj(assistant.get("memory"))
    if kept.get("unfinished") in _UNFINISHED:
        turn["unfinished"] = kept["unfinished"]
    elif assistant.get("stopped"):
        turn["unfinished"] = "stopped"
    summary, through = kept.get("work_summary"), kept.get("work_through")
    whole = len(turn["work"]) == len(objs(kept.get("work")))  # none of it was left out
    if whole and isinstance(summary, str) and type(through) is int and through > 0:
        turn["work_summary"], turn["work_through"] = summary, through
    return turn


def marks(chat: Mapping[str, object]) -> list[str]:
    """Return what a request notes of the outside text in the conversation of `chat_data`."""
    memory = Conversation(budget=0)
    memory.summary_outside = chat.get("summary_outside") is True
    memory.summary_private = chat.get("summary_private") is True
    for turn in objs(chat.get("turns")):
        private = turn.get("private") is True
        memory.add(Turn("", "", outside=str(turn.get("outside") or ""), private=private))
    return remembered_marks(memory)


def chat_data(history: list[Message], summary: Mapping[str, object] | None) -> dict[str, Any]:
    """Return `start.chat.data`: the turns not yet folded, and the summary of the others."""
    sent = sent_memory(history)
    pairs = zip(sent[::2], sent[1::2], strict=True)
    data: dict[str, Any] = {"turns": list(starmap(_turn, pairs))}
    cleaned = clean_summary(summary)
    if cleaned is None or cleaned.get("clear"):
        return data
    return {
        **data,
        "summary": cleaned["summary"],
        "summary_outside": cleaned["outside"],
        "summary_private": cleaned["private"],
        "plan": cleaned.get("todos", []),
        "touched": cleaned.get("touched", []),
    }


def _size(kept: Mapping[str, object]) -> int:
    return len(json.dumps(kept, ensure_ascii=False).encode())


def kept_turn(raw: object) -> dict[str, Any] | None:
    """Return the turn of a `finish` as the chat keeps it, without its work when it is too long."""
    turn = obj(raw)
    if not turn:
        return None
    turn.pop("activity", None)  # the chat keeps the steps itself
    if work := objs(turn.get("work")):
        turn["work"] = [untyped_message(message) for message in work]
    if _size(turn) <= MAX_TURN_MEMORY:
        return turn
    short = {key: value for key, value in turn.items() if key not in _WORK_KEYS}
    return short if _size(short) <= MAX_TURN_MEMORY else turn_marks(short) or None


def kept_summary(raw: object, sent: Mapping[str, object]) -> dict[str, object] | None:
    """Return the summary of a `finish` when it now covers turns the chat still sends.

    `sent` is what `chat_data` gave the engine: a summary of outside or private text is marked
    so, whatever the engine says of it.
    """
    data = obj(obj(raw).get("data"))
    folded = data.get("summary_upto")
    if type(folded) is not int or folded <= 0:
        return None
    covered = objs(sent.get("turns"))[:folded]

    def marked(key: str) -> bool:
        summary = f"summary_{key}"
        earlier = sent.get(summary) is True or any(turn.get(key) for turn in covered)
        return earlier or data.get(summary) is True

    return {
        "summary": data.get("summary"),
        "outside": marked("outside"),
        "private": marked("private"),
        "folded": folded,
        "todos": clean_todos(data.get("plan")),
        "touched": data.get("touched"),
    }
