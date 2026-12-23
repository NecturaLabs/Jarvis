"""What a page asks of its profile's running request and of a chat's queue (ADR 0055).

Stop and steer name the run by its request or, from a page that did not send it, by its chat.
The queue's routes add, edit, remove and send now a chat's waiting messages; when a run ends,
`go_on` starts the next one by itself, whoever follows the chat.
"""

import logging
import sqlite3
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from jarvis import config, contract
from jarvis.transcript import SUFFIX, thaw_transcript
from jarvis_host.webchat import maintenance, run_meta
from jarvis_host.webchat.chat import (
    ChatBusyError,
    ChatDrainingError,
    ChatStoppedError,
    transcript_folder,
)
from jarvis_host.webchat.images import MAX_IMAGES_PER_TURN, ImageUploadError, image_id
from jarvis_host.webchat.profilefiles import held
from jarvis_host.webchat.queue import (
    MAX_QUEUED,
    MAX_QUEUED_ALL,
    Queued,
    QueueFullError,
    QueueView,
    compact_text,
)
from jarvis_host.webchat.run_meta import MAX_INPUT
from jarvis_host.webchat.runs import BUSY_ELSEWHERE, NO_RUN, RESTARTING, runs_folder
from jarvis_host.webchat.speech import audio_format, clip_id
from jarvis_host.webchat.store import MAX_CHATS, chat_id
from jarvis_host.webchat.titles import provisional_title

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.runs import Run, Subscription
    from jarvis_host.webchat.server import Site
    from jarvis_host.webchat.store import Chats

_REFUSED = (ChatBusyError, ChatDrainingError, ChatStoppedError, sqlite3.Error, OSError)
ROUTES = frozenset(
    {
        "/api/stop",
        "/api/steer",
        "/api/queue/add",
        "/api/queue/edit",
        "/api/queue/remove",
        "/api/queue/send",
    }
)
LOG = logging.getLogger(__name__)
TEXTS: dict[str, str] = contract.TEXTS["chats"]
FOLLOW_WAIT_S = 5.0  # how long a follow waits for the run a chat's queue is starting
_SAID: dict[str, str] = contract.TEXTS["message"]
_WAITING: dict[str, str] = contract.TEXTS["queue"]
INVALID = _SAID["invalid"]
WORDS = _SAID["words"].format(most=f"{MAX_INPUT:,}")
FULL = _WAITING["full"].format(chat=MAX_QUEUED, account=MAX_QUEUED_ALL)
MAX_AT = 1000  # the largest index `/api/queue/add` takes; a larger one is a mistake
GONE, NOT_STARTED = _WAITING["gone"], _WAITING["not_started"]

type Answer = tuple[dict[str, object], HTTPStatus]

# The Rust program alone answers for the requests it keeps. It could not, or this were not asked.
_KEPT_ELSEWHERE: Answer = ({"error": RESTARTING}, HTTPStatus.SERVICE_UNAVAILABLE)


@dataclass(frozen=True, slots=True)
class Sender:
    """Who asks: whether they are the owner, their browser session, and if the profile may go on."""

    web_owner: bool
    session: str
    alive: Callable[[], bool] | None


@dataclass(frozen=True, slots=True)
class Ended:
    """A run whose model turn was let go, and the words its request never took."""

    chats: Chats
    alive: Callable[[], bool] | None
    run: Run
    left: list[dict[str, str]]
    session: str


def answer(
    service: ChatService, chats: Chats, path: str, body: dict[str, object], sender: Sender
) -> Answer:
    """Answer one of `ROUTES` for the profile `chats` belongs to."""
    if service.keeper is not None:
        return _KEPT_ELSEWHERE
    handlers: dict[str, Callable[[ChatService, Chats, dict[str, object], Sender], Answer]] = {
        "/api/stop": _stop,
        "/api/steer": _steer,
        "/api/queue/add": _add,
        "/api/queue/edit": _edit,
        "/api/queue/remove": _remove,
        "/api/queue/send": _send,
    }
    return handlers[path](service, chats, body, sender)


