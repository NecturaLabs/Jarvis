"""Run the written Jarvis agent in an isolated browser profile."""

import base64
import binascii
import contextlib
import dataclasses
import json
import logging
import math
import queue
import sys
import threading
from pathlib import Path
from typing import IO, TYPE_CHECKING

from jarvis import config, contract
from jarvis.agent import Hooks, Progress
from jarvis.agent.constants import (
    MAINTENANCE,
    MODEL_DOWN,
    MODEL_MISSING,
    MODEL_NO_ROOM,
    MODEL_OFF,
    REMOTE_MODEL_DOWN,
)
from jarvis.efforts import KNOWN, Routing
from jarvis.model import ModelCancelledError, StrataModel
from jarvis.pictures import Picture
from jarvis.transcript import SESSION_ID
from jarvis_host.activity import progress_parts
from jarvis_host.app import build, files_boundary
from jarvis_host.media import watch
from jarvis_host.web.found import Found
from jarvis_host.webchat import download
from jarvis_host.webchat.attachments import UNREAD_PICTURES, attachment_note
from jarvis_host.webchat.childio import emit, log_at, log_to_server, start_heartbeat
from jarvis_host.webchat.proof import INTERRUPTED, Proof
from jarvis_host.webchat.reply_images import ShownImages
from jarvis_host.webchat.shell import operation, shut_web
from jarvis_host.webchat.site_tools import SiteTools
from jarvis_host.webchat.steps import COMPACTING, OperationSteps
from jarvis_host.webchat.taskcheck import site_complete, task_check
from jarvis_host.webchat.turn_memory import (
    clean_summary,
    format_rehydration,
    remembered_turn,
    snapshot_summary,
    snapshot_turn,
    trim_tail_boundary,
)
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.verification import without_echoes
from jarvis_host.webchat.videos import VideoRelay
from jarvis_host.webchat.web_state import restore_web_state, snapshot_web_state
from jarvis_host.webchat.webconfig import served_window, web_config
from jarvis_host.webchat.webfilter import NO_WEB, without_web

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis.agent import Agent
    from jarvis.memory import Turn
    from jarvis_host.webchat.store import Message

log = logging.getLogger(__name__)


