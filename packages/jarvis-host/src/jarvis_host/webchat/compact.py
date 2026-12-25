"""`/compact [focus]` in Jarvis Web: the engine sums the chat up, by the terminal client's rules."""

import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from jarvis import contract
from jarvis.model import ModelCancelledError, ModelError
from jarvis_host.webchat.chaterrors import ChatStoppedError
from jarvis_host.webchat.store import save_compaction, turn_seqs
from jarvis_host.webchat.turn_memory import as_read
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.webchat.chat import ChatService, _Job, _Request
    from jarvis_host.webchat.store import Chats
    from jarvis_host.webchat.tickets import Ticket

MAX_FOCUS_CHARS: int = contract.LIMITS["compaction"]["focus_characters"]
DEFAULT_WINDOW = 24576
_TEXTS: dict[str, str] = contract.TEXTS["compaction"]
BUSY = _TEXTS["busy"]
CANCELLED: tuple[dict[str, object], HTTPStatus] = (
    {"error": _TEXTS["cancelled"]},
    HTTPStatus.CONFLICT,
)
type _Answer = tuple[dict[str, object], HTTPStatus]


def _clean_focus(raw: object) -> str:
    return " ".join(raw.split())[:MAX_FOCUS_CHARS] if isinstance(raw, str) else ""


def compact_held(
    service: ChatService, history: Chats, key: str, focus: object, ticket: Ticket
) -> _Answer:
    """Compact a chat whose profile and turn of the model `ticket` holds, and count the tokens."""
    try:
        return _sums_up(service, history, key, _clean_focus(focus), ticket)
    except ChatStoppedError:
        return CANCELLED


def _sums_up(service: ChatService, history: Chats, key: str, focus: str, ticket: Ticket) -> _Answer:
    """Have the engine sum the chat up, and save what it wrote.

    Raises:
        ChatStoppedError: it was stopped before the summary was saved.
    """
    found = history.get(key, with_memory=True)
    if found is None:
        return {"error": contract.TEXTS["chats"]["missing"]}, HTTPStatus.NOT_FOUND
    messages, seqs = as_read(found[1]), turn_seqs(history, key)
    if len(seqs) * 2 != len(messages):
        return {"error": "Chat changed while preparing compaction."}, HTTPStatus.CONFLICT
    if ticket.stop.is_set():
        raise ChatStoppedError
    stats: dict[str, Any] = {}
    turn = WebTurn(
        run_id=ticket.request,
        prior_summary=history.memory_summary(key),
        prior_known=history.known(key),
    )
    window, began = service.model_status().context or DEFAULT_WINDOW, time.monotonic()
    try:
        service.compact(history, messages, focus, turn, stats, key=key, ticket=ticket)
    except ModelCancelledError:
        raise ChatStoppedError from None
    except ModelError, WorkspaceError:
        if ticket.stop.is_set():
            raise ChatStoppedError from None
        history.keep_known(key, turn.known)
        error = "Jarvis couldn't summarize this chat right now. History is unchanged."
        return {"error": error}, HTTPStatus.SERVICE_UNAVAILABLE
    finally:
        spent = stats.get("spent")
        ticket.spent = spent if isinstance(spent, Spent) else Spent()
    if ticket.stop.is_set():
        raise ChatStoppedError
    history.keep_known(key, turn.known)
    if turn.summary is None:
        return {"compacted": False, "reason": _TEXTS["too_little"]}, HTTPStatus.OK
    before = turn.prior_summary["folded"] if turn.prior_summary else 0
    covered, after = int(turn.summary["folded"]), int(stats.get("after") or 0)
    context = {"used": after, "window": window, "estimated": True}
    is_saved = 0 < covered <= len(seqs) and save_compaction(
        history, key, seqs[covered - 1], turn.summary, context=context, expected=seqs
    )
    if not is_saved:
        error = "Chat changed before compaction could be saved. History is unchanged."
        return {"error": error}, HTTPStatus.CONFLICT
    return {
        "compacted": True,
        "folded": covered - before,
        "before": stats.get("before"),
        "after": after,
        "context": context,
        "elapsed_ms": round((time.monotonic() - began) * 1000),
        "summary_tokens": ticket.spent.prompt + ticket.spent.completion,
    }, HTTPStatus.OK


def compact_run(
    service: ChatService, job: _Job, request: _Request, cancelled: Callable[[], bool]
) -> None:
    """Compact a chat for a message that says so, without adding an exchange.

    Raises:
        ChatStoppedError: The caller stopped before the summary was saved.
    """
    run = job.run
    run.emit("started", kind="compact", id=run.chat, title=run.title)
    run.emit("progress", phase="compacting")
    result: dict[str, object] = {"compacted": False, "reason": "Nothing to compact yet."}
    if request.key is not None:
        focus = _clean_focus(request.words.removeprefix("/compact"))
        result, _ = _sums_up(service, request.chats, run.chat, focus, job.ticket)
    if cancelled() and not result.get("compacted"):
        raise ChatStoppedError
    service._end(job.ticket)  # ruff: ignore[private-member-access] - finish the admitted run
    if "error" in result:
        run.emit("error", **result)
    else:
        run.emit("compacted", **result)
        run.emit("done", kind="compact", text="", **result)