def unsaved_chats(service: ChatService, root: Path) -> dict[str, object]:
    """Return what only the server knows of a profile's chats: which wait, and which one runs.

    A chat's title is its running request's, or its first words.
    """
    if service.keeper is not None:
        return service.keeper.chats(root.name)
    waiting: list[dict[str, object]] = []
    for chat, first, count in service.queues.waiting(root):
        run = service.run_of(root.name, chat)
        title = (run.title if run else "") or provisional_title(first.text)
        waiting.append({"id": chat, "title": title, "waiting": count})
    running = None
    if (run := service.run_of(root.name)) is not None:
        title = run.title or provisional_title(run.words)
        running = {"id": run.chat, "title": title, "running": True}
    return {"waiting": waiting, "running": running}


def chat_list(service: ChatService, history: Chats) -> list[dict[str, object]]:
    """Return the profile's chats for the sidebar: the saved ones, and those that only hold a queue.

    A new chat's first request is not saved until it ends, so a chat whose first messages only
    wait for a run elsewhere has no saved turn: it is listed first with `waiting`, how many wait,
    and a title from its running request or its first words, until its queue is empty. A new
    chat whose first request still runs is listed first too, with `running`.
    """
    rows: list[dict[str, object]] = [dict(row) for row in history.recent()]
    saved = {row["id"] for row in rows}
    known = unsaved_chats(service, history.file.parent)
    only_queued = [
        row for row in cast("list[dict[str, object]]", known["waiting"]) if row["id"] not in saved
    ]
    running = cast("dict[str, object] | None", known["running"])
    if running is not None and running["id"] not in saved | {row["id"] for row in only_queued}:
        # A new chat whose first reply still runs: a reload must not lose it from the list.
        only_queued.insert(0, running)
    return [*only_queued, *rows]


def end_session(service: ChatService, root: Path, session: str) -> None:
    """Drop what a browser session queued and stop what it runs, once it is signed out."""
    if service.keeper is None:
        service.queues.drop_session(root, session)
    service.stop_session(root.name, session)


def end_profile(service: ChatService, root: Path) -> None:
    """Drop all that a revoked account queued and stop what it runs."""
    if service.keeper is not None:
        service.keeper.stop_profile(root.name, clears=True)
        return
    service.queues.clear(root)
    service.stop_profile(root.name)


def running(service: ChatService, profile: str) -> dict[str, object] | None:
    """Return the profile's running request as a page that opens is told of it."""
    if service.keeper is not None:
        return service.keeper.run(profile)
    run = service.run_of(profile)
    return run.info() if run is not None else None


def thaw(root: Path, session: str) -> None:
    """Restore a chat's transcript, ready for its next request."""
    with suppress(OSError), held(root, transcript_folder(root), make=False) as transcripts:
        thaw_transcript(transcripts / f"{session}{SUFFIX}")


def going_on(service: ChatService, root: Path, chat: str) -> dict[str, Any]:
    """Return what only the server knows of a chat: its run, what steers that, and its queue.

    A message between the queue and its run is waited for until it runs.
    """
    if service.keeper is not None:
        return service.keeper.chat(root.name, chat)
    run, queue = service.run_of(root.name, chat), service.queues.view(root, chat)
    if run is None and not queue["items"]:
        run = await_run(service, root, chat)
    return {
        "running": run.info() if run is not None else None,
        "steers": run.steers() if run is not None else [],
        "queue": queue,
    }


