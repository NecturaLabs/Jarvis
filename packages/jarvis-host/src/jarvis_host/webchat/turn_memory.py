"""What a web chat keeps of each request's work, so the next request remembers it.

Each request runs in a fresh worker, which rebuilds the conversation from the chat. With only the
requests' and replies' words, a follow-up had lost the pages, search results and tool results an
earlier request read, and looked them up again. The worker now sends the turn it kept of a request
(`Turn`, as `asdict` writes it) with its reply; the server keeps it with that reply and gives the
newest back with the next request, where `saved_turn` reads it as a saved conversation's turn.
"""

import json
import time
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any, cast

from jarvis import contract
from jarvis.agent.constants import STOPPED
from jarvis.jsonutil import obj
from jarvis.memory import STEERED, Conversation, Turn, origin_name, saved_turn
from jarvis.operations import REMEMBERED, REMEMBERED_LISTING, REMEMBERED_ORIGINS
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.web_state import WebTurn

MAX_TURN_MEMORY = 256 * 1024  # bytes of one kept turn, as JSON
MAX_SENT_MEMORY = 384 * 1024  # bytes of kept turns one request carries, newest first
MAX_SUMMARY_CHARS = 16 * 1024  # characters of a persisted cross-turn conversation summary
MAX_FOLDED_TURNS = 10_000
MAX_STOPPED_ACTIONS = 900  # characters of what a stopped request did, as the next one reads it
MAX_STOPPED_TARGETS = 900  # ... of what it did it to
MAX_STOPPED_SUMMARY = 4000  # ... and of the summary of its work
STOPPED_FIRST = "stopped by the user before it finished"
FAILED_FIRST = "failed before it finished"
LOST_RESULTS = "What the last steps returned was not kept: look again before stating any of it"


def trim_tail_boundary(text: str, limit: int) -> str:
    """Keep up to `limit` trailing characters, advancing to a clean line or word boundary."""
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    tail = stripped[-limit:]
    for sep in ("\n\n", "\n", ". ", " "):
        at = tail.find(sep)
        if 0 < at < len(tail) // 2:
            return tail[at + len(sep) :].lstrip()
    return tail.lstrip()


def _size(memory: dict[str, Any]) -> int:
    return len(json.dumps(memory, ensure_ascii=False).encode())


def turn_marks(kept: dict[str, Any]) -> dict[str, Any]:
    """Return what must be known of a turn too long to keep: where its text came from."""
    marks = {
        key: kept[key]
        for key in ("outside", "private", "actions", "looked", "uid")
        if kept.get(key)
    }
    for key in ("actions", "looked"):
        if key in marks:
            marks[key] = str(marks[key])[:256]
    return marks


def snapshot_turn(turn: Turn) -> dict[str, Any] | None:
    """Return `turn` as the chat keeps it; without its work when that would pass the cap."""
    kept = asdict(turn)
    if _size(kept) <= MAX_TURN_MEMORY:
        return kept
    kept = asdict(replace(turn, work=[]))
    return kept if _size(kept) <= MAX_TURN_MEMORY else turn_marks(kept) or None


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


def clean_work(raw: object) -> list[dict[str, Any]]:
    """Return the work a worker's checkpoint holds, or nothing when it is not a kept turn's."""
    kept = clean_turn_memory({"request": "", "reply": "", "work": raw})
    return kept["work"] if kept is not None and isinstance(raw, list) else []


def as_read(history: list[Message]) -> list[Message]:
    """Return the conversation as the model reads it: a stopped reply says it was stopped."""
    return [
        {**line, "content": f"{line['content']}\n\n{STOPPED.replace('owner', 'user')}".strip()}
        if line.get("stopped")
        else line
        for line in history
    ]


def holds_outside(history: Sequence[Message], summary: dict[str, Any] | None) -> bool:
    """Whether the conversation a request starts from holds outside text, or may hold some."""
    if summary and summary.get("outside") is not False and not summary.get("clear"):
        return True
    return any(
        (kept.get("outside") if isinstance(kept := m.get("memory"), dict) else m.get("stopped"))
        for m in history
    )


