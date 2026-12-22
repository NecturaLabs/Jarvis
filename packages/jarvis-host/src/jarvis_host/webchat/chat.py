"""Bounded streaming chat with Strata and profile-local conversation context."""

import json
import logging
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING
from uuid import uuid4

from jarvis.agent.constants import MAINTENANCE
from jarvis.model import ModelCancelledError, ModelError, ModelStatus
from jarvis.policy import Origin
from jarvis.transcript import PICTURES, Transcript, new_session_id
from jarvis_host import stratalog
from jarvis_host.webchat import run_meta
from jarvis_host.webchat.chaterrors import (
    ChatBusyError,
    ChatDrainingError,
    ChatElsewhereError,
    ChatStoppedError,
    end_told,
)
from jarvis_host.webchat.images import ImageUploadError, WebImages
from jarvis_host.webchat.preview import accepted_tail, persona_prompt, preview_reply, visible_answer
from jarvis_host.webchat.profilefiles import checked
from jarvis_host.webchat.proof import INTERRUPTED
from jarvis_host.webchat.queue import Queued, Queues
from jarvis_host.webchat.runs import (
    ProfileLease,
    Run,
    runs_folder,
    transcript_folder,
    write_private,
)
from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.stopped_turns import Kept, keep, keep_waiting
from jarvis_host.webchat.store import MAX_TURNS, NO_CHAT
from jarvis_host.webchat.titles import (
    TITLE_QUEUE_LIMIT,
    TITLE_WAIT_S,
    infer_title,
    never_answered,
    provisional_title,
)
from jarvis_host.webchat.turn_memory import as_read, holds_outside, stopped_turn
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.weblog import run_ended, run_failed, run_labels, run_started, title_labels
from jarvis_host.webchat.workspaces import WorkspaceError, meter_written

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from pathlib import Path

    from jarvis.model import StrataModel
    from jarvis.pictures import Picture
    from jarvis_host.webchat.engine import EngineSandbox
    from jarvis_host.webchat.sandbox import Sandbox
    from jarvis_host.webchat.site_relay import SiteRelay
    from jarvis_host.webchat.speech import Speech, StreamSpeaker
    from jarvis_host.webchat.store import Chats, Message
    from jarvis_host.webchat.turns import Keeper, Turns

LOG = logging.getLogger(__name__)
_STOPPED = object()  # a turn's result when it was stopped: what it made is kept (`keep`)
MAX_LINE = 24  # requests waiting for a model turn; the server takes 32 connections at most
MODEL_WAIT_S = 600.0  # how long a request at the front waits for the model server to come back
MODEL_POLL_S = 2.0
RELEASE_WAIT_S = 5.0  # how long a profile's next request waits for its finished one to let go
STARTING = frozenset({"loading"})  # model states worth waiting out; others are sent as they are


@dataclass(slots=True, eq=False)
class _Ticket:
    profile: str
    request: str
    stop: threading.Event
    session: str = ""
    chat: str = ""  # the chat its run is for, when it is a run (`admit`)
    steering: Steering = field(default_factory=Steering)
    ended: bool = False  # its reply is done and sent; the turn is let go a moment later
    started: bool = False  # it has had its first model turn: its worker runs
    holding: bool = False  # it holds a model turn now
    wanting: bool = False  # it waits in the line for a model turn between its calls
    ready: bool = False  # a turn it holds was asked for by its worker: grant it
    cut: bool = False  # the service is restarting: its run is kept to resume
    lease: ProfileLease = field(default_factory=ProfileLease)
    resume_file: Path | None = None
    tools: set[int] = field(default_factory=set[int])
    settle: bool = False
    command: bool = False
    asked: bool = False  # the person stopped it (`stop`), not a sign-out or a revoked profile
    replaced: bool = False  # and sent another message in its place: its words stay in the chat
    kept: bool = False  # it was stopped in the line, and the chat keeps it
    signed_out: bool = False  # its session signed out: nothing of it is kept for later
    keeper: Keeper | None = None  # the Rust program, when the line it waits in is there

    def release_run(self) -> None:
        """Retire recovery inputs before another service can acquire this profile."""
        run_meta.release_run(self.lease, None if self.cut else self.resume_file)