class ModelTurns:
    """The model's turn, one per model call: ask the server, wait for its word, give it back.

    The agent runs each model call inside `with turns():` (`Hooks.model_turn`). The server grants
    turns first come, first served across every profile, so a long run lets others be answered
    between its own calls. `grant` is the server's `{"turn": "go"}`; `close` is its input
    ending, after which no turn is ever granted.
    """

    def __init__(self, send: Callable[[dict[str, object]], None] = emit) -> None:
        """Start with no turn granted."""
        self._send = send
        self._cond = threading.Condition()
        self._granted = False
        self._closed = False

    def grant(self) -> None:
        """The server gave the turn asked for."""
        with self._cond:
            self._granted = True
            self._cond.notify_all()

    def close(self) -> None:
        """The server will say no more: a call waiting for its turn is cancelled."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def _take(self) -> bool:
        """Take the turn if it was granted (the lock is held)."""
        granted, self._granted = self._granted, False
        return granted

    @contextlib.contextmanager
    def __call__(self) -> Generator[None]:
        """Hold the model's turn for the block (one model call).

        Raises:
            ModelCancelledError: the server's input ended before the turn was granted.
        """
        with self._cond:
            if self._closed:
                raise ModelCancelledError
            self._granted = False
        self._send({"turn": "want"})
        with self._cond:
            self._cond.wait_for(lambda: self._granted or self._closed)
            if not self._take():
                raise ModelCancelledError
        try:
            yield
        finally:
            self._send({"turn": "done"})


MAX_LOGIT_BIAS = 128
MAX_BIAS_WEIGHT = 100.0


def _todo_row(item: object) -> dict[str, object]:
    """Return one todo as the server takes it: its words, where it stands, what it is doing."""
    status = getattr(item, "status", "pending")
    row: dict[str, object] = {
        "content": str(getattr(item, "content", "")),
        "status": str(getattr(status, "value", status)),
    }
    active = getattr(item, "active_form", None) or getattr(item, "activeForm", None)
    if isinstance(active, str) and active:
        row["activeForm"] = active
    return row


def _stats(agent: Agent) -> dict[str, object]:
    """Collect safe numeric generation rate and context usage from one completed turn."""
    stats: dict[str, object] = {}
    rate = agent.last_rate()
    if rate is not None and rate > 0:
        stats["tps"] = round(rate, 1)
    ctx = agent.context_use()
    if ctx.window > 0:
        stats["context"] = {
            "used": ctx.used,
            "window": ctx.window,
            "turns": ctx.turns,
            "estimated": ctx.estimated,
        }
    return stats


MAX_PICTURES: int = contract.LIMITS["picture"]["per_message"]
MAX_PICTURE_BYTES: int = contract.LIMITS["picture"]["bytes"]
PICTURE_MIMES = frozenset(contract.CHOICES["reply_picture_type"])


def _pictures(raw: object) -> list[Picture]:
    """Return the pictures the server checked and re-encoded, skipping any malformed entry."""
    if not isinstance(raw, list):
        return []
    loaded: list[Picture] = []
    for item in raw[:MAX_PICTURES]:
        if not isinstance(item, dict):
            continue
        mime, data = item.get("mime"), item.get("data")
        width, height = item.get("width"), item.get("height")
        if mime not in PICTURE_MIMES or not isinstance(data, str):
            continue
        if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
            continue
        try:
            decoded = base64.b64decode(data, validate=True)
        except binascii.Error, ValueError:
            continue
        if 0 < len(decoded) <= MAX_PICTURE_BYTES:
            loaded.append(Picture("image", mime, decoded, width, height))
    return loaded


# What the agent says when the model cannot answer: about the service's machine, not the person's
# request, so the web chat says it is under maintenance instead.
MODEL_UNAVAILABLE = frozenset(
    {MODEL_DOWN, REMOTE_MODEL_DOWN, MODEL_MISSING, MODEL_NO_ROOM, MODEL_OFF}
)


def web_reply(reply: str) -> str:
    """Return the reply as the web chat gives it: maintenance when the model could not answer."""
    down = next((said for said in MODEL_UNAVAILABLE if reply.endswith(said)), None)
    return reply if down is None else reply.removesuffix(down) + MAINTENANCE


def _emit_progress_step(info: Progress, on_step: Callable[[dict[str, object]], None]) -> None:
    if info.doing == "reply":
        return
    parts = progress_parts(info.doing, info.tokens, info.rate)
    payload: dict[str, object] = {"kind": "progress", "label": parts.verb}
    if parts.tokens:
        payload["tokens"] = parts.tokens
    if parts.rate:
        payload["rate"] = parts.rate
    if info.step > 0:
        payload["step"] = info.step
    on_step(payload)


class SteerInbox:
    """Words the server sends while the request runs, one JSON line each (`{"steer": "..."}`).

    A reader thread takes them from `source` as they come; the agent takes them before its next
    model call (`take`), and `taken` hears how many it has taken in all, so the server knows which
    joined the request. The server's answer to a watched video (`{"watched": {...}}`) goes to
    `videos`; the server's grant of the model's turn (`{"turn": "go"}`) to `turns`. A line that is
    none of these ends the reading, as does the input's end, which also tells `videos` and `turns`
    no answer is coming.
    """

    def __init__(
        self,
        source: IO[str] | None = None,
        taken: Callable[[int], None] | None = None,
        videos: VideoRelay | None = None,
        turns: ModelTurns | None = None,
    ) -> None:
        """Start reading `source` (None: words come only through `put`)."""
        self._words: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._taken = taken
        self._videos = videos
        self._turns = turns
        self._count = 0
        if source is not None:
            threading.Thread(
                target=self.read, args=(source,), name="jarvis-web-steer", daemon=True
            ).start()

    def read(self, source: IO[str]) -> None:
        """Take steer and video lines from `source` until it ends or sends something else."""
        try:
            for line in source:
                try:
                    event = json.loads(line)
                except ValueError:
                    return
                if self._videos is not None and isinstance(event, dict) and "watched" in event:
                    self._videos.answer(event["watched"])
                    continue
                if self._turns is not None and isinstance(event, dict) and "turn" in event:
                    if event["turn"] == "go":
                        self._turns.grant()
                    continue
                text = event.get("steer") if isinstance(event, dict) else None
                if not isinstance(text, str):
                    return
                self.put(text)
        finally:
            if self._turns is not None:
                self._turns.close()  # no turn will be granted any more
            if self._videos is not None:
                self._videos.answer(None)  # a video still waiting gets no answer now

    def put(self, text: str) -> None:
        """Add words for the agent to take."""
        self._words.put(text)

    def waiting(self) -> bool:
        """Whether words wait to be taken."""
        return not self._words.empty()

    def take(self) -> list[str]:
        """Return the words waiting, in order, and tell `taken` the new total."""
        words: list[str] = []
        while True:
            try:
                words.append(self._words.get_nowait())
            except queue.Empty:
                break
        if words:
            self._count += len(words)
            if self._taken is not None:
                self._taken(self._count)
        return words


def _clean_logit_bias(raw: object) -> dict[str, float]:
    """Return a bounded, validated token-ID logit bias map from the request."""
    if not isinstance(raw, dict) or len(raw) > MAX_LOGIT_BIAS:
        return {}
    clean: dict[str, float] = {}
    for token_id, weight in raw.items():
        if not isinstance(token_id, str) or not token_id.isdigit():
            continue
        if isinstance(weight, int | float) and not isinstance(weight, bool):
            value = float(weight)
            if math.isfinite(value) and -MAX_BIAS_WEIGHT <= value <= MAX_BIAS_WEIGHT:
                clean[token_id] = value
    return clean


def build_hooks(  # ruff: ignore[too-many-parameters] - what a request relays to the server
    preview: Callable[[str], None],
    shown: ShownImages | None,
    on_step: Callable[[dict[str, object]], None] | None,
    steers: SteerInbox | None = None,
    *,
    turns: ModelTurns | None = None,
    report: Callable[[dict[str, object]], None] | None = None,
    proof: Proof | None = None,
) -> Hooks:
    """Build agent hooks that relay drafts, shown images, live step/progress events and steers.

    With `turns`, each model call runs inside the model's turn (`Hooks.model_turn`); with
    `report`, the context meter, compactions and checkpoints go on to the server as lines
    (`{"context": ...}`, `{"compacted": ...}`, `{"checkpoint": ...}`). A hook this version of
    the agent does not have is left out.
    """
    operations = OperationSteps(count=proof.record.step if proof else 0)
    deliver = on_step or (lambda _step: None)

    def _recorded(entry: dict[str, object]) -> None:
        if shown is not None:
            shown.record(entry)
        payload = operations.event(entry)
        if proof:
            proof.event(entry, operations.count)
        if payload:
            deliver(payload)
        elif (label := COMPACTING.get(str(entry.get("event")))) is not None:
            deliver({"kind": "status", "label": label})

    def _relayed(payload: dict[str, object] | None) -> None:
        if payload is not None:
            deliver(payload)

    def _progress(info: Progress) -> None:
        operations.progress(info)
        _emit_progress_step(info, deliver)

    hooks = Hooks(
        preview=lambda text: preview(without_echoes(text)),
        defer_answer=True,  # proof and site delivery still have the last word
        recorded=_recorded,
        progress=_progress if on_step is not None else None,
        call_shown=(lambda info: _relayed(operations.call(info))) if on_step is not None else None,
        thought=(lambda text: _relayed(operations.thought(text))) if on_step is not None else None,
        steer=steers.take if steers is not None else tuple,
        steering=steers.waiting if steers is not None else lambda: False,
        steer_cuts_answer=False,  # typed steers never cut an answer already on the page
    )
    return dataclasses.replace(hooks, **_long_run_hooks(turns, report, proof))


def _long_run_hooks(
    turns: ModelTurns | None,
    report: Callable[[dict[str, object]], None] | None,
    proof: Proof | None = None,
) -> dict[str, object]:
    """Return the long-run hooks a request gives the agent's `Hooks`."""
    given: dict[str, object] = {}
    if turns is not None:
        given["model_turn"] = turns
    if report is not None:
        given["context"] = lambda info: report({"context": info})
        given["compacted"] = lambda info: report({"compacted": info})
        given["checkpoint_each_step"] = proof is not None
        given["checkpoint"] = lambda snapshot: report(_checkpoint(snapshot, proof))
    return given


