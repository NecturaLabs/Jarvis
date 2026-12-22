"""How finished work is written down for the model that summarizes it.

Every summary (inside a request, after a reply and Web's `/compact`) reads tool calls and results
through these, so what a tool returned reaches each of them the same way.
"""

from typing import TYPE_CHECKING, Any

from jarvis.agent.claims import WRAPPED
from jarvis.agent.constants import (
    COMPACTED_HEAD,
    MAX_SUMMARY_TOKENS,
    SUMMARY_ARG_CHARS,
    SUMMARY_LONG_TEXT,
    SUMMARY_MIN_CHARS,
    SUMMARY_NOTE_CHARS,
    SUMMARY_RESULT_CHARS,
    SUMMARY_RESULTS_SHARE,
)
from jarvis.agent.content import message_text
from jarvis.agent.limits import call_name
from jarvis.jsonutil import obj, objs

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def summary_tokens(window: int, least: int) -> int:
    """Return how many tokens a summary may take: an eighth of the window, within bounds."""
    return max(least, min(MAX_SUMMARY_TOKENS, window // 8))


def excerpt(text: str, limit: int) -> str:
    """Keep a result's heading and its final status within the character budget."""
    if len(text) <= limit:
        return text
    marker = " … "
    half = (limit - len(marker)) // 2
    return text[:half] + marker + text[-half:]


def short_result(text: str, limit: int) -> str:
    """Keep outside data inside its wrapper and the operation's own note after it."""
    if len(text) <= limit:
        return text
    body, close, note = text.partition("</data>")
    wrapped = WRAPPED.fullmatch(body + close)
    if not wrapped:
        return excerpt(text, limit)
    room = limit - len(wrapped["head"]) - len(close)
    note = excerpt(note, room // 2)
    kept = excerpt(wrapped["body"], room - len(note))
    return f"{wrapped['head']}{kept}{close}{note}"


def short_reply(text: str, limit: int) -> str:
    """Cut a remembered message, with the data in it still inside its wrapper."""
    head, tag, data = text.partition("<data origin=")
    if not tag or len(text) <= limit:
        return excerpt(text, limit)
    head = excerpt(head, limit // 3)
    return head + short_result(tag + data, limit - len(head))


def fair_share(sizes: list[int], room: int) -> int:
    """Return the longest each text may be for all to fit `room`: short ones leave theirs."""
    ordered = sorted(sizes)
    for at, size in enumerate(ordered):
        each = room // (len(ordered) - at)
        if size > each:
            return each
        room -= size
    return max(ordered, default=0)


def is_summary(text: str, of: str) -> bool:
    """Whether `text` can stand for `of`: a few words cannot replace a long piece of work."""
    return bool(text) and (len(text) >= SUMMARY_MIN_CHARS or len(of) <= SUMMARY_LONG_TEXT)


def result_limit(messages: Sequence[Mapping[str, Any]], room: int) -> int:
    """Return how much of each result in `messages` a summary call with `room` characters reads."""
    sizes = [len(message_text(m)) for m in messages if m.get("role") == "tool"]
    return max(SUMMARY_RESULT_CHARS, fair_share(sizes, int(room * SUMMARY_RESULTS_SHARE)))


def raw_arguments(call: Mapping[str, Any]) -> str:
    """Return a call's arguments as the model wrote them."""
    return str(obj(call.get("function")).get("arguments", ""))


def rendered(message: Mapping[str, Any], result_chars: int = SUMMARY_RESULT_CHARS) -> str:
    """Return one message as the line a summary is written from."""
    text = message_text(message).strip()
    if message.get("role") == "tool":
        return f"result: {short_result(text, result_chars)}"
    if message.get("role") == "assistant":
        calls = [
            f"call {call_name(c)}({excerpt(raw_arguments(c), SUMMARY_ARG_CHARS)})"
            for c in objs(message.get("tool_calls"))
        ]
        said = f"you wrote: {text}" if text else ""
        return "\n".join([said, *calls] if said else calls)
    if text.startswith((COMPACTED_HEAD, COMPACTED_HEAD.replace("owner", "user"))):
        return text  # an earlier summary: all that is left of the work it stands for
    return f"note: {text[:SUMMARY_NOTE_CHARS]}"