class _TicketTurns:
    """A running request's model turns: its worker asks for one before each model call."""

    def __init__(self, service: ChatService, ticket: _Ticket) -> None:
        self._service = service
        self._ticket = ticket

    def want(self) -> None:
        service, ticket = self._service, self._ticket
        with service._turn:  # ruff: ignore[private-member-access]
            if ticket.holding:  # its first turn was held for it while the worker started
                ticket.ready = True
            elif not ticket.wanting:
                ticket.wanting = True
                service._line.append(ticket)  # ruff: ignore[private-member-access]

    def poll(self) -> bool:
        service, ticket = self._service, self._ticket
        with service._turn:  # ruff: ignore[private-member-access]
            if ticket.ready:
                ticket.ready = False
                return True
            if ticket.wanting and service._first(ticket):  # ruff: ignore[private-member-access]
                service._line.pop(0)  # ruff: ignore[private-member-access]
                ticket.wanting = False
                ticket.holding = True
                service._turn.notify_all()  # ruff: ignore[private-member-access]
                return True
            return False

    def ahead(self) -> int:
        with self._service._turn:  # ruff: ignore[private-member-access]
            line = self._service._line  # ruff: ignore[private-member-access]
            return line.index(self._ticket) if self._ticket in line else 0

    def done(self) -> None:
        service, ticket = self._service, self._ticket
        with service._turn:  # ruff: ignore[private-member-access]
            ticket.holding = False
            ticket.ready = False
            service._turn.notify_all()  # ruff: ignore[private-member-access]

    def close(self) -> None:
        self._service._leave(self._ticket)  # ruff: ignore[private-member-access]


@dataclass(frozen=True, slots=True)
class _TitleJob:
    chats: Chats
    key: str
    until: int
    words: str
    reply: str
    stop: threading.Event = field(default_factory=threading.Event)
    session: str = ""
    retried: bool = False
    request: str = ""


STOP_KEPT_S = 60.0  # how long a stop for a request not seen yet waits for it
STOPS_KEPT = 32  # and how many such stops a profile keeps


@dataclass(slots=True, eq=False)
class _Job:
    """A run, the request it serves and what is kept of it to resume it after a restart."""

    run: Run
    ticket: _Ticket
    meta: dict[str, object]
    file: Path | None = None  # where `meta` is kept


@dataclass(frozen=True, slots=True)
class _Request:
    chats: Chats
    key: str | None
    words: str
    alive: Callable[[], bool] | None = None
    resume: run_meta.Resume | None = None
    clip: str = ""
    images: Sequence[str] = ()
    speak: bool = False
    opus: bool = False  # the page plays its speech as Ogg Opus (`speech.audio_event`)
    queued: bool = False