def _stopped_origin(web_turn: WebTurn) -> tuple[str, bool]:
    """Return the outside mark of a stopped request, and whether it read private text.

    The marks are the last checkpoint's. Stopping never clears one: text the conversation only
    remembers counts, as in `Agent._remember`, and a result that came back after the checkpoint
    counts as outside text, since nothing says where it was from.
    """
    marks = obj((web_turn.checkpoint or {}).get("provenance"))
    listed = marks.get("outside")
    seen = {o for o in listed if isinstance(o, str)} if isinstance(listed, list) else set[str]()
    named = origin_name(marks.get("turn_outside", "")) or next(
        (o for o in sorted(seen - REMEMBERED_ORIGINS) if origin_name(o)), ""
    )
    late = any(
        number > web_turn.covered and row["action"] != "thought" and row["status"] != "blocked"
        for number, row in web_turn.steps.rows.items()
    )
    listing = Origin.PROCESS.value
    if named in {"", listing}:
        if web_turn.remembers or late or seen & (REMEMBERED_ORIGINS - {REMEMBERED_LISTING}):
            named = REMEMBERED
        elif REMEMBERED_LISTING in seen:
            named = listing
    return named, bool(named) and (late or marks.get("private") is not False)


def _newest(parts: Sequence[str], limit: int) -> list[str]:
    """Return the last of `parts` that fit `limit` characters together, in order."""
    kept: list[str] = []
    for part in reversed(parts):
        limit -= len(part) + 2
        if limit < 0:
            break
        kept.append(part)
    return kept[::-1]


def _looked_at(web_turn: WebTurn, unread: Sequence[Mapping[str, Any]]) -> str:
    """Return what the steps whose results were not kept were about, with the notes on the work."""
    targets = [
        f"{row['label']}: {about}"
        for row in unread
        if (about := row.get("call") or row.get("detail"))
    ]
    looked = "; ".join(_newest(targets, MAX_STOPPED_TARGETS))
    summary = str((web_turn.checkpoint or {}).get("summary") or "").strip()
    if summary and not web_turn.work:  # the kept work begins with it
        looked += ("; " if looked else "") + f"notes on the work: {summary[:MAX_STOPPED_SUMMARY]}"
    return looked


def stopped_turn(
    web_turn: WebTurn, words: str, partial: str, *, failed: bool = False
) -> dict[str, Any] | None:
    """Return what the next request remembers of a stopped one, from what the server kept of it.

    One that `failed` after its work began is told the same way, with the reply the user read.

    A worker sends its own memory only with a finished reply. Here what was done is told in the
    server's fixed step labels with how each ended. Everything that may repeat outside text
    (what the steps were about, the summary of the work, the partial reply) goes where
    `Turn.messages` puts it inside the data mark. The calls and results the last checkpoint held
    are kept as the model read them, outside text wrapped as data; what later steps returned is
    not known here, and the next request is told so. The Rust engine says itself what a stopped
    request did.
    """
    how = FAILED_FIRST if failed else STOPPED_FIRST
    if (told_by_engine := web_turn.memory) is not None:
        done = str(told_by_engine.get("actions") or "")
        first = f"{how}, after: {done}" if done else how
        return {**told_by_engine, "reply": partial, "actions": first}
    numbered = {
        number: row
        for number, row in web_turn.steps.rows.items()
        if number > 0 and row["action"] != "thought"
    }
    rows = list(numbered.values())
    work = web_turn.work
    unread = [
        row
        for number, row in numbered.items()
        if row["status"] != "blocked" and (not work or number > web_turn.covered)
    ]
    done: dict[str, int] = {}
    for row in rows:
        status = "unconfirmed" if row["status"] == "running" else row["status"]
        line = f"{row['label']} ({status})"
        done[line] = done.get(line, 0) + 1
    told = _newest(
        [f"{line} x{n}" if n > 1 else line for line, n in done.items()],
        MAX_STOPPED_ACTIONS,
    )
    looked = _looked_at(web_turn, unread)
    origin, private = _stopped_origin(web_turn)
    done_first = f"{how}, after: {'; '.join(told)}" if told else how
    kept = snapshot_turn(
        Turn(
            words,
            partial,
            f"{done_first}. {LOST_RESULTS}" if unread else done_first,
            origin,
            private=private,
            looked=looked,
            work=work,
            when=time.time(),
        )
    )
    return {**kept, "unfinished": "failed"} if failed and kept is not None else kept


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
            prefix = STEERED.replace("owner", "user") + " "
            additions = [
                str(m["content"])[len(prefix) :]
                for m in turn.work
                if m.get("role") == "user" and str(m.get("content", "")).startswith(prefix)
            ]
            words = user["content"]
            if additions:
                suffix = "".join("\n\n" + text for text in additions)
                if words == turn.request + suffix:
                    words = turn.request
                else:
                    turn.work = [
                        m
                        for m in turn.work
                        if not (
                            m.get("role") == "user" and str(m.get("content", "")).startswith(prefix)
                        )
                    ]
            return replace(turn, request=words, reply=assistant["content"], at=0.0)
    if assistant.get("stopped"):  # kept before the server noted what a stopped request did
        actions = f"{STOPPED_FIRST}; what it did was not recorded"
        return Turn(user["content"], assistant["content"], actions, REMEMBERED, private=True)
    return Turn(user["content"], assistant["content"])


