"""Manual `/compact [focus]` for Jarvis Web, aligned with the Rust CLI compaction contract."""

import json
import sys
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from itertools import starmap
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from jarvis import contract
from jarvis.agent.constants import SUMMARY_ASK, SUMMARY_PROMPT, SUMMARY_TOKENS
from jarvis.agent.content import message_text
from jarvis.agent.digest import is_summary, rendered, result_limit, summary_tokens
from jarvis.agent.memory import summary_chunks
from jarvis.memory import tokens as estimate_tokens
from jarvis.model import ModelCancelledError, ModelError
from jarvis_host.webchat.chat import (
    ChatBusyError,
    ChatDrainingError,
    ChatElsewhereError,
    ChatStoppedError,
)
from jarvis_host.webchat.preview import visible_answer
from jarvis_host.webchat.runs import ProfileLease, runs_folder
from jarvis_host.webchat.store import chat_id, save_compaction, turn_seqs
from jarvis_host.webchat.turn_memory import clean_todos, remembered_turn
from jarvis_host.webchat.usage import Spent

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.memory import Turn
    from jarvis_host.webchat.chat import ChatService, _Job, _Request
    from jarvis_host.webchat.server import Site
    from jarvis_host.webchat.store import Chats, Message

MIN_PREFIX = 2048
MIN_SAVINGS = 256
MAX_FOCUS_CHARS: int = contract.LIMITS["compaction"]["focus_characters"]
SUMMARY_TIMEOUT_S = 90.0
DEFAULT_WINDOW = 24576
CANCELLED: tuple[dict[str, object], HTTPStatus] = (
    {"error": "Compaction was cancelled."},
    HTTPStatus.CONFLICT,
)
KEEP_RECENT = (2, 1, 0)  # exchanges kept word for word: the most that leaves room and folds enough
KEEP_SHARE = 0.3  # of the window: what they may take, or the summary would free too little
_FILE_MUTATIONS = frozenset({"write_file", "edit_file", "delete_file", "rename_file"})


@dataclass(frozen=True, slots=True)
class CompactOptions:
    """Optional session binding and liveness check for `compact_chat`."""

    session: str = ""
    alive: Callable[[], bool] | None = None


@dataclass(frozen=True, slots=True)
class _Slot:
    ticket: Any
    lease: ProfileLease
    stop: threading.Event


@dataclass(frozen=True, slots=True)
class _Plan:
    key: str
    focus: str
    messages: list[Message]
    prior: dict[str, Any] | None
    upto_seq: int
    seqs: list[int]
    fold_count: int
    formatted: list[str]
    kept_tokens: int


def _clean_focus(raw: object) -> str:
    return " ".join(raw.split())[:MAX_FOCUS_CHARS] if isinstance(raw, str) else ""


def _format_turn(turn: Turn, result_chars: int) -> str:
    """Return one exchange as the summary reads it, with what its tools returned."""
    parts: list[str] = []
    if turn.request.strip():
        parts.append(f"User: {turn.request.strip()}")
    if turn.actions.strip():
        parts.append(f"[Actions: {turn.actions.strip()}]")
    if turn.looked.strip():
        parts.append(f"[Looked up: {turn.looked.strip()}]")
    parts.extend(line for m in turn.work if (line := rendered(m, result_chars)))
    if turn.reply.strip():
        parts.append(f"Assistant: {turn.reply.strip()}")
    return "\n".join(parts)


def _touched_from_memory(memory: object, touched: list[str]) -> None:
    if not isinstance(memory, dict):
        return
    for item in memory.get("work") or ():
        if not isinstance(item, dict):
            continue
        for call in item.get("tool_calls") or ():
            fn = call.get("function") if isinstance(call, dict) else None
            if not isinstance(fn, dict) or fn.get("name") not in _FILE_MUTATIONS:
                continue
            try:
                args = json.loads(str(fn.get("arguments", "")))
            except ValueError:
                continue
            path = args.get("path") if isinstance(args, dict) else None
            if isinstance(path, str) and path.strip():
                cleaned = path.strip()[:256]
                if cleaned in touched:
                    touched.remove(cleaned)
                touched.append(cleaned)