def chat_detail(
    service: ChatService, history: Chats, raw_key: str, *, paged: bool = False
) -> dict[str, object] | None:
    """Return a chat as the page opens it: its messages and settings, its run and its queue."""
    try:
        key = chat_id(raw_key)
        found = history.get(key, with_images=True, identified=True, paged=paged)
    except ValueError, TypeError:
        return None
    now = going_on(service, history.file.parent, key)
    run = now["running"]
    if found is None and run is None and not now["queue"]["items"]:
        # or it was saved since the first look
        found = history.get(key, with_images=True, identified=True, paged=paged)
        if found is None:
            return None
    detail: dict[str, object] = {"id": key}
    if found is None:  # a new chat's first request is not saved until it ends
        detail |= {"title": run["title"] if run else "", "messages": []}
    else:
        detail["title"], detail["messages"] = found
        thaw(history.file.parent, history.session(key))
        if effort := history.effort(key):
            detail["effort"] = effort
        if (context := history.context(key)) is not None:
            detail["context"] = context
        if run is not None:
            run = {name: value for name, value in run.items() if name not in {"chat", "title"}}
    if run is not None:
        detail["running"] = run
        if now["steers"]:
            detail["steers"] = now["steers"]
    detail["queue"] = now["queue"]
    return detail


def chat_response(
    service: ChatService, history: Chats, params: dict[str, list[str]]
) -> dict[str, object] | None:
    """Read a chat or the deferred activity of one identified reply."""
    (key,) = params.get("chat", [])
    if "activity" in params:
        (request,) = params["activity"]
        return {"steps": history.activity(chat_id(key), request)}
    return chat_detail(service, history, key, paged=params.get("paged") == ["1"])


def speak_reply(history: Chats, body: dict[str, object]) -> tuple[str, str] | None:
    """Match the saved turn by stable ID, accepting old positional clients."""
    try:
        key = chat_id(body.get("chat"))
        found = history.get(key, identified=True)
    except ValueError, TypeError:
        return None
    if not found:
        return None
    for i, answer in enumerate(found[1][1::2]):
        if "request" in body:
            if isinstance(body["request"], str) and answer.get("request") == body["request"]:
                return key, answer["content"]
        elif type(body.get("turn")) is int and body["turn"] == i:
            return key, answer["content"]
    return None


def follow(
    service: ChatService, history: Chats, body: dict[str, object]
) -> Subscription | dict[str, object]:
    """Subscribe to the requested job or recover its committed terminal event.

    Raises:
        ValueError: A cursor or request identifier is invalid.
    """
    chat = chat_id(body.get("chat"))
    request = chat_id(body["request"]) if "request" in body else ""
    after = body.get("after", 0)
    if type(after) is not int or after < 0:
        raise ValueError
    run = followed(service, history, chat, request)
    return run if isinstance(run, dict) else run.subscribe(after)


def followed(
    service: ChatService, history: Chats, chat: str, request: str
) -> Run | dict[str, object]:
    """Return the run a page follows in `chat`, or the event that says what became of it."""
    if (
        request
        and not service.run_of(history.file.parent.name, chat)
        and (saved := history.committed(chat, request))
    ):
        return saved
    run = await_run(service, history.file.parent, chat)
    if run and (not request or run.request == request):
        return run
    if request and (saved := history.committed(chat, request)):
        return saved
    return {"type": "error", "error": NO_RUN}


def await_run(service: ChatService, root: Path, chat: str) -> Run | None:
    """Return the run going on in `chat`, waiting a moment for one its queue is starting.

    It does not wait when no run can start in `chat` now: the service is restarting, or the
    profile's run is going on in another chat.
    """
    end = time.monotonic() + FOLLOW_WAIT_S
    while service.run_of(root.name, chat) is None and time.monotonic() < end:
        if (
            service.draining
            or service.run_of(root.name) is not None
            or not service.queues.expects(root, chat)
        ):
            break
        time.sleep(0.05)
    return service.run_of(root.name, chat)  # it may have started since the last look