def _checkpoint(snapshot: dict[str, object], proof: Proof | None) -> dict[str, object]:
    """Return the checkpoint's event. The work goes beside it: resuming needs only the rest."""
    work = snapshot.pop("work", None)
    event: dict[str, object] = {"checkpoint": proof.snapshot(snapshot) if proof else snapshot}
    return event if work is None else {**event, "work": work}


def answer(  # ruff: ignore[too-many-parameters] - one request and profile capabilities
    model: StrataModel,
    history: list[Message],
    words: str,
    preview: Callable[[str], None],
    *,
    workspace_shell: bool = False,
    sites: list[dict[str, object]] | None = None,
    spotify: str = "",
    search_url: str = "",
    mode: str = "normal",
    on_mode: Callable[[str], None] | None = None,
    session: str = "",
    vision: bool = False,
    pictures: list[Picture] | None = None,
    sent_pictures: int = 0,
    stats: dict[str, object] | None = None,
    found: Found | None = None,
    web_owner: bool = False,
    web: bool = True,
    shown: ShownImages | None = None,
    on_step: Callable[[dict[str, object]], None] | None = None,
    effort: str = "",
    steers: SteerInbox | None = None,
    videos: bool = False,
    limits: object = None,
    resume: dict[str, object] | None = None,
    run_id: str = "",
    recovering: bool = False,
    turns: ModelTurns | None = None,
    report: Callable[[dict[str, object]], None] | None = None,
    window: int | None = None,
    remembered: dict[str, object] | None = None,
    summary: dict[str, object] | None = None,
) -> str:
    """Use normal written Jarvis with this process's config, memory and skills.

    `session` is the chat's transcript session: every turn of one chat is kept in one
    transcript, which the terms of use say is always kept. `sent_pictures` counts the pictures
    the request carried; when any of them could not be read, the reply says so instead of
    answering as if the model had seen them. `effort` is the thinking effort the request starts
    at ("" for the config's). Words added to `steers` join the current request.
    Legacy chat mode fields do not select a model, prompt or budget. The
    server budgets for `[chat]` and `[coding.chat]` (`apply_limits`); the request runs under
    them, not under limits of its own. `resume` is the checkpoint of a run a restart cut,
    which this request goes
    on from. `turns` is the model's turn each model call runs inside, and `report` takes the
    meter, compaction and checkpoint lines (`build_hooks`); the todo list is reported as it
    changes. `window` is the context the model server serves (`served_window`), which the request
    plans its memory and compaction with, not the profile's own `strata.context`.
    Each earlier reply in `history` may carry the turn its worker kept (`turn_memory`), so this
    request remembers what those did and read, not only their words; `remembered` gets this
    request's own under "memory", for the server to keep with its reply.
    """
    del mode, on_mode  # Legacy callers may still pass these fields.
    pictures = (pictures or []) if vision else []
    if sent_pictures and len(pictures) != sent_pictures:
        return UNREAD_PICTURES
    cfg = web_config(
        spotify=spotify,
        search_url=search_url,
        vision=vision,
        videos=videos,
        effort=effort,
        limits=limits,
        window=window,
    )
    disabled = cfg.boundaries.classes
    proof = Proof(
        files_boundary(cfg),
        root=Path(cfg.files.workspace),
        session=session,
        run=run_id,
        words=words,
        resume=resume,
        recovering=recovering,
    )
    proof.change_check = task_check(proof, model, turns, history)
    if proof.reconcile:
        return INTERRUPTED
    inputs = attachment_note(proof.edits.root, pictures or [])
    site_tools = SiteTools(proof, sites or [])
    found = found or Found()
    jarvis = build(
        cfg,
        via="web",
        session="web",
        model_client=model,
        web_found=found,
        web_registry=proof.registry if web else lambda whole: without_web(proof.registry(whole)),
        additional=(
            *proof.edits.document_operations(disabled),
            site_tools.operation(),
            download.operation(proof.edits.root, found),
            *((operation(),) if workspace_shell else ()),
        ),
        web_checks=lambda: proof.guidance() + inputs,
        web_owner=web_owner,
        web_workspace_shell=workspace_shell,
        mode="normal",
    )
    agent = jarvis.agent
    if report is not None and jarvis.todos is not None:
        jarvis.todos.subscribe(lambda items: report({"todos": [_todo_row(item) for item in items]}))
    restored = _restore(agent, history, session, summary=summary)
    hooks = build_hooks(preview, shown, on_step, steers, turns=turns, report=report, proof=proof)
    try:
        reply = agent.handle(words, hooks, pictures=pictures, resume=resume or None)
    finally:
        agent.release_operations()
    if stats is not None:
        stats.update(_stats(agent))
        stats["outcomes"] = proof.record.counters
        if proof.record.intent:
            stats["intent"] = proof.record.intent
    if remembered is not None:
        _keep_newest(agent, restored[0], remembered, prior=summary if restored[1] else None)
    finished = proof.finish(web_reply(reply))
    if (
        remembered is not None
        and reply
        and reply not in MODEL_UNAVAILABLE
        and disabled.get("site_manage") != "deny"
    ):
        finished = site_tools.deliver(
            finished,
            remembered,
            verify=lambda: site_complete(model, turns, proof.task.get("words", ""), reply),
        )
    return finished


