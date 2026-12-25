"""What a chat keeps of a request that was stopped."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis_host.webchat.turn_memory import stopped_turn
from jarvis_host.webchat.web_state import WebTurn

if TYPE_CHECKING:
    from jarvis_host.webchat.run_meta import Resume
    from jarvis_host.webchat.runs import Run
    from jarvis_host.webchat.store import Chats


@dataclass(frozen=True, slots=True)
class Kept:
    """Where a stopped turn is saved and what it is saved with."""

    chats: Chats
    key: str
    title: str
    words: str  # the request's words as the chat shows them, with the steers it took
    web_turn: WebTurn
    session: str
    effort: str
    sent: int


def keep(kept: Kept, *, replaced: bool) -> bool:
    """Save a stopped request as far as it went; False when it made nothing to keep.

    It is kept, marked stopped, when it wrote words or ran a step: the owner's words, the
    steers it took, its partial reply and its steps, so the chat shows it, and what it did
    and where its text came from (`stopped_turn`), so the next request reads it. Stopped
    before any of that, the page gives the words back instead, unless another message
    `replaced` it: that one is running by then, and these words would be nowhere. A summary
    of the chat that the request made is kept in any case, so the next one need not make it again.
    """
    web_turn = kept.web_turn
    partial = (web_turn.changed or web_turn.partial).strip()
    if not partial and not web_turn.steps.acted() and not replaced:
        kept.chats.keep_summary(kept.key, web_turn.summary)
        kept.chats.keep_known(kept.key, web_turn.known)
        return False
    kept.chats.add(
        kept.key,
        kept.title,
        kept.words,
        partial,
        time.time_ns(),
        session=kept.session,
        web_state=web_turn.state(kept.words),
        activity=web_turn.steps.saved(stopped=True),
        todos=web_turn.todos,
        effort=kept.effort,
        sent=kept.sent,
        request=web_turn.run_id,
        memory=stopped_turn(web_turn, kept.words, partial),
        summary=web_turn.summary,
        known=web_turn.known,
        stopped=True,
    )
    return True


def keep_waiting(
    chats: Chats, run: Run, meta: dict[str, object], resume: Resume | None, *, replaced: bool
) -> bool:
    """Save a request stopped in the line, before it had a model turn, as `keep` does.

    One that a restart cut (`resume`) had turns before that, and may have made something.
    """
    known = bool(meta["existing"])
    if known and chats.get(run.chat) is None:  # deleted meanwhile
        return False
    turn = WebTurn(
        chats.web_state(run.chat) if known else "",
        run_id=run.request,
        checkpoint=resume.checkpoint if resume else None,
    )
    if resume:
        run.restore_turn(turn)
    words = "\n\n".join((str(meta["display"]), *(resume.steers if resume else ())))
    effort = str(meta["effort"]) or (chats.effort(run.chat) if known else "") or "high"
    sent = int(str(meta["sent_ms"]))
    kept = Kept(chats, run.chat, run.title, words, turn, str(meta["session"]), effort, sent)
    return keep(kept, replaced=replaced)