def go_on(  # ruff: ignore[too-many-parameters] - the run's end and how its words were to be sent
    service: ChatService,
    ended: Ended,
    *,
    asked: bool,
    web_owner: bool,
    speak: bool,
    opus: bool,
    effort: str,
) -> None:
    """Start what the chat's queue holds next, as the way its run ended allows.

    Words the request never took wait first in the chat's queue; `ended.left` holds none when a
    sign-out or a revoked profile stopped it. After `done`, or `stopped` by the person (`asked`),
    the chat's next message starts, else the oldest waiting elsewhere. After `error` the message
    the run sent goes back first in the chat's queue, which is held, and another chat's goes on.
    After a stop that was a sign-out, a revoked profile or a restart, nothing starts.
    """
    root, chat, outcome = ended.chats.file.parent, ended.run.chat, ended.run.outcome
    for words in reversed(ended.left):
        item = Queued(
            words["text"],
            id=words["id"],
            speak=speak,
            opus=opus,
            effort=effort,
            web_owner=web_owner,
            session=ended.session,
        )
        _put_back(service, root, chat, item)
    sent = service.queues.finished(root, ended.run.request)
    if outcome == "error":
        if sent is not None:  # its reply failed before it was saved: the message is first again
            _put_back(service, root, chat, sent)
        service.queues.hold(root, chat, held=True)
    if outcome == "done" or (outcome == "stopped" and asked):
        start_next(service, ended.chats, ended.alive, prefer=chat)
    elif outcome == "error":
        start_next(service, ended.chats, ended.alive)


def start_next(
    service: ChatService,
    chats: Chats,
    alive: Callable[[], bool] | None,
    prefer: str = "",
) -> Run | None:
    """Start the next queued message when the profile has nothing running.

    It is `prefer`'s first, else the one that waits longest in a chat whose queue is not held.
    """
    root = chats.file.parent
    if service.draining or service.holds(root.name) or (alive is not None and not alive()):
        return None
    chat = prefer if prefer and service.queues.has(root, prefer) else service.queues.oldest(root)
    # Signed-in sites supply a profile liveness check. Their restored entries
    # lack an issuing session, so they must wait for explicit selection.
    item = service.queues.pop(root, chat, require_session=alive is not None) if chat else None
    if chat is None or item is None:
        return None
    return _start(service, chats, chat, item, alive)


def _start(
    service: ChatService,
    chats: Chats,
    chat: str,
    item: Queued,
    alive: Callable[[], bool] | None,
) -> Run | None:
    """Start a queued message as a run of its chat; put it back first when it cannot start."""
    root, request = chats.file.parent, uuid4().hex
    try:
        return service.start_run(
            chats,
            chat if chats.get(chat) is not None else None,
            item.text,
            request=request,
            session=item.session,
            queue_kind=item.kind,
            images=item.images,
            alive=alive,
            web_owner=item.web_owner,
            speak=item.speak,
            opus=item.opus,
            effort=item.effort,
            new_chat=chat,
            before_start=lambda run: _begin(service, root, chat, item, run),
        )
    except Exception as error:
        if not isinstance(error, _REFUSED):
            LOG.exception("A queued web chat message could not start.")
        service.queues.finished(root, request)
        _put_back(service, root, chat, item)
        return None
    finally:
        service.queues.started(root, chat)


def _begin(service: ChatService, root: Path, chat: str, item: Queued, run: Run) -> None:
    """Tell every page the queue shrank, and keep the message until its run ends."""
    service.queues.began(root, run.request, item)
    run.emit("queue", **service.queues.view(root, chat))


def _put_back(service: ChatService, root: Path, chat: str, item: Queued) -> None:
    """Return a message to the front of its chat's queue; say so when the queue has no room."""
    try:
        service.queues.add(root, chat, item, front=True)
    except QueueFullError:
        LOG.warning("A queued web chat message was dropped: its queue is full.")


def _named(body: dict[str, object]) -> tuple[str, str] | None:
    """Return the `(request, chat)` a stop or steer names ("" for one not given), or None."""
    try:
        request = "" if body.get("request") is None else chat_id(body.get("request"))
        chat = "" if body.get("chat") is None else chat_id(body.get("chat"))
    except ValueError, TypeError:
        return None
    return (request, chat) if request or chat else None


