"""Shaping messages for the model: outside text as data, pictures as parts, what a message costs."""

import logging
from typing import TYPE_CHECKING, Any

from jarvis import wording
from jarvis.agent.constants import NAME_CHARS, PICTURE_NOTE, SCREENSHOT_NOTE
from jarvis.jsonutil import obj, objs
from jarvis.memory import CHARS_PER_TOKEN, message_tokens
from jarvis.operations import (
    REMEMBERED,
    REMEMBERED_LISTING,
    REMEMBERED_OWN,
    REMEMBERED_PRIVATE,
    Result,
    inert,
    one_line,
)
from jarvis.pictures import Picture, tokens_of
from jarvis.policy import ON_THE_PC, Origin

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from jarvis.memory import Conversation
    from jarvis.operations import Operation

log = logging.getLogger(__name__)


def uncertain_note(op: Operation, args: dict[str, Any]) -> str:
    """Return what the model is told when `op` may or may not have taken effect: what it was."""
    try:
        what = op.spoken_summary(args).strip().rstrip(".")
    except Exception:
        log.exception("the summary of %s failed", op.name)
        what = ""
    reason = (
        f"it may or may not have gone through ({what})"
        if what
        else ("it may or may not have gone through")
    )
    return wording.line(
        wording.UNCERTAIN, reason, "Don't try it again; tell the owner it may not have worked."
    )


def wrapped_data(origin: str, text: str, cap: int) -> str:
    """Return outside text, made inert and wrapped as data, in at most `cap` characters.

    The text is cut after its angle brackets are spelled out, so the wrapped result keeps to the
    cap the context was planned for, and never in the middle of a spelled-out bracket.
    """
    head, tail = f'<data origin="{origin}">', "</data>"
    room = max(0, cap - len(head) - len(tail))
    body = inert(text)
    if len(body) > room:
        cut = body[:room]
        amp = cut.rfind("&", max(0, room - 3))
        if amp >= 0 and body[amp : amp + 4] in {"&lt;", "&gt;"}:
            cut = cut[:amp]
        body = cut
    return f"{head}{body}{tail}"


def handed_body(result: Result, body: str) -> str:
    """Return `body`, the result as the model gets it, once the operation was told (`delivered`)."""
    if result.delivered is not None:
        result.delivered(body)
    return body


def message_text(message: Mapping[str, Any]) -> str:
    """Return a message's text, its pictures left out."""
    content: object = message.get("content")
    if isinstance(content, str):
        return content
    return "\n".join(str(part.get("text", "")) for part in objs(content))


def message_cost(message: Mapping[str, Any]) -> int:
    """Return the tokens a message takes in the model's context, its pictures included."""
    pictures = sum(
        tokens_of(str(obj(part.get("image_url")).get("url", "")))
        for part in objs(message.get("content"))
        if part.get("type") == "image_url"
    )
    return message_tokens({**message, "content": message_text(message)}) + pictures


ON_THE_PC_VALUES = frozenset(origin.value for origin in ON_THE_PC)


def remembered_marks(memory: Conversation) -> list[str]:
    """Return what a request notes of the outside text the conversation it starts from holds.

    Process listings alone are noted apart (`REMEMBERED_LISTING`), so a program listed earlier
    can still be stopped; a summary of outside text counts in full, whatever its origin.
    """
    marks: list[str] = []
    if memory.holds_outside_text_but(*ON_THE_PC_VALUES):
        marks.append(REMEMBERED)
    elif memory.holds_outside_text_but(Origin.PROCESS.value):
        # Only the PC's own text (files, command output, skills): marked apart, so a command
        # is not asked about for it (`coding_shell.serious`); every other guard counts it.
        marks.append(REMEMBERED_OWN)
    elif memory.holds_outside_text:
        marks.append(REMEMBERED_LISTING)
    if memory.holds_private_text:
        # Kept apart, so a job it sets up still treats what it carries as private (ADR 0011).
        marks.append(REMEMBERED_PRIVATE)
    return marks


def failed_note(text: str) -> bool:
    """Whether a remembered tool message tells of a call that did not work (`wording`)."""
    return text.startswith(tuple(f"{prefix}:" for prefix in wording.PREFIXES))


def _names(pictures: Sequence[Picture]) -> str:
    """Return the pictures' names for a note, each quoted on one line, cut short, and inert.

    A picture's name can be a file's, which anyone may have chosen: no line break, bracket or
    quote of it can close the note around it or start a line of its own.
    """
    said = (
        "".join(ch for ch in one_line(p.name) if ch.isalnum() or ch in " .,_-+'")[:NAME_CHARS]
        for p in pictures
    )
    return ", ".join(f'"{name.strip()}"' for name in said)


def with_pictures(text: str, pictures: Sequence[Picture]) -> str:
    """Return how a request with pictures is remembered: its words and the pictures' names."""
    if not pictures:
        return text
    names = _names(pictures)
    return f"{text} (with {'a picture' if len(pictures) == 1 else 'pictures'}: {names})"


def picture_content(
    text: str, pictures: Sequence[Picture], *, web: bool = False
) -> list[dict[str, Any]]:
    """Return a request's message content: the pictures, then the words and a note on them."""
    shared = "a picture" if len(pictures) == 1 else f"{len(pictures)} pictures"
    template = PICTURE_NOTE.replace("The owner", "The user") if web else PICTURE_NOTE
    note = template.format(shared=shared, names=_names(pictures))
    return [
        *({"type": "image_url", "image_url": {"url": p.data_url()}} for p in pictures),
        {"type": "text", "text": f"{text}\n\n{note}"},
    ]


def look_content(pictures: Sequence[Picture]) -> list[dict[str, Any]]:
    """Return the message that shows the model the screenshots its calls just took."""
    note = SCREENSHOT_NOTE.format(names=_names(pictures))
    return [
        *({"type": "image_url", "image_url": {"url": p.data_url()}} for p in pictures),
        {"type": "text", "text": note},
    ]


def without_pictures(message: dict[str, Any]) -> dict[str, Any]:
    """Return a kept message with its picture parts dropped: the conversation keeps names only."""
    parts = objs(message.get("content"))
    if message.get("role") != "user" or not parts:
        return message
    words = " ".join(str(part.get("text", "")) for part in parts if part.get("type") == "text")
    return {**message, "content": f"{words} (the picture itself was not kept)".strip()}


def answer_chars(reply_tokens: int) -> int:
    """Return about how many characters one answer of `reply_tokens` holds, in hundreds."""
    return int(reply_tokens * CHARS_PER_TOKEN) // 100 * 100


def part_chars(reply_tokens: int) -> int:
    """Return how much text one call may carry: half an answer, leaving room for the call."""
    return answer_chars(reply_tokens) // 2