def _restore(
    agent: Agent,
    history: list[Message],
    session: str,
    *,
    summary: dict[str, object] | None = None,
) -> tuple[list[Turn], bool]:
    """Rebuild the chat's conversation in `agent`'s memory; return its turns and if summarised.

    Each earlier reply comes back with the turn its worker kept (`remembered_turn`), else by its
    words alone. A persisted cross-turn `summary` restores the folded prefix before `history`.
    """
    agent.memory.clear()
    if SESSION_ID.fullmatch(session):
        agent.memory.session = session
    cleaned = clean_summary(summary)
    had_summary = cleaned is not None and not cleaned.get("clear")
    if cleaned is not None and not cleaned.get("clear"):
        rehydrated = format_rehydration(cleaned)
        base_summary = str(cleaned["summary"])
        agent.memory.summary = f"{base_summary}\n\n{rehydrated}" if rehydrated else base_summary
        agent.memory.summary_outside = bool(cleaned["outside"])
        agent.memory.summary_private = bool(cleaned["private"])
    for user, assistant in zip(history[::2], history[1::2], strict=True):
        agent.memory.add(remembered_turn(user, assistant))
    return list(agent.memory.turns), had_summary


def _keep_newest(
    agent: Agent,
    before: list[Turn],
    remembered: dict[str, object],
    *,
    prior: dict[str, object] | None = None,
) -> None:
    """Put the turn this request added and any updated summary into `remembered`."""
    newest = agent.memory.turns[-1] if agent.memory.turns else None
    if (
        newest is not None
        and not any(newest is turn for turn in before)
        and (kept := snapshot_turn(newest)) is not None
    ):
        remembered["memory"] = kept
    memory = agent.memory
    removed = next(
        (i for i, old in enumerate(before) if any(old is t for t in memory.turns)), len(before)
    )
    if not removed:
        return
    covered = next(
        (
            i
            for i, old in enumerate(before[:removed], 1)
            if old is memory.folded_through and memory.summary
        ),
        0,
    )
    if covered == removed:
        if (snapshot := snapshot_summary(memory, covered)) is not None:
            remembered["summary"] = snapshot
            return
        covered = 0
    # Failed summaries and overflow trims still need a durable, explicitly lossy
    # record. Never claim the previous summary alone covers the missing exchanges.
    previous = memory.summary if covered else str((prior or {}).get("summary", ""))
    missing = before[covered:removed]
    size = min(512, 5400 // len(missing))
    excerpts: list[str] = []
    for turn in missing:
        parts = [f"Request: {turn.request[:size]}"]
        if turn.actions:
            parts.append(f"Actions: {turn.actions[:200]}")
        parts.append(f"Reply: {turn.reply[:size]}")
        excerpts.append("\n".join(parts))
    kept_previous = trim_tail_boundary(previous, 3000)
    blocks = [
        *([kept_previous] if kept_previous else []),
        "Earlier exchanges (excerpts only):",
        *excerpts,
    ]
    remembered["summary"] = {
        "summary": "\n".join(blocks),
        "folded": removed,
        "private": True,
        "outside": True,
    }


def run() -> None:
    """Do `main` as a process of its own."""
    log_to_server("web-worker")
    main()


def main() -> None:
    """Read a request from the trusted server, stream drafts and return the final reply."""
    beating = start_heartbeat()
    try:
        _serve_request()
    finally:
        beating.set()


def _serve_request() -> None:
    """Run one request: the first input line, answered on the output, until its reply is done."""
    # The request is the first line; words typed while it runs follow, one line each.
    request = json.loads(sys.stdin.readline())
    log_at(request.get("log_level"))
    videos = VideoRelay()
    watch.RELAY = videos.watch  # this process's watch_video: the server watches (`videos`)
    turns = ModelTurns()
    steers = SteerInbox(sys.stdin, lambda count: emit({"steered": count}), videos, turns)
    # A web chat has many conversations: no pinned prefix, so Strata can evict the idle ones
    words = request.get("efforts")
    known = tuple(w for w in KNOWN if isinstance(words, list) and w in words)
    routing = Routing(known) if known else Routing()
    model = StrataModel(
        config.ModelConfig.model_validate(request["model"]),
        request["key"],
        pin_prefix=False,
        logit_bias=_clean_logit_bias(request.get("logit_bias")),
        efforts=routing,  # the server's, from the run config its Strata serves (#158)
        # Each call's tokens, as Strata counted them, for the account's usage limits (ADR 0061)
        on_answer=lambda answer: emit({"spent": Spent.from_usage(answer.get("usage")).entry()}),
    )
    stats: dict[str, object] = {}
    found = restore_web_state(request.get("web_state", ""))
    resume = request.get("resume")
    remembered: dict[str, object] = {}
    web = request.get("web") is True
    shut_web("" if web else NO_WEB)
    reply = answer(
        model,
        request["history"],
        request["words"],
        lambda text: emit({"draft": text}),
        workspace_shell=bool(request["shell"]),
        sites=request.get("sites", []),
        spotify=request.get("spotify", ""),
        search_url=request.get("search_url", ""),
        session=str(request.get("session", "")),
        vision=bool(request.get("vision")),
        pictures=_pictures(request.get("pictures")),
        sent_pictures=len(request.get("pictures") or ()),
        stats=stats,
        found=found,
        web_owner=request.get("web_owner") is True,
        web=web,
        shown=ShownImages(),
        on_step=lambda info: emit({"step": info}),
        effort=str(request.get("effort", "")),
        steers=steers,
        videos=request.get("videos") is True,
        limits=request.get("limits"),
        resume=resume if isinstance(resume, dict) else None,
        run_id=str(request.get("run_id", "")),
        recovering=request.get("recovering") is True,
        turns=turns,
        report=emit,
        window=served_window(request.get("window")),
        remembered=remembered,
        summary=request.get("summary") if isinstance(request.get("summary"), dict) else None,
    )
    emit({"web_state": snapshot_web_state(found)})
    payload: dict[str, object] = {"done": reply, **remembered}
    if stats:
        payload["stats"] = stats
    emit(payload)


if __name__ == "__main__":
    run()