def _words(body: dict[str, object]) -> str | None:
    words = body.get("message")
    if not isinstance(words, str) or not words.strip() or len(words) > MAX_INPUT:
        return None
    return words.strip()


def _run_chat(service: ChatService, profile: str, request: str, chat: str) -> str:
    """Return the chat of the profile's running request that `request` or `chat` names, or ""."""
    run = service.run_of(profile)
    if run is not None and ((request and run.request == request) or run.chat == chat):
        return run.chat
    return ""


def _tell(service: ChatService, chats: Chats, chat: str) -> QueueView:
    """Return the chat's queue, and give it to every page following the chat's run."""
    view = service.queues.view(chats.file.parent, chat)
    if (run := service.run_of(chats.file.parent.name, chat)) is not None:
        run.emit("queue", **view)
    return view


def _stop(service: ChatService, chats: Chats, body: dict[str, object], _sender: Sender) -> Answer:
    if (named := _named(body)) is None:
        return {"error": INVALID}, HTTPStatus.BAD_REQUEST
    folder = runs_folder(chats.file.parent)
    stopped = service.stop(chats.file.parent.name, *named) or run_meta.stop_cut(folder, *named)
    if not stopped and named[0]:  # it may come yet, even after a restart
        run_meta.keep_stop(folder, named[0])
    return {"stopped": stopped}, HTTPStatus.OK


def _steer(service: ChatService, chats: Chats, body: dict[str, object], sender: Sender) -> Answer:
    """Add words to the running request; words it cannot take wait first in its chat's queue."""
    named, words = _named(body), _words(body)
    if named is None:
        return {"error": INVALID}, HTTPStatus.BAD_REQUEST
    if words is None:
        return {"error": WORDS}, HTTPStatus.BAD_REQUEST
    profile = chats.file.parent.name
    chat = _run_chat(service, profile, *named)
    entry = _queued(words, body, sender)
    if service.steer(profile, named[0], entry, named[1]):
        if body.get("identified") is True and (run := service.run_of(profile, chat or named[1])):
            run.emit("steers", items=run.steers())
        return {
            "steered": True,
            **({"id": entry.id} if body.get("identified") is True else {}),
        }, HTTPStatus.OK
    chat = chat or named[1]
    if not chat:
        return {"steered": False}, HTTPStatus.OK
    try:
        service.queues.add(chats.file.parent, chat, entry, front=True)
    except QueueFullError:
        return {"error": FULL}, HTTPStatus.TOO_MANY_REQUESTS
    view = _tell(service, chats, chat)
    start_next(service, chats, sender.alive)  # the run may have ended meanwhile
    return {"steered": False, "chat": chat, "queue": view}, HTTPStatus.OK


def _queued(
    words: str,
    body: dict[str, object],
    sender: Sender,
    *,
    kind: str = "message",
    priority: bool = False,
) -> Queued:
    """A message to wait, sent the way the page asks: speech, its format and thinking effort."""
    speak, effort = body.get("speak") is True, body.get("effort")
    return Queued(
        words,
        speak=speak,
        opus=speak and audio_format(body.get("audio", "wav")) == "opus",
        effort=effort if isinstance(effort, str) and effort in config.EFFORTS else "",
        web_owner=sender.web_owner,
        session=sender.session,
        kind=kind,
        priority=priority,
    )


def _queue_message(
    service: ChatService, chats: Chats, body: dict[str, object]
) -> tuple[str, str, tuple[str, ...]] | str:
    """Validate the entire replacement before changing the queue or stopping a run."""
    kind = body.get("kind", "message")
    if not isinstance(kind, str) or kind not in {"message", "compact"}:
        return INVALID
    images: tuple[str, ...] = ()
    words = _words(body)
    if "images" in body:
        if kind != "message":
            return INVALID
        parsed = parse_reply(body, vision=service.vision_enabled())
        if isinstance(parsed, str):
            return parsed
        _, words, _, images, *_ = parsed
        try:
            service.images.check_pending(chats.file.parent, images)
        except ImageUploadError as exc:
            return str(exc)
    if words is None:
        return WORDS
    return kind, words, images


