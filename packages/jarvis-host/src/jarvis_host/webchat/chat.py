"""Bounded streaming chat with Strata and profile-local conversation context."""

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from jarvis.model import ModelCancelledError, ModelError, ModelStatus
from jarvis.policy import Origin
from jarvis.transcript import PICTURES, Transcript, new_session_id
from jarvis_host.webchat import run_meta
from jarvis_host.webchat.chaterrors import (
    MAINTENANCE,
    ChatStoppedError,
)
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.images import ImageUploadError, take_pictures
from jarvis_host.webchat.preview import accepted_tail, persona_prompt, preview_reply, visible_answer
from jarvis_host.webchat.profilefiles import checked
from jarvis_host.webchat.runs import (
    Run,
    transcript_folder,
)
from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.stopped_turns import Kept, keep
from jarvis_host.webchat.store import MAX_TURNS, NO_CHAT
from jarvis_host.webchat.tickets import Ticket
from jarvis_host.webchat.titles import (
    TITLE_WAIT_S,
    never_answered,
    provisional_title,
)
from jarvis_host.webchat.turn_front import FrontTurn, can_ask
from jarvis_host.webchat.turn_memory import as_read, holds_outside, latest_site, stopped_turn
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.verification import INTERRUPTED
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.weblog import run_failed
from jarvis_host.webchat.workspaces import WorkspaceError, meter_written

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from pathlib import Path

    from jarvis.model import StrataModel
    from jarvis.pictures import Picture
    from jarvis_host.webchat.speech import Speech, StreamSpeaker
    from jarvis_host.webchat.store import Chats, Message

LOG = logging.getLogger(__name__)
_STOPPED = object()  # a turn's result when it was stopped: what it made is kept (`keep`)
MODEL_WAIT_S = 600.0  # how long a request at the front waits for the model server to come back
MODEL_POLL_S = 2.0
STARTING = frozenset({"loading"})  # model states worth waiting out; others are sent as they are


@dataclass(slots=True, eq=False)
class _Job:
    """A run, the request it serves and what is kept of it to resume it after a restart."""

    run: Run
    ticket: Ticket
    meta: dict[str, object]


@dataclass(frozen=True, slots=True)
class _Request:
    chats: Chats
    key: str | None
    words: str
    resume: run_meta.Resume | None = None
    clip: str = ""
    images: Sequence[str] = ()
    speak: bool = False
    opus: bool = False  # the page plays its speech as Ogg Opus (`speech.audio_event`)