@dataclass(slots=True)
class ChatService:
    """Serve requests first come, first served, each bound to its authenticated profile.

    Requests wait in one line for `slots` model turns; a profile has one request in line or
    running at a time. `speech` keeps what was said into a request with its transcript.
    """

    model: StrataModel
    slots: int = 1
    sandbox: Sandbox | EngineSandbox | None = None
    speech: Speech | None = None
    vision: bool = False
    images: WebImages = field(default_factory=WebImages)
    clock: Callable[[], float] = time.monotonic
    model_poll_s: float = MODEL_POLL_S
    _turn: threading.Condition = field(default_factory=threading.Condition)
    _line: list[_Ticket] = field(default_factory=list[_Ticket])
    _active: dict[str, _Ticket] = field(default_factory=dict[str, _Ticket])
    _editing: set[str] = field(default_factory=set[str])
    _last: dict[str, dict[str, float]] = field(default_factory=dict[str, dict[str, float]])
    _probe_lock: threading.Lock = field(default_factory=threading.Lock)
    _probe_at: float = -10.0
    _probe_cached: ModelStatus | None = None
    _titles: deque[_TitleJob] = field(default_factory=deque[_TitleJob])
    _title_worker: bool = False
    _current_title: _TitleJob | None = None
    _runs: dict[str, _Job] = field(default_factory=dict[str, _Job])
    _drivers: list[threading.Thread] = field(default_factory=list[threading.Thread])
    _stops: dict[str, deque[tuple[str, float]]] = field(
        default_factory=dict[str, deque[tuple[str, float]]]
    )
    queue_refusal: Callable[[str, str, bool], str] | None = None
    queues: Queues = field(default_factory=Queues)  # what each chat sends next (ADR 0055)
    # Told of the tokens each request spent, by profile, for its usage limits (ADR 0061)
    on_spent: Callable[[str, Spent], object] | None = None
    on_workspace_written: Callable[[str, int], object] | None = None
    hosting: SiteRelay | None = None
    draining: bool = False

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
    def claim(
        self,
        profile: str,
        request: str,
        stop: threading.Event,
        waiting: Callable[[int], bool] = lambda _place: False,
        *,
        session: str = "",
    ) -> Generator[float]:
        """Wait in line for a model turn, then hold it for this profile until the block ends.

        While it waits, `waiting` is told the request's place in line (1 is next) about once a
        second and returns True to give the place up. Yields the seconds spent in line. A
        request's worker gives the turn back after each model call and asks for the next one
        (`_TicketTurns`); a request without one holds its first turn to the end. A profile that
        already has a request in line or running, or a full line, is refused (`admit`).
        """
        ticket = self.admit(profile, request, stop, session=session)
        with self.seated(ticket, waiting) as waited:
            yield waited

    def admit(
        self,
        profile: str,
        request: str,
        stop: threading.Event,
        *,
        session: str = "",
        chat: str = "",
    ) -> _Ticket:
        """Put a profile's request in the line for its first model turn.

        Raises:
            ChatBusyError: the profile already has a request in line or running, or the line is
                full.
            ChatElsewhereError: its request runs in another chat than `chat`.
            ChatDrainingError: the service is restarting.
            ChatStoppedError: the request was stopped before it arrived (`stop`).
        """
        ticket = _Ticket(profile, request, stop, session, chat)
        with self._turn:
            # The browser sends the next message as soon as a reply is done, which can be just
            # before that reply's request lets its turn go. A stop may come meanwhile.
            self._turn.wait_for(lambda: not self._ending(profile), timeout=RELEASE_WAIT_S)
            if self._stopped_early(profile, request):
                raise ChatStoppedError
            if self.draining:
                raise ChatDrainingError
            job = self._runs.get(profile)
            if (
                self._holds(profile)
                and job is not None
                and job.run.going()
                and job.run.chat != chat
            ):
                raise ChatElsewhereError(job.run.chat)
            queued = sum(1 for waiting in self._line if not waiting.started)
            if self._holds(profile) or queued >= MAX_LINE:
                raise ChatBusyError
            ticket.wanting = True
            self._line.append(ticket)
        return ticket

    @contextmanager
    def seated(
        self, ticket: _Ticket, waiting: Callable[[int], bool] = lambda _place: False
    ) -> Generator[float]:
        """Wait for the admitted request's first model turn and hold it, until the block ends."""
        began = self.clock()
        try:
            self._wait(ticket, waiting)
        except BaseException:
            self._leave(ticket)
            raise
        try:
            yield self.clock() - began
        finally:
            with self._turn:
                self._leave_locked(ticket)
                ticket.release_run()
                if self._active.get(ticket.profile) is ticket:
                    del self._active[ticket.profile]
                self._turn.notify_all()

    def _leave(self, ticket: _Ticket) -> None:
        """Take the request out of the line and give back the turn it holds."""
        with self._turn:
            self._leave_locked(ticket)
            self._turn.notify_all()

    def _leave_locked(self, ticket: _Ticket) -> None:
        if ticket in self._line:
            self._line.remove(ticket)
        ticket.wanting = ticket.holding = ticket.ready = False

    def turns(self, ticket: _Ticket) -> Turns:
        """Return how this request's worker asks for its model turns, one per model call."""
        return ticket.keeper or _TicketTurns(self, ticket)

    @contextmanager
    def lent(self, ticket: _Ticket, job: _Job | None = None) -> Generator[None]:
        """Let a request run here that the Rust program keeps in its line (`turn_worker.py`).

        One of the profile that a crash of the program cut may still be ending: it is waited for,
        so that two never write to one chat.

        Raises:
            ChatStoppedError: the request was stopped while it waited.
        """
        profile = ticket.profile
        with self._turn:
            while not self._turn.wait_for(lambda: profile not in self._active, timeout=0.2):
                if ticket.stop.is_set():
                    raise ChatStoppedError
            self._active[profile] = ticket
            if job is not None:
                self._runs[profile] = job
        try:
            yield
        finally:
            with self._turn:
                del self._active[profile]
                self._runs.pop(profile, None)
                self._turn.notify_all()

    def holds(self, profile: str) -> bool:
        """Return whether this profile has a request in line or running."""
        with self._turn:
            return self._holds(profile)

    @contextmanager
    def workspace_change(self, profile: str) -> Generator[None]:
        """Keep one profile's file operation and agent turn from running together.

        Raises:
            ChatBusyError: a turn or workspace change already holds the profile.
        """
        with self._turn:
            if self._holds(profile):
                raise ChatBusyError
            self._editing.add(profile)
        try:
            yield
        finally:
            with self._turn:
                self._editing.remove(profile)

    def _ending(self, profile: str) -> bool:
        ticket = self._active.get(profile)
        return ticket is not None and ticket.ended

    def _holds(self, profile: str) -> bool:
        return (
            profile in self._active
            or profile in self._editing
            or any(t.profile == profile for t in self._line)
        )

    def _wait(self, ticket: _Ticket, waiting: Callable[[int], bool]) -> None:
        """Hold the ticket's place until it is first and a turn is free.

        Raises:
            ChatStoppedError: the request was stopped or gave up its place before its turn.
        """
        while True:
            with self._turn:
                if self._first(ticket):
                    self._line.pop(0)
                    ticket.wanting = False
                    ticket.holding = ticket.started = True
                    self._active[ticket.profile] = ticket
                    self._turn.notify_all()
                    return
                place = self._line.index(ticket) + 1
            stopped = ticket.stop.is_set()  # one that comes now is told to `waiting` next time
            if waiting(place) or stopped:
                raise ChatStoppedError
            with self._turn:
                if not self._first(ticket):
                    self._turn.wait(timeout=1.0)

    def _first(self, ticket: _Ticket) -> bool:
        holders = sum(1 for held in self._active.values() if held.holding)
        return (
            self._line[0] is ticket and holders + int(self._current_title is not None) < self.slots
        )

    def _running(self, chats: Chats) -> _Ticket | None:
        """Return the request running for the profile `chats` belongs to."""
        with self._turn:
            return self._active.get(chats.file.parent.name)

    def _end(self, ticket: _Ticket | None) -> None:
        """Mark the request's reply done: its profile's next request may follow at once."""
        if ticket is not None:
            with self._turn:
                ticket.ended = True
            if ticket.keeper is not None:
                ticket.keeper.ending()

    def _title_until(self, chats: Chats) -> int:
        with self._turn:
            ticket = self._active.get(chats.file.parent.name)
            if ticket is None or ticket.stop.is_set():
                return 0
            return time.time_ns() + TITLE_WAIT_S * 10**9

    def _queue_title(self, job: _TitleJob) -> None:
        with self._turn:
            ticket = self._active.get(job.chats.file.parent.name)
            if ticket is not None and ticket.keeper is not None:
                ticket.keeper.title(job.key, job.until, job.words, job.reply)
                return
            if (
                ticket is not None
                and not ticket.stop.is_set()
                and len(self._titles) < TITLE_QUEUE_LIMIT
            ):
                job = replace(job, stop=ticket.stop, session=ticket.session)
                self._titles.append(job)
                if not self._title_worker:
                    self._title_worker = True
                    try:
                        threading.Thread(
                            target=self._name_chats, name="jarvis-web-titles", daemon=True
                        ).start()
                    except RuntimeError:
                        self._title_worker = False
                        self._titles.pop()
                    else:
                        return
                else:
                    return
        with suppress(sqlite3.Error, OSError):
            job.chats.finish_title(job.key, job.until, None)

    def _name_chats(self) -> None:
        """Use an idle model slot only after the foreground reply has been delivered."""
        while True:
            with self._turn:
                if not self._titles:
                    self._title_worker = False
                    return
                job = self._titles[0]
                left = (job.until - time.time_ns()) / 1e9
                idle = not self._line and not any(t.holding for t in self._active.values())
                if not idle and left > 0 and not job.stop.is_set():
                    self._turn.wait(timeout=left)
                    continue
                self._titles.popleft()
                infer = idle and left > 0 and not job.stop.is_set()
                self._current_title = job
            try:
                with title_labels(job.request, job.chats.file.parent.name):
                    self._name_chat(job, infer=infer)
            finally:
                with self._turn:
                    self._current_title = None
                    self._turn.notify_all()

    def _name_chat(self, job: _TitleJob, *, infer: bool) -> None:
        def yield_to_chat() -> bool:
            with self._turn:
                return job.stop.is_set() or bool(self._line) or time.time_ns() >= job.until

        title = None
        retry = False
        try:
            if infer and job.chats.wants_title(job.key, job.until):
                retry = yield_to_chat()
                if not retry:
                    title = infer_title(self.model, job.words, job.reply, yield_to_chat)
        except ModelCancelledError:
            retry = True
        except ModelError, sqlite3.Error, OSError:
            pass
        if retry:
            with self._turn:
                if (
                    not job.retried
                    and not job.stop.is_set()
                    and time.time_ns() < job.until
                    and len(self._titles) < TITLE_QUEUE_LIMIT
                ):
                    self._titles.appendleft(replace(job, retried=True))
                    return
        with suppress(sqlite3.Error, OSError):
            job.chats.finish_title(job.key, job.until, title, cancelled=job.stop.is_set)

    def _stop_titles(self, profile: str, session: str | None = None) -> None:
        for job in (*self._titles, self._current_title):
            if (
                job is not None
                and job.chats.file.parent.name == profile
                and (session is None or job.session == session)
            ):
                job.stop.set()

    def stop(
        self,
        profile: str,
        request: str = "",
        chat: str = "",
        *,
        settle: bool = False,
        replaced: bool = False,
    ) -> bool:
        """Stop only the request that this profile names, running or still in line.

        A page that was closed and opened again, or another tab, does not know the request's ID;
        it may name the chat the profile's run is going on in instead. Returns whether a request
        was stopped. A request named that is not here yet is kept a minute, so its send, which a
        slow link can bring after the stop, ends at once (`admit`). With `replaced` another
        message is sent in its place.
        """
        with self._turn:
            stopped = False
            for ticket in (*self._active.values(), *self._line):
                if ticket.profile == profile and self._named(ticket, request, chat):
                    if ticket.resume_file is not None:
                        run_meta.discard_run(ticket.resume_file)
                    ticket.asked, ticket.replaced = True, ticket.replaced or replaced
                    if settle and ticket.tools:
                        ticket.settle = True
                    else:
                        ticket.stop.set()
                    stopped = True
            if not stopped and request:
                kept = self._stops.setdefault(profile, deque(maxlen=STOPS_KEPT))
                kept.append((request, self.clock()))
            self._turn.notify_all()
            return stopped

    def _named(self, ticket: _Ticket, request: str, chat: str) -> bool:
        """Whether `request` names the ticket, or `chat` the chat its run is going on in."""
        if request and ticket.request == request:
            return True
        job = self._runs.get(ticket.profile)
        job = job if job is not None and job.ticket is ticket else None  # not launched yet
        return bool(chat) and ticket.chat == chat and (job is None or job.run.going())

    def _stopped_early(self, profile: str, request: str) -> bool:
        """Whether a stop for `request` came before it; forget that stop either way."""
        kept = self._stops.get(profile)
        if not kept:
            return False
        now = self.clock()
        live = [(named, at) for named, at in kept if now - at < STOP_KEPT_S]
        kept.clear()
        kept.extend((named, at) for named, at in live if named != request)
        return any(named == request for named, _at in live)

    def steer(self, profile: str, request: str, words: str | Queued, chat: str = "") -> bool:
        """Offer words only to the active worker in their issuing browser session."""
        with self._turn:
            ticket = self._active.get(profile) or next(
                (waiting for waiting in self._line if waiting.profile == profile), None
            )
            if self.sandbox is None or ticket is None:
                return False
            if (
                ticket.command
                or ticket.asked
                or not self._named(ticket, request, chat)
                or ticket.stop.is_set()
            ):
                return False
            if isinstance(words, Queued):
                return words.session == ticket.session and ticket.steering.add(words.text, words.id)
            return ticket.steering.add(words)

    def stop_profile(self, profile: str) -> None:
        """Cancel this profile's request when one of its integrations is disconnected."""
        with self._turn:
            for ticket in (*self._active.values(), *self._line):
                if ticket.profile == profile:
                    ticket.stop.set()
            self._stop_titles(profile)
            self._turn.notify_all()

    def stop_session(self, profile: str, session: str) -> None:
        """Cancel any request started by this specific browser session."""
        if not session:
            return
        with self._turn:
            for ticket in (*self._active.values(), *self._line):
                if ticket.profile == profile and ticket.session == session:
                    ticket.signed_out = True
                    ticket.stop.set()
            self._stop_titles(profile, session)
            self._turn.notify_all()

    def line(self, profile: str) -> dict[str, object]:
        """Report the line as one profile may see it: counts, its own place, its last timings."""
        with self._turn:
            places = [i for i, t in enumerate(self._line, 1) if t.profile == profile]
            return {
                "slots": self.slots,
                "running": len(self._active),
                "waiting": len(self._line),
                "place": places[0] if places else 0,
                "mine_running": profile in self._active,
                "last": dict(self._last.get(profile, {})),
            }

    # --- runs: a request the server owns, which a page follows and may leave -----------------

    def start_run(  # ruff: ignore[too-many-parameters] - one request and its options
        self,
        chats: Chats,
        key: str | None,
        words: str,
        *,
        request: str,
        session: str = "",
        alive: Callable[[], bool] | None = None,
        clip: str = "",
        web_owner: bool = False,
        images: Sequence[str] = (),
        speak: bool = False,
        opus: bool = False,
        effort: str = "",
        before_start: Callable[[Run], None] | None = None,
        new_chat: str = "",
        queue_kind: str = "",
    ) -> Run:
        """Admit a request and start it as a run: its events are kept for any page to follow.

        `alive` says whether the profile may still use the service; the run ends when it does not.
        `before_start` gets the run before it makes its first event: the page that sent the
        request follows it from there, so it hears audio, which is never kept for later.
        A profile that already has a request in line or running, or a full line, is refused
        (`ChatBusyError`), as is one whose request runs in another chat (`ChatElsewhereError`)
        and any request while the service is restarting (`ChatDrainingError`). A new chat takes
        `new_chat` as its ID when one is given (its queue was kept under it). A chat's held queue
        sends again after this request (`Queues.hold`).
        """
        chat = key or new_chat or uuid4().hex
        ticket = self.admit(
            chats.file.parent.name, request, threading.Event(), session=session, chat=chat
        )
        ticket.command = queue_kind == "compact"
        try:
            job = self._new_job(
                chats,
                key,
                chat,
                words,
                ticket,
                web_owner=web_owner,
                effort=effort,
                images=images,
            )
            if before_start is not None:
                before_start(job.run)
            asked = _Request(
                chats,
                key,
                words,
                alive,
                None,
                clip,
                tuple(images),
                speak,
                opus,
                queued=bool(queue_kind),
            )
            self._launch(job, asked)
        except BaseException:
            ticket.release_run()
            self._leave(ticket)
            raise
        return job.run

    def _new_job(  # ruff: ignore[too-many-parameters] - what names a run and how it may be resumed
        self,
        chats: Chats,
        key: str | None,
        chat: str,
        words: str,
        ticket: _Ticket,
        *,
        web_owner: bool,
        effort: str,
        images: Sequence[str],
    ) -> _Job:
        try:
            ticket.lease.acquire(runs_folder(chats.file.parent))
        except BlockingIOError as exc:
            raise ChatBusyError from exc
        self.queues.hold(chats.file.parent, chat, held=False)
        display, prompt = run_meta.request_words(words, len(images))
        found = chats.get(key) if key else None
        folder = runs_folder(chats.file.parent)
        run = Run(
            chats.file.parent.name,
            chat,
            ticket.request,
            title=found[0] if found else provisional_title(display),
            words=display,
            file=folder / f"{chat}.{ticket.request}.ndjson",
        )
        meta: dict[str, object] = {
            "version": run_meta.META_VERSION,
            "chat": chat,
            "request": ticket.request,
            "display": display,
            "prompt": prompt,
            "effort": effort,
            "web_owner": web_owner,
            "session": chats.session(key) if key else new_session_id(),
            "sent_ms": time.time_ns() // 1_000_000,
            "started_at": run.started_at,
            "title": run.title,
            "resumes": 0,
            "existing": found is not None,
            "checkpoint": None,
            "images": list(images),
        }
        job = _Job(run, ticket, meta, folder / f"{chat}.{ticket.request}.json")
        if ticket.command:
            # Commands never become recovery prompts, even after an abrupt restart.
            job.file = None
            run.file = None
        else:
            self._save(job)
        return job

    def _launch(self, job: _Job, request: _Request) -> None:
        thread = threading.Thread(
            target=self._drive, args=(job, request), name="jarvis-web-run", daemon=True
        )
        job.run.inbox = job.ticket.steering
        job.run.issuer = job.ticket.session
        with self._turn:
            self._runs[job.run.profile] = job
            self._drivers = [t for t in self._drivers if t.is_alive()]
            self._drivers.append(thread)
        thread.start()

    def _cancelled(self, ticket: _Ticket, alive: Callable[[], bool] | None) -> Callable[[], bool]:
        """Return the check a run makes between steps: stopped, or the profile revoked."""
        checked = 0.0

        def ended() -> bool:
            nonlocal checked
            if ticket.stop.is_set():
                return True
            now = self.clock()
            if alive is not None and now >= checked + 0.25:
                checked = now
                if not alive():
                    ticket.stop.set()
                    return True
            return False

        return ended

    def _drive(self, job: _Job, request: _Request) -> None:
        """Run the request to its end on its own thread, whoever follows it.

        Once its model turn is let go, the chat's queue may go on while it is still spoken.
        """
        with run_labels(job.run, str(job.meta.get("session", ""))):
            self._drive_labelled(job, request)
        stratalog.move_when_full()

    def _drive_labelled(self, job: _Job, request: _Request) -> None:
        speaking: threading.Thread | None = None
        began, before = time.perf_counter(), self._last.get(job.run.profile)
        try:
            with end_told(job.run, job.ticket):
                speaking = self._answer_run(job, request)
        finally:
            job.ticket.release_run()
            last = self._last.get(job.run.profile)  # an earlier message's, if this one kept none
            run_ended(job.run, began, None if last is before else last, cut=job.ticket.cut)
            self._go_on(job, request)
            if speaking is not None:
                speaking.join()
            self._finish(job)

    def last_timings(self, profile: str) -> dict[str, float] | None:
        """Return how long the parts of the profile's last answer took."""
        return self._last.get(profile)

    def _go_on(self, job: _Job, request: _Request) -> None:
        """Send what the chat's queue holds next, as the way the run ended allows (ADR 0055)."""
        from jarvis_host.webchat.run_control import Ended, go_on  # ruff: ignore[import-outside-top-level] - circular import guard

        ticket, meta = job.ticket, job.meta
        try:
            # Unread words are dropped with a deleted chat, a sign-out or a revoked profile.
            gone = (
                (request.key is not None and request.chats.get(request.key) is None)
                or ticket.signed_out
                or (request.alive is not None and not request.alive())
            )
            left = [] if gone else ticket.steering.waiting()
            ended = Ended(request.chats, request.alive, job.run, left, ticket.session)
            go_on(
                self,
                ended,
                asked=ticket.asked and not ticket.cut and not gone,
                web_owner=meta.get("web_owner") is True,
                speak=request.speak,
                opus=request.opus,
                effort=str(meta.get("effort", "")),
            )
        except Exception:
            LOG.exception("A web chat queue could not go on.")

    def _answer_run(self, job: _Job, request: _Request) -> threading.Thread | None:
        run, ticket, meta = job.run, job.ticket, job.meta
        cancelled = self._cancelled(ticket, request.alive)
        told = 0

        def waiting(place: int) -> bool:
            nonlocal told
            if place != told:
                told = place
                run.emit("queued", place=place)
            if not cancelled():
                return False
            if ticket.asked and not ticket.command:  # before its place in the line is another's
                chats, replaced = request.chats, ticket.replaced
                ticket.kept = keep_waiting(chats, run, meta, request.resume, replaced=replaced)
            return True

        def checkpoint(snapshot: dict[str, object]) -> None:
            meta["checkpoint"] = snapshot
            self._save(job)

        if request.resume is not None:
            kept = request.resume.checkpoint
            elapsed = kept.get("elapsed_s") if kept else None
            after = elapsed if isinstance(elapsed, int | float) else time.time() - run.started_at
            run.emit("resumed", after_s=round(float(after)))
        with self.seated(ticket, waiting) as waited:  # the turn is let go before its speech ends
            run_started(waited, len(request.images), request.queued, request.resume is not None)
            if request.queued and self.queue_refusal is not None:
                refused = self.queue_refusal(
                    run.profile, ticket.session, meta.get("web_owner") is True
                )
                if refused:
                    run.emit("error", error=refused)
                    return None
            if ticket.command:
                from jarvis_host.webchat.compact import compact_run  # ruff: ignore[import-outside-top-level] - shares admission errors

                compact_run(self, job, request, cancelled)
                return None
            return self.reply(
                request.chats,
                request.key,
                request.words,
                cancelled,
                run.emit,
                waited=waited,
                clip=request.clip,
                web_owner=meta.get("web_owner") is True,
                images=request.images,
                speak=request.speak,
                opus=request.opus,
                effort=str(meta.get("effort", "")),
                new_key=run.chat,
                session_id=str(meta.get("session", "")),
                sent_ms=int(str(meta["sent_ms"])),
                resume=request.resume,
                checkpoint=checkpoint,
            )

    def _finish(self, job: _Job) -> None:
        """The run's request is over: forget its files, or keep them when a restart cut it."""
        run = job.run
        with self._turn:
            if self._runs.get(run.profile) is job:
                del self._runs[run.profile]
        if job.ticket.cut:
            run.suspend()  # its files stay: the next start resumes it
            return
        run.remove()

    def _save(self, job: _Job) -> None:
        with self._turn:
            if job.file is not None and not job.ticket.asked:
                job.ticket.resume_file = job.file
                with suppress(OSError):
                    write_private(job.file, json.dumps(job.meta, ensure_ascii=False).encode())

    def run_of(self, profile: str, chat: str | None = None) -> Run | None:
        """Return the profile's run that is going on (in `chat`, when one is named), else None."""
        with self._turn:
            job = self._runs.get(profile)
        if job is None or not job.run.going() or (chat is not None and job.run.chat != chat):
            return None
        return job.run

    def drain(self, wait_s: float = 20.0) -> int:
        """Suspend active runs for restart. An explicit Stop is terminal."""
        with self._turn:
            self.draining = True
            jobs = [job for job in self._runs.values() if job.run.going() and not job.ticket.asked]
            for job in jobs:
                job.ticket.cut = True
                job.run.suspend()
                job.ticket.stop.set()
            self._turn.notify_all()
            drivers = list(self._drivers)
        for job in jobs:
            self._save(job)
        end = time.monotonic() + wait_s
        for thread in drivers:
            thread.join(max(0.0, end - time.monotonic()))
        return len(jobs)

    def resume_runs(
        self,
        root: Path,
        history: Callable[[str], Chats],
        alive: Callable[[str], Callable[[], bool] | None] = lambda _profile: None,
    ) -> int:
        """Resume eligible runs from the service state folder and count them."""
        resumed = 0
        folder = root / "runs"
        if not folder.is_dir():
            return 0
        for profile_dir in sorted(folder.iterdir()):
            if not profile_dir.is_dir() or not (root / "profiles" / profile_dir.name).is_dir():
                continue
            for meta_file in sorted(profile_dir.glob("*.json")):
                if self._resume_one(meta_file, history(profile_dir.name), alive(profile_dir.name)):
                    resumed += 1
        return resumed

    def _resume_one(self, meta_file: Path, chats: Chats, alive: Callable[[], bool] | None) -> bool:
        from jarvis_host.webchat.run_control import start_next  # ruff: ignore[import-outside-top-level] - circular import guard

        try:
            saved = run_meta.reserve_run(meta_file, chats)
        except OSError, sqlite3.Error:
            return False
        if not isinstance(saved, run_meta.Recovery):
            if saved:
                start_next(self, chats, alive, prefer=saved)
            return False
        run, resume = saved.run, saved.resume
        ask = _Request(chats, saved.key, resume.display, alive, resume, images=resume.images)
        ticket = None
        try:
            ticket = self.admit(run.profile, run.request, threading.Event(), chat=run.chat)
            ticket.lease = saved.lease
            job = _Job(run, ticket, saved.meta, meta_file)
            self._save(job)
            self._launch(job, ask)
        except BaseException as error:
            saved.lease.release()
            if ticket:
                self._leave(ticket)
            refused = (ChatBusyError, ChatDrainingError, ChatStoppedError)
            if not isinstance(error, (*refused, OSError, RuntimeError)):
                raise
            return False
        return True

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

        def checkpointed(snapshot: dict[str, object]) -> None:
            web_turn.checkpointed(snapshot)
            if checkpoint is not None:
                checkpoint(snapshot)

        key = key or new_key or uuid4().hex
        try:
            owner = self._running(chats)
            pictures = self.images.take(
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
                return None
            extra: dict[str, object] = {"site": web_turn.site} if web_turn.site else {}
            if steered:
                extra["steered"] = len(steered)
            stamp = time.time_ns()
            unnamed = previous is None or never_answered(title, saved)
            until = self._title_until(chats) if unnamed else 0
            if shown := chats.add(
                key,
                title,
                display_words,
                reply,
                stamp,
                session=session,
                web_state=web_turn.current,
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
            if until:
                named = _TitleJob(chats, key, until, display_words, reply, request=web_turn.run_id)
                self._queue_title(named)
            speaking = stream_speaker.finish_later(reply) if stream_speaker else None
        finally:
            _let_play(stream_speaker, speaking)
            self._count(chats, stats)
        return speaking

    def _count(self, chats: Chats, stats: dict[str, object]) -> None:
        """Count the tokens a request spent against its account, finished or not (ADR 0061)."""
        if self.on_spent is not None and isinstance(spent := stats.get("spent"), Spent):
            self.on_spent(chats.file.parent.name, spent)

    def _ended_stopped(  # ruff: ignore[too-many-parameters] - the turn's end and what to keep
        self,
        reply: object,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        *,
        speaker: StreamSpeaker | None,
        ticket: _Ticket | None,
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
            chats.web_state(key) if key and self.sandbox is not None else "",
            web_owner=web_owner,
            recovering=resume is not None,
            run_id=ticket.request if ticket else "",
            prior_summary=chats.memory_summary(key) if key and self.sandbox is not None else None,
            checkpoint=resume.checkpoint if resume is not None else None,
        )
        if resume and ticket and (job := self._runs.get(ticket.profile)) is not None:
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
        ticket: _Ticket | None = None,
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
            self._last[chats.file.parent.name] = timings
        if cancelled() or (ticket is not None and ticket.cut):
            return _STOPPED
        if web_turn.steps.acted():
            # What it began may have been done: the chat keeps it, so the next request knows.
            web_turn.memory = stopped_turn(web_turn, prompt_words, told, failed=True)
            return told
        send("error", error=told)
        return None

    def _failed(self, ticket: _Ticket | None, exc: Exception) -> None:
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
        ticket: _Ticket | None = None,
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
                    self.turns(ticket).done()
            if isinstance(reply, str):
                record.reply(session, reply, seconds=self.clock() - began)
        if cancelled():
            raise ChatStoppedError
        return (
            visible_answer(reply) if self.sandbox is not None and isinstance(reply, str) else reply
        )

    def _sandbox_reply(  # ruff: ignore[too-many-parameters] - one turn and its stream callbacks
        self,
        chats: Chats,
        history: list[Message],
        words: str,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        *,
        sandbox: Sandbox | EngineSandbox,
        session: str,
        pictures: Sequence[Picture],
        stats: dict[str, object],
        web_turn: WebTurn,
        effort: str,
        steering: Steering | None,
        ticket: _Ticket | None,
        resume: run_meta.Resume | None,
        checkpoint: Callable[[dict[str, object]], None] | None,
    ) -> str:
        def relay_step(info: dict[str, object]) -> None:
            info = web_turn.steps.resumed_step(info)
            web_turn.steps.observe(info)
            if ticket is not None and type(step_id := info.get("step_id")) is int:
                with self._turn:
                    if info.get("kind") == "tool":
                        ticket.tools.add(step_id)
                    elif info.get("kind") == "tool_done":
                        ticket.tools.discard(step_id)
                        if ticket.settle and not ticket.tools:
                            ticket.stop.set()
            send("step", **info)

        def relay_todos(rows: list[dict[str, str]]) -> None:
            web_turn.todos = rows
            send("todos", todos=rows)

        def model_wait(ahead: int | None) -> None:
            send("model_wait", waiting=ahead is not None, ahead=ahead or 0)

        workspaces = getattr(sandbox, "workspaces", None)
        with meter_written(workspaces, chats.file.parent.name, self.on_workspace_written):
            profile = chats.file.parent.name
            web_turn.sites = self.hosting.inventory(profile, web_turn) if self.hosting else []
            reply = sandbox.reply(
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
                turns=self.turns(ticket) if ticket is not None else None,
                model_wait=model_wait,
                context=lambda info: send("context", **info),
                compacted=web_turn.steps.compactions(send),
                todos=relay_todos,
                checkpoint=checkpoint,
                resume=resume.checkpoint if resume is not None else None,
                window=self.model_status().context,
            )
            if self.hosting and web_turn.site_change:
                return self.hosting.finish(web_turn, profile, reply, cancelled, steering=steering)
            return reply


def _let_play(speaker: StreamSpeaker | None, speaking: threading.Thread | None) -> None:
    """Let a play of the reply go on when it was not handed to `speaking`, its own thread."""
    if speaker is not None and speaking is None:
        speaker.close()