def _add(service: ChatService, chats: Chats, body: dict[str, object], sender: Sender) -> Answer:  # ruff: ignore[too-many-return-statements] - separate input and admission failures
    """Queue a message in a chat named by its ID, by its running request, or in a new chat.

    It goes last, or at index `at` (0-based, clamped to the queue's length) when the page puts
    back a message it removed.
    """
    parsed = _queue_message(service, chats, body)
    if isinstance(parsed, str):
        return {"error": parsed}, HTTPStatus.BAD_REQUEST
    kind, words, images = parsed
    interrupt = body.get("interrupt") is True
    profile = chats.file.parent.name
    try:
        chat = "" if body.get("chat") is None else chat_id(body.get("chat"))
        request = "" if body.get("request") is None else chat_id(body.get("request"))
    except ValueError, TypeError:
        return {"error": INVALID}, HTTPStatus.BAD_REQUEST
    if interrupt and kind == "message" and not request:
        return {"error": INVALID}, HTTPStatus.BAD_REQUEST
    if not chat and request and not (chat := _run_chat(service, profile, request, "")):
        return {"error": NO_RUN}, HTTPStatus.CONFLICT
    at = body.get("at")
    if at is not None and (type(at) is not int or not 0 <= at <= MAX_AT):
        return {"error": INVALID}, HTTPStatus.BAD_REQUEST
    if kind == "compact" and (not chat or not compact_text(words)):
        return {"error": INVALID}, HTTPStatus.BAD_REQUEST
    chat = chat or uuid4().hex  # a new chat: its first message waits for a run elsewhere
    active = service.run_of(profile, chat) if interrupt else None
    if active and request and request != active.request:
        return {"error": NO_RUN}, HTTPStatus.CONFLICT
    try:
        service.queues.add(
            chats.file.parent,
            chat,
            replace(_queued(words, body, sender, kind=kind, priority=interrupt), images=images),
            at=at,
            front=interrupt,
        )
    except QueueFullError:
        return {"error": FULL}, HTTPStatus.TOO_MANY_REQUESTS
    view = _tell(service, chats, chat)
    if active is not None:
        service.stop(profile, active.request, settle=kind == "message", replaced=True)
    started = start_next(service, chats, sender.alive, prefer=chat if interrupt else "")
    return {
        "chat": chat,
        "queue": service.queues.view(chats.file.parent, chat) if started else view,
        **({"run": {"chat": started.chat, "request": started.request}} if started else {}),
    }, HTTPStatus.OK


def _item(body: dict[str, object]) -> tuple[str, str] | None:
    try:
        return chat_id(body.get("chat")), chat_id(body.get("id"))
    except ValueError, TypeError:
        return None


def _edit(service: ChatService, chats: Chats, body: dict[str, object], _sender: Sender) -> Answer:
    named, words = _item(body), _words(body)
    if named is None:
        return {"error": INVALID}, HTTPStatus.BAD_REQUEST
    if words is None:
        return {"error": WORDS}, HTTPStatus.BAD_REQUEST
    active = service.run_of(chats.file.parent.name, named[0])
    if active and active.inbox and active.inbox.change(named[1], text=words):
        return _steer_view(service, chats, active), HTTPStatus.OK
    if not service.queues.edit(chats.file.parent, *named, words):
        return {"error": GONE}, HTTPStatus.NOT_FOUND
    return {"queue": _tell(service, chats, named[0])}, HTTPStatus.OK


def _steer_view(service: ChatService, chats: Chats, active: Run) -> dict[str, object]:
    waiting = active.steers()
    active.emit("steers", items=waiting)
    return {"queue": _tell(service, chats, active.chat), "steers": waiting}