def sent_memory(history: list[Message]) -> list[Message]:
    """Return `history` with the newest kept turns that fit `MAX_SENT_MEMORY`, the rest without."""
    marks = [turn_marks(m.get("memory") or {}) for m in history]
    room = MAX_SENT_MEMORY - sum(_size(mark) for mark in marks if mark)
    overflowed = False
    sent: list[Message] = []
    for message, mark in zip(reversed(history), reversed(marks), strict=True):
        kept = message.get("memory")
        line = message
        if kept is not None:
            size = _size(kept) - (_size(mark) if mark else 0)
            if not overflowed and size <= room:
                room -= size
            else:
                overflowed = True
                line = cast("Message", {k: v for k, v in message.items() if k != "memory"})
                if mark:
                    line["memory"] = mark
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


def clean_todos(rows: object) -> list[dict[str, str]]:
    """Return the tasks of a saved list that are whole, within the limits every list has."""
    if not isinstance(rows, list):
        return []
    limit = contract.LIMITS["todo"]
    return [
        {"status": str(row["status"]), "content": row["content"][: limit["characters"]]}
        for row in rows[: limit["items"]]
        if isinstance(row, dict)
        and row.get("status") in contract.CHOICES["todo_status"]
        and isinstance(row.get("content"), str)
        and row["content"].strip()
    ]


def _clean_rehydration(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate optional rehydrated task rows and touched file paths kept alongside a summary."""
    extra: dict[str, Any] = {}
    if kept_todos := clean_todos(raw.get("todos")):
        extra["todos"] = kept_todos
    if isinstance(touched := raw.get("touched"), list):
        kept_touched = [
            item.strip()[:256] for item in touched[:50] if isinstance(item, str) and item.strip()
        ]
        if kept_touched:
            extra["touched"] = kept_touched
    return extra


def format_rehydration(raw: dict[str, Any] | None) -> str:
    """Format an earlier request's open tasks and touched file paths for a later one."""
    if not isinstance(raw, dict):
        return ""
    marks = {"completed": "x", "in_progress": ">", "pending": " "}
    sections: list[str] = []
    todos = raw.get("todos")
    if isinstance(todos, list) and any(
        isinstance(row, dict) and row.get("status") != "completed" for row in todos
    ):
        lines = [
            f"- [{marks.get(str(row.get('status')), ' ')}] {row.get('content', '')}"
            for row in todos
            if isinstance(row, dict) and row.get("content")
        ]
        if lines:
            sections.append(
                "Task list an earlier request left open (only the user can ask to resume it):\n"
                + "\n".join(lines)
            )
    if (touched := raw.get("touched")) and isinstance(touched, list):
        names = [str(item) for item in touched if isinstance(item, str) and item]
        if names:
            sections.append("Touched files: " + ", ".join(names[-5:]))
    return "\n\n".join(sections)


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
        **_clean_rehydration(raw),
    }