def _extract_rehydration(
    messages: list[Message], prior: dict[str, Any] | None
) -> dict[str, object]:
    """Collect the latest active todos and recently touched file paths from saved chat turns."""
    todos = clean_todos(prior.get("todos")) if isinstance(prior, dict) else []
    touched = (
        [str(p) for p in prior.get("touched", []) if isinstance(p, str) and p]
        if isinstance(prior, dict)
        else []
    )
    for assistant in messages[1::2]:
        if (updated := assistant.get("todos")) is not None:
            todos = clean_todos(updated)
        _touched_from_memory(assistant.get("memory"), touched)
    extra: dict[str, object] = {}
    if todos:
        extra["todos"] = todos
    if touched:
        extra["touched"] = touched[-50:]
    return extra


def _summarize_chunk(
    service: ChatService,
    limit: int,
    body: str,
    cancelled: Callable[[], bool],
    spent: list[Spent],
) -> str | None:
    prompt = SUMMARY_PROMPT.format(words=max(80, limit * 3 // 5))
    base_system = prompt.replace("the owner", "the user").replace("owner", "user")
    stricter = False
    for _ in range(2):
        if cancelled():
            msg = "Compaction cancelled"
            raise ChatStoppedError(msg)
        system = (
            f"{base_system} Be even more concise: stay strictly under "
            f"{max(60, limit * 3 // 10)} words and keep only essential facts."
            if stricter
            else base_system
        )
        message = service.model.chat(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": body + SUMMARY_ASK},
            ],
            [],
            timeout_s=SUMMARY_TIMEOUT_S,
            max_tokens=limit,
            thinking=None,
            cancelled=cancelled,
        )
        spent[0] += Spent.from_usage(message.get("usage"))
        text = visible_answer(message_text(message)).strip()
        if message.get("finish_reason") == "length":
            stricter = True
            continue
        if is_summary(text, body):
            return text
    return None


def _summarize_web(
    service: ChatService,
    planned: _Plan,
    cancelled: Callable[[], bool],
    spent: list[Spent],
) -> str | None:
    """Run the structured compaction call with one concise retry on length."""
    window = service.model_status().context or DEFAULT_WINDOW
    written = summary_tokens(window, SUMMARY_TOKENS)
    room = max(1, window - 2 * written - 600)
    if room < written:
        return None
    previous = str(planned.prior.get("summary", "")) if planned.prior else ""
    summary = previous.strip()
    escaped_focus = planned.focus.replace("<", "&lt;").replace(">", "&gt;")
    focus_line = (
        f"User focus (prioritize keeping details relevant to this): {escaped_focus}\n"
        if planned.focus
        else ""
    )
    prev_cost = min(len(summary) + 3 * (summary.count("<") + summary.count(">")), room)
    chunk_room = max(256, room * 2 - prev_cost - len(focus_line))
    for chunk in summary_chunks(planned.formatted, chunk_room):
        inner = (
            f"Previous notes:\n{summary}\n\nConversation data:\n{chunk}"
            if summary
            else f"Conversation data:\n{chunk}"
        )
        escaped = inner.replace("<", "&lt;").replace(">", "&gt;")
        body = f'{focus_line}<data origin="memory">{escaped}</data>'
        got = _summarize_chunk(service, written, body, cancelled, spent)
        if not got:
            return None
        summary = got
    return summary or None


def _split(turns: list[Turn], window: int) -> tuple[int, int]:
    """Return how many exchanges to fold, 0 when it is not worth it, and what the rest take.

    The newest stay word for word while they are small. A long one is folded as well: kept whole,
    it alone would fill the window again.
    """
    for keep in KEEP_RECENT:
        fold = len(turns) - keep
        kept = sum(t.cost() for t in turns[max(0, fold) :])
        if fold <= 0 or (keep and kept > window * KEEP_SHARE):
            continue
        if sum(len(_format_turn(t, sys.maxsize)) for t in turns[:fold]) >= MIN_PREFIX:
            return fold, kept
    return 0, 0


def _plan_compaction(
    history: Chats, key: str, focus: str, window: int
) -> _Plan | tuple[dict[str, object], HTTPStatus]:
    found = history.get(key, with_images=True, with_memory=True)
    if found is None:
        return {"error": contract.TEXTS["chats"]["missing"]}, HTTPStatus.NOT_FOUND
    _, messages = found
    seqs = turn_seqs(history, key)
    pairs = list(zip(messages[::2], messages[1::2], strict=True))
    if len(seqs) != len(pairs):
        return {"error": "Chat changed while preparing compaction."}, HTTPStatus.CONFLICT
    prior = history.memory_summary(key)
    boundary = int(prior["folded"]) if prior else 0
    turns = list(starmap(remembered_turn, pairs[boundary:]))
    folded, kept_tokens = _split(turns, window)
    if not folded:
        return {
            "compacted": False,
            "reason": contract.TEXTS["compaction"]["too_little"],
        }, HTTPStatus.OK
    room = 2 * max(1, window - 2 * summary_tokens(window, SUMMARY_TOKENS) - 600)
    limit = result_limit([m for t in turns[:folded] for m in t.work], room)
    formatted = [_format_turn(turn, limit) for turn in turns[:folded]]
    return _Plan(
        key=key,
        focus=focus,
        messages=messages,
        prior=prior,
        seqs=seqs,
        upto_seq=seqs[boundary + folded - 1],
        fold_count=folded,
        formatted=formatted,
        kept_tokens=kept_tokens,
    )


def _commit_compaction(
    service: ChatService,
    history: Chats,
    planned: _Plan,
    summary: str | None,
) -> tuple[dict[str, object], HTTPStatus]:
    if not summary:
        return {
            "error": "Jarvis couldn't produce a complete summary. History is unchanged.",
        }, HTTPStatus.BAD_GATEWAY
    previous = str(planned.prior.get("summary", "")) if planned.prior else ""
    raw_chars = sum(len(item) for item in planned.formatted)
    if len(summary) + MIN_SAVINGS >= len(previous) + raw_chars:
        return {
            "compacted": False,
            "reason": "Compacting wouldn't save enough space yet. History is unchanged.",
        }, HTTPStatus.OK
    window = service.model_status().context or DEFAULT_WINDOW
    before_tokens = (
        estimate_tokens(previous)
        + sum(estimate_tokens(item) for item in planned.formatted)
        + planned.kept_tokens
    )
    after_tokens = estimate_tokens(summary) + planned.kept_tokens
    context = {"used": after_tokens, "window": window, "estimated": True}
    payload: dict[str, Any] = {
        "summary": summary,
        "outside": True,
        "private": True,
        **_extract_rehydration(planned.messages, planned.prior),
    }
    if not save_compaction(
        history, planned.key, planned.upto_seq, payload, context=context, expected=planned.seqs
    ):
        return {
            "error": "Chat changed before compaction could be saved. History is unchanged.",
        }, HTTPStatus.CONFLICT
    return {
        "compacted": True,
        "folded": planned.fold_count,
        "before": before_tokens,
        "after": after_tokens,
        "context": context,
    }, HTTPStatus.OK


def compact_request(
    site: Site,
    history: Chats,
    profile: str,
    body: dict[str, object],
    session: str = "",
) -> tuple[dict[str, object], HTTPStatus]:
    """Enforce account limits, then compact a chat for `POST /api/chats/compact`."""
    if refused := site.usage_store().usage(profile).refusal(time.time()):
        return {"error": refused, "limit": True}, HTTPStatus.TOO_MANY_REQUESTS
    store = site.auth_store
    if store is not None:
        store.touch_activity(profile, "Compacted a chat")
    alive = None if store is None else lambda: store.approved(profile)
    return compact_chat(
        site.chat, history, profile, body, CompactOptions(session=session, alive=alive)
    )


def _acquire_slot(
    service: ChatService,
    history: Chats,
    profile: str,
    key: str,
    session: str,
) -> _Slot | tuple[dict[str, object], HTTPStatus]:
    stop = threading.Event()
    try:
        ticket = service.admit(profile, uuid4().hex, stop, session=session, chat=key)
    except ChatBusyError, ChatElsewhereError:
        return {
            "error": "Wait for the current reply to finish before compacting.",
        }, HTTPStatus.CONFLICT
    except ChatDrainingError:
        return {
            "error": "Jarvis is restarting. Try compacting again in a moment.",
        }, HTTPStatus.SERVICE_UNAVAILABLE
    except ChatStoppedError:
        return CANCELLED
    lease = ProfileLease()
    try:
        lease.acquire(runs_folder(history.file.parent))
    except BlockingIOError:
        service._leave(ticket)  # ruff: ignore[private-member-access] - matching ChatService cleanup path
        return {
            "error": "Wait for the current reply to finish before compacting.",
        }, HTTPStatus.CONFLICT
    except BaseException:
        service._leave(ticket)  # ruff: ignore[private-member-access] - never strand ticket in queue
        raise
    return _Slot(ticket=ticket, lease=lease, stop=stop)


def compact_chat(
    service: ChatService,
    history: Chats,
    profile: str,
    body: dict[str, object],
    options: CompactOptions | None = None,
) -> tuple[dict[str, object], HTTPStatus]:
    """Manually compact older turns of a Web chat under the profile lease and model queue."""
    opts = options or CompactOptions()
    try:
        key = chat_id(body.get("chat"))
    except ValueError, TypeError:
        return {"error": contract.TEXTS["chats"]["invalid"]}, HTTPStatus.BAD_REQUEST
    acquired = _acquire_slot(service, history, profile, key, opts.session)
    if not isinstance(acquired, _Slot):
        return acquired
    ticket, lease, stop = acquired.ticket, acquired.lease, acquired.stop

    def cancelled() -> bool:
        return stop.is_set() or (opts.alive is not None and not opts.alive())

    try:
        with service.seated(ticket, waiting=lambda _place: cancelled()):
            return compact_held(service, history, key, body.get("focus", ""), cancelled)
    except ChatStoppedError:
        return CANCELLED
    finally:
        lease.release()


def compact_held(
    service: ChatService,
    history: Chats,
    key: str,
    focus: object,
    cancelled: Callable[[], bool],
) -> tuple[dict[str, object], HTTPStatus]:
    """Compact a chat whose profile and turn of the model the caller holds, and count the tokens."""
    spent = [Spent()]
    try:
        return compact_seated(service, history, key, _clean_focus(focus), cancelled, spent)
    except ChatStoppedError:
        return CANCELLED
    except ModelError, ModelCancelledError:
        return {
            "error": "Jarvis couldn't summarize this chat right now. History is unchanged.",
        }, HTTPStatus.SERVICE_UNAVAILABLE
    finally:
        if service.on_spent is not None and (spent[0].prompt or spent[0].completion):
            service.on_spent(history.file.parent.name, spent[0])


def compact_seated(  # ruff: ignore[too-many-parameters,too-many-positional-parameters] - the caller owns the model seat and token counter
    service: ChatService,
    history: Chats,
    key: str,
    focus: str,
    cancelled: Callable[[], bool],
    spent: list[Spent],
) -> tuple[dict[str, object], HTTPStatus]:
    """Use the caller's existing profile lease and model seat.

    Raises:
        ChatStoppedError: Authority was lost or the caller stopped before saving.
    """
    window = service.model_status().context or DEFAULT_WINDOW
    planned = _plan_compaction(history, key, _clean_focus(focus), window)
    if not isinstance(planned, _Plan):
        return planned
    started = time.monotonic()
    summary = _summarize_web(service, planned, cancelled, spent)
    if cancelled():
        raise ChatStoppedError
    result, status = _commit_compaction(service, history, planned, summary)
    if result.get("compacted"):
        result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        result["summary_tokens"] = sum(item.prompt + item.completion for item in spent)
    return result, status


def compact_run(
    service: ChatService, job: _Job, request: _Request, cancelled: Callable[[], bool]
) -> None:
    """Compact a queued command without readmitting it or adding an exchange.

    Raises:
        ChatStoppedError: The caller stopped before the summary was saved.
    """
    run = job.run
    run.emit("started", kind="compact", id=run.chat, title=run.title)
    run.emit("progress", phase="compacting")
    spent = [Spent()]
    try:
        if request.key is None:
            result: dict[str, object] = {
                "compacted": False,
                "reason": "Nothing to compact yet.",
            }
        else:
            result, _ = compact_seated(
                service,
                request.chats,
                run.chat,
                request.words.removeprefix("/compact"),
                cancelled,
                spent,
            )
    except ModelError, ModelCancelledError:
        if cancelled():
            raise ChatStoppedError from None
        result = {"error": "Compaction failed. History is unchanged."}
    finally:
        if service.on_spent is not None and (spent[0].prompt or spent[0].completion):
            service.on_spent(run.profile, spent[0])
    service._end(job.ticket)  # ruff: ignore[private-member-access] - finish the admitted run
    if "error" in result:
        run.emit("error", **result)
    else:
        run.emit("compacted", **result)
        run.emit("done", kind="compact", text="", **result)