def _remove(service: ChatService, chats: Chats, body: dict[str, object], _sender: Sender) -> Answer:
    if (named := _item(body)) is None:
        return {"error": INVALID}, HTTPStatus.BAD_REQUEST
    active = service.run_of(chats.file.parent.name, named[0])
    if active and active.inbox and (words := active.inbox.change(named[1])):
        return {
            "item": {"id": named[1], "text": words},
            **_steer_view(service, chats, active),
        }, HTTPStatus.OK
    if (item := service.queues.remove(chats.file.parent, *named)) is None:
        return {"error": GONE}, HTTPStatus.NOT_FOUND
    return {
        "item": {
            **item.shown(),
            **({"images": list(item.images), "text": item.text} if item.images else {}),
        },
        "queue": _tell(service, chats, named[0]),
    }, HTTPStatus.OK


def _send(service: ChatService, chats: Chats, body: dict[str, object], sender: Sender) -> Answer:  # ruff: ignore[too-many-return-statements] - distinguish stale, busy and refused starts
    """Prioritize one selected entry and settle this chat's active tools before dispatch."""
    if (named := _item(body)) is None:
        return {"error": INVALID}, HTTPStatus.BAD_REQUEST
    root, (chat, key) = chats.file.parent, named
    profile = root.name
    if (active := service.run_of(profile, chat)) is not None:

        def promote(words: str) -> None:
            entry = replace(
                _queued(words, body, sender, priority=True), id=key, session=active.issuer
            )
            service.queues.add(root, chat, entry, front=True)

        try:
            if not service.queues.prioritize(
                root, chat, key, session=sender.session, owner=sender.web_owner
            ) and not (active.inbox and active.inbox.change(key, transfer=promote)):
                return {"error": GONE}, HTTPStatus.NOT_FOUND
        except QueueFullError:
            return {"error": FULL}, HTTPStatus.TOO_MANY_REQUESTS
        view = _steer_view(service, chats, active)
        interrupted = service.stop(profile, active.request, chat, settle=True, replaced=True)
        if not interrupted:
            start_next(service, chats, sender.alive, prefer=chat)
        return {"interrupted": interrupted, **view}, HTTPStatus.OK
    if (item := service.queues.remove(root, chat, key)) is None:
        return {"error": GONE}, HTTPStatus.NOT_FOUND
    if (other := service.run_of(profile)) is not None or service.holds(profile):
        _put_back(service, root, chat, item)
        busy = {"busy_chat": other.chat} if other is not None else {}
        return {"error": BUSY_ELSEWHERE, **busy}, HTTPStatus.CONFLICT
    item = item.selected(sender.session, owner=sender.web_owner)
    if (run := _start(service, chats, chat, item, sender.alive)) is None:
        return _not_started(service, chats, chat)
    view = service.queues.view(root, chat)
    return {"run": {"chat": run.chat, "request": run.request}, "queue": view}, HTTPStatus.OK


def _not_started(service: ChatService, chats: Chats, chat: str) -> Answer:
    """Say why a message sent now did not start; it is first in its chat's queue again."""
    if (other := service.run_of(chats.file.parent.name)) is not None:  # another chat won the start
        return {"error": BUSY_ELSEWHERE, "busy_chat": other.chat}, HTTPStatus.CONFLICT
    view = _tell(service, chats, chat)
    return {"error": NOT_STARTED, "queue": view}, HTTPStatus.SERVICE_UNAVAILABLE


def _parse_images(body: dict[str, object], *, vision: bool) -> tuple[str, ...] | str:
    raw_images = body.get("images")
    if raw_images is None:
        return ()
    if not isinstance(raw_images, list) or len(raw_images) > MAX_IMAGES_PER_TURN:
        return _SAID["pictures"].format(most=MAX_IMAGES_PER_TURN)
    try:
        images = tuple(image_id(item) for item in raw_images)
    except ValueError, TypeError:
        return _SAID["picture"]
    if images and not vision:
        return _SAID["no_pictures"]
    return images