@dataclass(slots=True)
class ChatService:
    """Do the work of requests that `jarvis-web` keeps in its line, one of a profile at a time.

    `speech` keeps what was said into a request with its transcript.
    """

    model: StrataModel
    sandbox: EngineSandbox | None = None
    speech: Speech | None = None
    vision: bool = False
    clock: Callable[[], float] = time.monotonic
    model_poll_s: float = MODEL_POLL_S
    _turn: threading.Condition = field(default_factory=threading.Condition)
    _active: dict[str, Ticket] = field(default_factory=dict[str, Ticket])
    _probe_lock: threading.Lock = field(default_factory=threading.Lock)
    _probe_at: float = -10.0
    _probe_cached: ModelStatus | None = None
    _runs: dict[str, _Job] = field(default_factory=dict[str, _Job])

    def model_status(self, *, max_age_s: float = 2.0) -> ModelStatus:
        """Return a recent model probe to avoid hammering Strata across concurrent status polls."""
        now = self.clock()
        with self._probe_lock:
            if self._probe_cached is not None and now - self._probe_at < max_age_s:
                return self._probe_cached
        fresh = self.model.probe()
        with self._probe_lock:
            self._probe_cached = fresh
            self._probe_at = self.clock()
        return fresh

    def vision_enabled(self) -> bool:
        """Return whether the configured or probed model server accepts picture attachments."""
        return self.vision or bool(self.model_status().pictures)

    @contextmanager
    def lent(
        self,
        ticket: Ticket,
        job: _Job | None,
        wait_s: float,
        stopped: Callable[[], None] = lambda: None,
    ) -> Generator[None]:
        """Let a request run here that the Rust program keeps in its line (`turn_worker.py`).

        One of the profile that a crash of the program cut may still be ending: it is waited for
        (`run_meta.wait_ended`), so that two never write to one chat. A request that is stopped
        meanwhile is told to `stopped`.

        Raises:
            ChatStoppedError: the request was stopped before it could run.
        """
        profile = ticket.profile
        ended = partial(self._turn.wait_for, lambda: profile not in self._active)
        try:
            with self._turn:
                run_meta.wait_ended(ended, ticket.stop, wait_s)
                self._active[profile] = ticket
                self._runs.update({} if job is None else {profile: job})
        except ChatStoppedError:
            stopped()
            raise
        try:
            yield
        finally:
            with self._turn:
                del self._active[profile]
                self._runs.pop(profile, None)
                self._turn.notify_all()

    def _running(self, chats: Chats) -> Ticket | None:
        """Return the request running for the profile `chats` belongs to."""
        with self._turn:
            return self._active.get(chats.file.parent.name)

    @staticmethod
    def _end(ticket: Ticket | None) -> None:
        """Mark the request's reply done: its profile's next request may follow at once."""
        if ticket is not None:
            ticket.keeper.ending()

    @staticmethod
    def _title_until(ticket: Ticket | None) -> int:
        """Return how long the program may take to name a new chat, 0 for none that is stopped."""
        if ticket is None or ticket.stop.is_set():
            return 0
        return time.time_ns() + TITLE_WAIT_S * 10**9

    def reply(  # ruff: ignore[too-many-parameters, too-many-locals, too-many-statements, complex-structure] - the request, its storage, and its stream
        self,
        chats: Chats,
        key: str | None,
        words: str,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        *,
        waited: float = 0.0,
        clip: str = "",
        web_owner: bool = False,
        images: Sequence[str] = (),
        speak: bool = False,
        opus: bool = False,
        effort: str = "",
        new_key: str = "",
        session_id: str = "",
        sent_ms: int = 0,
        resume: run_meta.Resume | None = None,
        checkpoint: Callable[[dict[str, object]], None] | None = None,
    ) -> threading.Thread | None:
        """Stream reply text, then commit the turn before reporting completion.

        The chat's transcript session is the one it was saved with, or a new one; a spoken
        request's `clip` is kept with it. `waited` is the time the request spent in line.
        `effort` is the thinking effort the request starts at ("" for the config's). The request
        uses one workspace. Words added while it runs (`steer`) that the agent took are
        kept with the request, each as a paragraph of its own. Returns the thread still speaking
        the reply (to `send` too with `speak`, as Opus with `opus`), so the model's turn ends first.
        A new chat takes `new_key` as its ID when it has one. A run a restart cut (`resume`)
        goes on from its checkpoint, in the transcript session and with the words it began with.
        """
        sent = sent_ms or time.time_ns() // 1_000_000 - round(waited * 1000)
        previous = chats.get(key, with_memory=True) if key else None
        if key and previous is None:
            send("error", error=NO_CHAT)
            return None
        display_words, prompt_words = (
            (resume.display, resume.prompt)
            if resume
            else run_meta.request_words(words, len(images))
        )
        if resume and resume.sent_ms > 0:
            sent = resume.sent_ms
        effort = effort or (chats.effort(key) if key else "") or "high"
        title, saved = previous or (provisional_title(display_words), [])
        history = as_read(saved)
        session = chats.session(key) if key else (session_id or new_session_id())
        web_turn = self._web_turn(chats, key, web_owner=web_owner, resume=resume)
        web_turn.chat_site, web_turn.chat_went_on = latest_site(saved)

        def checkpointed(snapshot: dict[str, object]) -> None:
            web_turn.checkpointed(snapshot)
            if checkpoint is not None:
                checkpoint(snapshot)

        key = key or new_key or uuid4().hex
        try:
            owner = self._running(chats)
            pictures = take_pictures(
                chats.file.parent, images, job=owner.resume_file if owner else None
            )
        except ImageUploadError as exc:
            send("error", error=str(exc), **({"reattach": True} if exc.reattach else {}))
            return None
        web_turn.remembers = bool(pictures) or holds_outside(saved, web_turn.prior_summary)
        send("started", id=key, title=title)
        chats.archive_orphan_transcripts(keep=session)
        if clip and self.speech is not None:
            self.speech.keep_heard(chats.file.parent, session, clip)
        began = self.clock()
        timings: dict[str, float] = {"waited_s": round(waited, 2)}
        stats: dict[str, object] = {}
        stream_speaker = self._make_speaker(
            chats.file.parent, session, cancelled, send if speak else None, opus=opus
        )
        speaking: threading.Thread | None = None
        ticket = self._running(chats)
        steering = ticket.steering if ticket is not None else Steering(closed=True)
        try:
            reply = self._run_turn(
                chats,
                history,
                prompt_words,
                cancelled,
                send,
                session=session,
                pictures=pictures,
                stats=stats,
                web_turn=web_turn,
                timings=timings,
                began=began,
                speaker=stream_speaker,
                effort=effort,
                steering=steering,
                ticket=ticket,
                resume=resume,
                checkpoint=checkpointed,
            )
            steered = (*(resume.steers if resume else ()), *steering.close())
            display_words = "\n\n".join((display_words, *steered))  # each steer its own paragraph
            if self._ended_stopped(
                reply,
                cancelled,
                send,
                speaker=stream_speaker,
                ticket=ticket,
                kept=Kept(chats, key, title, display_words, web_turn, session, effort, sent),
            ):
                return None
            reply = self._finish_reply(reply, stream_speaker)
            if reply is None:
                chats.keep_summary(key, web_turn.summary)
                chats.keep_known(key, web_turn.known)
                return None
            extra: dict[str, object] = {"site": web_turn.site} if web_turn.site else {}
            if steered:
                extra["steered"] = len(steered)
            stamp = time.time_ns()
            unnamed = previous is None or never_answered(title, saved)
            until = self._title_until(ticket) if unnamed else 0
            if shown := chats.add(
                key,
                title,
                display_words,
                reply,
                stamp,
                session=session,
                web_state=web_turn.state(display_words),
                images=web_turn.images,
                title_until=until,
                activity=web_turn.steps.saved(),
                todos=web_turn.todos,
                effort=effort,
                sent=sent,
                timings=timings,
                site=web_turn.site,
                request=web_turn.run_id,
                memory=web_turn.memory,
                summary=web_turn.summary,
                known=web_turn.known,
                context=stats.get("context"),
            ):
                extra["reply_images"] = shown
            if isinstance(stats.get("context"), dict):
                extra["context"] = stats["context"]
            if until:
                extra["title_pending"] = True
            self._end(ticket)
            accepted_tail(send, web_turn.partial, reply)
            send(
                "done",
                text=reply,
                sent=stamp // 1_000_000,
                timings=timings,
                turn=min(len(history) // 2, MAX_TURNS - 1),
                **({"request": web_turn.run_id} if web_turn.run_id else {}),
                **extra,
            )
            if until and ticket is not None:
                ticket.keeper.title(key, until, display_words, reply)
            speaking = stream_speaker.finish_later(reply) if stream_speaker else None
        finally:
            _let_play(stream_speaker, speaking)
            _count(ticket, stats)
        return speaking

    def _ended_stopped(  # ruff: ignore[too-many-parameters] - the turn's end and what to keep
        self,
        reply: object,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        *,
        speaker: StreamSpeaker | None,
        ticket: Ticket | None,
        kept: Kept,
    ) -> bool:
        """End a stopped turn, saving what it made (`keep`); False when not stopped."""
        if reply is not _STOPPED and not (isinstance(reply, str) and cancelled()):
            return False
        if speaker is not None:
            speaker.abort()
        self._end(ticket)
        replaced = ticket is not None and ticket.replaced
        saved = (ticket is None or not ticket.cut) and keep(kept, replaced=replaced)
        send("stopped", **({"saved": True} if saved else {}))  # a cut run's resume saves its turn
        return True

    def _web_turn(
        self, chats: Chats, key: str | None, *, web_owner: bool, resume: run_meta.Resume | None
    ) -> WebTurn:
        """Return the web state a request starts with: the chat's saved links and memory."""
        ticket = self._running(chats)
        turn = WebTurn(
            chats.web_state(key) if key else "",
            web_owner=web_owner,
            recovering=resume is not None,
            run_id=ticket.request if ticket else "",
            prior_summary=chats.memory_summary(key) if key and self.sandbox is not None else None,
            prior_known=chats.known(key) if key else {},
            checkpoint=resume.checkpoint if resume is not None else None,
        )
        if ticket and (job := self._runs.get(ticket.profile)) is not None:
            turn.timezone = str(job.meta.get("timezone", ""))
            if resume:
                job.run.restore_turn(turn)
        return turn

    def _make_speaker(
        self,
        root: Path,
        session: str,
        cancelled: Callable[[], bool],
        send: Callable[..., None] | None,
        *,
        opus: bool,
    ) -> StreamSpeaker | None:
        """Speak the reply as it streams, kept, and sent with `send` (Ogg Opus with `opus`)."""
        if self.speech is None or not self.speech.can_speak():
            return None
        from jarvis_host.webchat.speech import StreamSpeaker, audio_event  # ruff: ignore[import-outside-top-level] - circular import guard

        def emit(seq: int, wav: bytes) -> None:
            if send is not None:
                send("audio", **audio_event(seq, wav, opus=opus))

        return StreamSpeaker(self.speech, root, session, cancelled, emit if send else None)

    @staticmethod
    def _finish_reply(reply: object, speaker: StreamSpeaker | None) -> str | None:
        """Return a whole reply, which a stop that comes from now on no longer takes away."""
        if reply is None:
            if speaker is not None:
                speaker.abort()
            return None
        return reply if isinstance(reply, str) else None

    def _run_turn(  # ruff: ignore[too-many-parameters] - executes one turn with timing capture
        self,
        chats: Chats,
        history: list[Message],
        prompt_words: str,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        *,
        session: str,
        pictures: Sequence[Picture],
        stats: dict[str, object],
        web_turn: WebTurn,
        timings: dict[str, float],
        began: float,
        speaker: StreamSpeaker | None = None,
        effort: str = "",
        steering: Steering | None = None,
        ticket: Ticket | None = None,
        resume: run_meta.Resume | None = None,
        checkpoint: Callable[[dict[str, object]], None] | None = None,
    ) -> object:
        try:
            self._ready(cancelled, send)
            timings["model_wait_s"] = round(self.clock() - began, 2)
            reply = self._generate(
                chats,
                history,
                prompt_words,
                cancelled,
                send,
                session=session,
                pictures=pictures,
                stats=stats,
                web_turn=web_turn,
                speaker=speaker,
                effort=effort,
                steering=steering,
                ticket=ticket,
                resume=resume,
                checkpoint=checkpoint,
            )
            if not isinstance(reply, str) or reply.strip() or cancelled():
                return reply
            told = "The model returned an empty reply. Try sending again."
        except ChatStoppedError, ModelCancelledError:
            return _STOPPED
        except (WorkspaceError, OSError) as exc:
            self._failed(ticket, exc)
            told = "This profile's isolated workspace is unavailable."
        except ModelError as exc:
            self._failed(ticket, exc)
            told = MAINTENANCE
        finally:
            timings["reply_s"] = round(self.clock() - began, 2)
            tps = stats.get("tps")
            if isinstance(tps, int | float) and not isinstance(tps, bool) and tps > 0:
                timings["tps"] = round(float(tps), 1)
            if ticket is not None:
                ticket.timings = timings
        if cancelled() or (ticket is not None and ticket.cut):
            return _STOPPED
        if web_turn.steps.acted():
            # What it began may have been done: the chat keeps it, so the next request knows.
            web_turn.memory = stopped_turn(web_turn, prompt_words, told, failed=True)
            return told
        send("error", error=told)
        return None

    def _failed(self, ticket: Ticket | None, exc: Exception) -> None:
        job = self._runs.get(ticket.profile) if ticket is not None else None
        run_failed(job.run if job is not None else None, exc)

    def _ready(self, cancelled: Callable[[], bool], send: Callable[..., None]) -> None:
        """Wait while the model server is down or still loading, telling the browser so.

        A probe reads the model list only and never generates. A server that stays away
        `MODEL_WAIT_S` is left to the request, which reports it.

        Raises:
            ChatStoppedError: the request was stopped while it waited.
        """
        end = self.clock() + MODEL_WAIT_S
        told = False
        while self.clock() < end:
            status = self.model.probe()
            with self._probe_lock:
                self._probe_cached = status
                self._probe_at = self.clock()
            if status.reachable and status.state not in STARTING:
                return
            if not told:
                send("waiting", reason="model")
                told = True
            stop = self.clock() + self.model_poll_s
            while True:
                if cancelled():
                    raise ChatStoppedError
                if self.clock() >= stop:
                    break
                time.sleep(0.2)

    def _generate(  # ruff: ignore[too-many-parameters] - one turn and its stream callbacks
        self,
        chats: Chats,
        history: list[Message],
        words: str,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        *,
        session: str,
        pictures: Sequence[Picture],
        stats: dict[str, object],
        web_turn: WebTurn,
        speaker: StreamSpeaker | None = None,
        effort: str = "",
        steering: Steering | None = None,
        ticket: Ticket | None = None,
        resume: run_meta.Resume | None = None,
        checkpoint: Callable[[dict[str, object]], None] | None = None,
    ) -> object:
        if cancelled():
            raise ChatStoppedError
        if resume and resume.reconcile:
            return INTERRUPTED
        if self.sandbox is not None:
            reply = self._sandbox_reply(
                chats,
                history,
                words,
                cancelled,
                send,
                sandbox=self.sandbox,
                session=session,
                pictures=pictures,
                stats=stats,
                web_turn=web_turn,
                effort=effort,
                steering=steering,
                ticket=ticket,
                resume=resume,
                checkpoint=checkpoint,
            )
        else:
            began, root = self.clock(), chats.file.parent
            record = Transcript(checked(root, transcript_folder(root) / PICTURES).parent, "web")
            record.user(
                session, words, origin=Origin.OWNER_SPEECH.value, words=words, pictures=pictures
            )
            try:
                reply = preview_reply(
                    self,
                    history,
                    words,
                    cancelled,
                    send,
                    stats,
                    persona=persona_prompt(root, web_owner=web_turn.web_owner),
                    pictures=pictures,
                    speaker=speaker,
                    effort=effort,
                    web_turn=web_turn,
                )
            finally:  # the one model call is over: the next request may have the model
                if ticket is not None:
                    ticket.keeper.done()
            if isinstance(reply, str):
                record.reply(session, reply, seconds=self.clock() - began)
        if cancelled():
            raise ChatStoppedError
        return (
            visible_answer(reply) if self.sandbox is not None and isinstance(reply, str) else reply
        )

    def compact(  # ruff: ignore[too-many-parameters] - one chat, what is known of it, and who asks
        self,
        chats: Chats,
        history: list[Message],
        focus: str,
        web_turn: WebTurn,
        stats: dict[str, object],
        *,
        key: str,
        ticket: Ticket,
    ) -> None:
        """Have the engine sum a chat up (`FrontTurn.compact`).

        Raises:
            ModelError: there is no engine.
        """
        sandbox: Any = self.sandbox  # a test's stand-in answers itself
        if sandbox is None:
            msg = "There is no engine."
            raise ModelError(msg)
        real = isinstance(sandbox, EngineSandbox) and can_ask(self.model)
        answers = FrontTurn(sandbox, ticket.keeper) if real else sandbox
        answers.compact(
            chats.file.parent,
            self.model,
            history,
            focus,
            web_turn=web_turn,
            stats=stats,
            session=chats.session(key),
            effort=chats.effort(key),
            window=self.model_status().context,
        )

    def _sandbox_reply(  # ruff: ignore[too-many-parameters] - one turn and its stream callbacks
        self,
        chats: Chats,
        history: list[Message],
        words: str,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        *,
        sandbox: EngineSandbox,
        session: str,
        pictures: Sequence[Picture],
        stats: dict[str, object],
        web_turn: WebTurn,
        effort: str,
        steering: Steering | None,
        ticket: Ticket | None,
        resume: run_meta.Resume | None,
        checkpoint: Callable[[dict[str, object]], None] | None,
    ) -> str:
        def relay_step(info: dict[str, object]) -> None:
            info = web_turn.steps.resumed_step(info)
            web_turn.steps.observe(info)
            send("step", **info)

        def relay_todos(rows: list[dict[str, str]]) -> None:
            web_turn.todos = rows
            send("todos", todos=rows)

        def model_wait(ahead: int | None) -> None:
            send("model_wait", waiting=ahead is not None, ahead=ahead or 0)

        answers = sandbox.reply  # an `EngineSandbox` refuses, a test's stand-in answers
        front = ticket.keeper if ticket is not None else None
        real = isinstance(sandbox, EngineSandbox)
        if front and can_ask(self.model) and real:  # ty: ignore[redundant-condition-strict] - as above
            answers = FrontTurn(sandbox, front).reply
        workspaces = getattr(sandbox, "workspaces", None)

        def written(amount: int) -> None:
            if ticket is not None:
                ticket.written = amount

        with meter_written(workspaces, chats.file.parent.name, written):
            return answers(
                chats.file.parent,
                self.model,
                history,
                words,
                cancelled=cancelled,
                draft=lambda _draft: None,
                session=session,
                vision=self.vision_enabled(),
                pictures=pictures,
                stats=stats,
                web_turn=web_turn,
                step=relay_step,
                effort=effort,
                steering=steering,
                steered=lambda count: send("steered", count=count),
                turns=front,
                model_wait=model_wait,
                context=lambda info: send("context", **info),
                compacted=web_turn.steps.compactions(send),
                todos=relay_todos,
                checkpoint=checkpoint,
                resume=resume.checkpoint if resume is not None else None,
                window=self.model_status().context,
            )


def _count(ticket: Ticket | None, stats: dict[str, object]) -> None:
    """Note the tokens a request spent, finished or not, which the program counts (ADR 0061)."""
    if ticket is not None and isinstance(spent := stats.get("spent"), Spent):
        ticket.spent = spent


def _let_play(speaker: StreamSpeaker | None, speaking: threading.Thread | None) -> None:
    """Let a play of the reply go on when it was not handed to `speaking`, its own thread."""
    if speaker is not None and speaking is None:
        speaker.close()