def parse_reply(
    body: dict[str, object], *, vision: bool
) -> tuple[str | None, str, str, tuple[str, ...], bool, bool, str] | str:
    """Validate `/api/send` fields, returning a tuple or a plain error message."""
    images = _parse_images(body, vision=vision)
    if isinstance(images, str):
        return images
    words = body.get("message")
    if not isinstance(words, str) or len(words) > MAX_INPUT or (not words.strip() and not images):
        return WORDS
    speak, effort = body.get("speak", False), body.get("effort", "")
    audio = audio_format(body.get("audio", "wav"))
    if (
        not isinstance(speak, bool)
        or not isinstance(effort, str)
        or effort not in {"", *config.EFFORTS}
        or audio is None
    ):
        return _SAID["options"]
    try:
        key = body.get("chat")
        chat = None if key is None else chat_id(key)
        clip = "" if body.get("clip") is None else clip_id(body.get("clip"))
    except ValueError, TypeError:
        return _SAID["chat"]
    return chat, words.strip(), clip, images, speak, audio == "opus", str(effort)


def delete_chat(
    service: ChatService, history: Chats, profile: str, body: dict[str, object]
) -> Answer:
    """Remove one of the profile's chats while none of its requests runs."""
    try:
        key = chat_id(body.get("chat"))
    except ValueError, TypeError:
        return {"error": TEXTS["invalid"]}, HTTPStatus.BAD_REQUEST
    if service.keeper is not None:
        return _KEPT_ELSEWHERE
    if service.holds(profile):
        return {"error": TEXTS["busy"]}, HTTPStatus.CONFLICT
    try:
        deleted = history.delete(key)
    except sqlite3.Error:
        LOG.exception("Could not update a chat database.")
        return {"error": TEXTS["kept"]}, HTTPStatus.INTERNAL_SERVER_ERROR
    dropped = service.queues.drop(history.file.parent, key)
    if not (deleted or dropped):
        return {"error": TEXTS["missing"]}, HTTPStatus.NOT_FOUND
    return {}, HTTPStatus.OK


def delete_chats(
    service: ChatService, history: Chats, profile: str, body: dict[str, object]
) -> Answer:
    """Remove several of the profile's chats at once while none of its requests runs."""
    raw = body.get("chats")
    try:
        keys = [chat_id(item) for item in raw] if isinstance(raw, list) else []
    except ValueError, TypeError:
        keys = []
    if not 0 < len(keys) <= MAX_CHATS:
        return {"error": TEXTS["choose"]}, HTTPStatus.BAD_REQUEST
    if service.keeper is not None:
        return _KEPT_ELSEWHERE
    if service.holds(profile):
        return {"error": TEXTS["busy"]}, HTTPStatus.CONFLICT
    try:
        deleted = history.delete_many(keys)
    except sqlite3.Error:
        LOG.exception("Could not update a chat database.")
        return {"error": TEXTS["all_kept"]}, HTTPStatus.INTERNAL_SERVER_ERROR
    for key in keys:
        if service.queues.drop(history.file.parent, key) and key not in deleted:
            deleted = [*deleted, key]
    return {"deleted": deleted}, HTTPStatus.OK


def queue_refusal(site: Site, profile: str, key: str, owner: bool) -> str:  # ruff: ignore[boolean-annotated-positional-parameter] - dispatch callback
    """Verify the issuing session and usage at dispatch."""
    store = site.auth_store
    if store is not None:
        user = store.session_by_key(key) if key else None
        if user is None or user.profile != profile or (owner and not user.owner):
            return contract.TEXTS["run"]["session_changed"]
    if maintenance.turns_away(site, profile):
        return maintenance.WORDS
    return site.usage_store().usage(profile).refusal(time.time()) or ""
