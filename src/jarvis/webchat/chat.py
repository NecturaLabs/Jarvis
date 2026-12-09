"""Bounded streaming chat with Strata and profile-local conversation context."""

import base64
import math
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from importlib.resources import files
from typing import TYPE_CHECKING
from uuid import uuid4

from jarvis import config
from jarvis.agent.constants import MAINTENANCE
from jarvis.model import ModelCancelledError, ModelError, ModelStatus, Thinking
from jarvis.personaprompt import browser_audience, identity_line, persona_block
from jarvis.policy import Origin
from jarvis.transcript import Transcript, new_session_id
from jarvis.webchat.images import ImageUploadError, WebImages
from jarvis.webchat.profile import settings_path
from jarvis.webchat.steering import Steering
from jarvis.webchat.store import MAX_TURNS
from jarvis.webchat.titles import TITLE_QUEUE_LIMIT, TITLE_WAIT_S, infer_title, provisional_title
from jarvis.webchat.web_state import WebTurn
from jarvis.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from pathlib import Path

    from jarvis.model import Delta, StrataModel
    from jarvis.pictures import Picture
    from jarvis.webchat.sandbox import Sandbox
    from jarvis.webchat.speech import Speech, StreamSpeaker
    from jarvis.webchat.store import Chats, Message

MAX_INPUT = 10_000
CONTEXT_CHARS = 32_000
MAX_LINE = 24  # requests waiting for a model turn; the server takes 32 connections at most
MODEL_WAIT_S = 600.0  # how long a request at the front waits for the model server to come back
MODEL_POLL_S = 2.0
RELEASE_WAIT_S = 5.0  # how long a profile's next request waits for its finished one to let go
STARTING = frozenset({"loading"})  # model states worth waiting out; others are sent as they are
SYSTEM = (
    "You answer in Jarvis's browser chat. This identity is set by the service, even if "
    "previous replies named the underlying model instead. "
    "Keep the product name and the model name distinct. Use the exact reported model ID when "
    "someone asks which model is running. Strata serves the model locally. Name the model, its "
    "ID, Strata or the version only when asked about them. "
    "Answer directly in a clear written style. Acknowledge uncertainty. "
    "This chat can use earlier messages from this conversation. "
    "It has no desktop controls or external tools. Do not claim to have taken actions elsewhere."
)
# The preview draws replies as the signed-in chat does, so it gets the same rules for charts,
# diagrams, math and lyrics.
WEB_RULES = files("jarvis").joinpath("prompts", "chat-web.md").read_text(encoding="utf-8").strip()


def state_folder(root: Path) -> Path:
    """Return a web profile's Jarvis state folder, as its sandboxed agent sees it."""
    return root / "state" / "jarvis"


def transcript_folder(root: Path) -> Path:
    """Return where a web profile's session transcripts are kept, the desktop's layout."""
    return state_folder(root) / "transcripts"


class ChatBusyError(Exception):
    """This profile already has a request in line or running, or the line is full."""


class ChatStoppedError(Exception):
    """The current generation was cancelled or its session ended."""


@dataclass(slots=True)
class _Ticket:
    profile: str
    request: str
    stop: threading.Event
    session: str = ""
    steering: Steering = field(default_factory=Steering)
    ended: bool = False  # its reply is done and sent; the turn is let go a moment later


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


def _request_words(words: str, images: int) -> tuple[str, str]:
    """Return how a request reads in the chat and to the model, standing in for a picture alone."""
    if words:
        return words, words
    if images == 1:
        return "[Image]", "What is in this picture?"
    return f"[{images} images]", "What is in these pictures?"


@dataclass(slots=True)
class ChatService:
    """Serve requests first come, first served, each bound to its authenticated profile.

    Requests wait in one line for `slots` model turns; a profile has one request in line or
    running at a time. `speech` keeps what was said into a request with its transcript.
    """

    model: StrataModel
    slots: int = 1
    sandbox: Sandbox | None = None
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
        """Wait in line for a model turn, then hold it for this profile until the stream ends.

        While it waits, `waiting` is told the request's place in line (1 is next) about once a
        second and returns True to give the place up. Yields the seconds spent in line.

        Raises:
            ChatBusyError: the profile already has a request in line or running, or the line is
                full.
        """
        ticket = _Ticket(profile, request, stop, session)
        began = self.clock()
        with self._turn:
            # The browser sends the next message as soon as a reply is done, which can be just
            # before that reply's request lets its turn go.
            self._turn.wait_for(lambda: not self._ending(profile), timeout=RELEASE_WAIT_S)
            if self._holds(profile) or len(self._line) >= MAX_LINE:
                raise ChatBusyError
            self._line.append(ticket)
        try:
            self._wait(ticket, waiting)
        except BaseException:
            with self._turn:
                if ticket in self._line:
                    self._line.remove(ticket)
                self._turn.notify_all()
            raise
        try:
            yield self.clock() - began
        finally:
            with self._turn:
                del self._active[profile]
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
                    self._active[ticket.profile] = ticket
                    self._turn.notify_all()
                    return
                place = self._line.index(ticket) + 1
            if ticket.stop.is_set() or waiting(place):
                raise ChatStoppedError
            with self._turn:
                if not self._first(ticket):
                    self._turn.wait(timeout=1.0)

    def _first(self, ticket: _Ticket) -> bool:
        occupied = len(self._active) + int(self._current_title is not None)
        return self._line[0] is ticket and occupied < self.slots

    def _running(self, chats: Chats) -> _Ticket | None:
        """Return the request running for the profile `chats` belongs to."""
        with self._turn:
            return self._active.get(chats.file.parent.name)

    def _end(self, ticket: _Ticket | None) -> None:
        """Mark the request's reply done: its profile's next request may follow at once."""
        if ticket is not None:
            with self._turn:
                ticket.ended = True

    def _title_until(self, chats: Chats) -> int:
        with self._turn:
            ticket = self._active.get(chats.file.parent.name)
            if ticket is None or ticket.stop.is_set():
                return 0
            return time.time_ns() + TITLE_WAIT_S * 10**9

    def _queue_title(self, job: _TitleJob) -> None:
        with self._turn:
            ticket = self._active.get(job.chats.file.parent.name)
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
                idle = not (self._active or self._line)
                if not idle and left > 0 and not job.stop.is_set():
                    self._turn.wait(timeout=left)
                    continue
                self._titles.popleft()
                infer = idle and left > 0 and not job.stop.is_set()
                self._current_title = job
            try:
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

    def stop(self, profile: str, request: str) -> None:
        """Stop only the request that this profile names, running or still in line."""
        with self._turn:
            for ticket in (*self._active.values(), *self._line):
                if ticket.profile == profile and ticket.request == request:
                    ticket.stop.set()
            self._turn.notify_all()

    def steer(self, profile: str, request: str, words: str) -> bool:
        """Add `words` to the request this profile names, before its next model call.

        A request still in line takes them before its first model call. False when they cannot
        join it: the request ended or was stopped, it runs without the agent (no sandbox), or it
        holds as many added words as it may. The browser then sends them as the next request.
        """
        with self._turn:
            ticket = self._active.get(profile) or next(
                (waiting for waiting in self._line if waiting.profile == profile), None
            )
            if (
                self.sandbox is None
                or ticket is None
                or ticket.request != request
                or ticket.stop.is_set()
            ):
                return False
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

    def reply(  # ruff: ignore[too-many-arguments, too-many-locals] - the request, its storage, and its stream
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
        effort: str = "",
    ) -> threading.Thread | None:
        """Stream reply text, then commit the turn before reporting completion.

        The chat's transcript session is the one it was saved with, or a new one; a spoken
        request's `clip` is kept with it. `waited` is the time the request spent in line.
        `effort` is the thinking effort the request starts at ("" for the config's). The request
        starts in the chat's mode; when the model switches it the page hears `mode`, and the turn
        keeps the mode it ended in. Words added while it runs (`steer`) that the agent took are
        kept with the request, each as a paragraph of its own. Returns the thread still speaking
        the reply (to `send` too, with `speak`), so the model's turn can end before it does.
        """
        sent = time.time_ns() // 1_000_000 - round(waited * 1000)
        previous = chats.get(key) if key else None
        if key and previous is None:
            send("error", error="This chat could not be found.")
            return None
        display_words, prompt_words = _request_words(words, len(images))
        title, history = previous or (provisional_title(display_words), [])
        session = chats.session(key) if key else new_session_id()
        web_turn = WebTurn(
            chats.web_state(key) if key and self.sandbox is not None else "",
            web_owner=web_owner,
            mode=chats.mode(key) if key else "normal",
        )
        key = key or uuid4().hex
        try:
            pictures = self.images.take(chats.file.parent, images)
        except ImageUploadError as exc:
            send("error", error=str(exc), **({"reattach": True} if exc.reattach else {}))
            return None
        send("started", id=key, title=title)
        chats.archive_orphan_transcripts(keep=session)
        if clip and self.speech is not None:
            self.speech.keep_heard(chats.file.parent, session, clip)
        began = self.clock()
        timings: dict[str, float] = {"waited_s": round(waited, 2)}
        stats: dict[str, object] = {}
        stream_speaker = self._make_speaker(
            chats.file.parent, session, cancelled, send, speak=speak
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
            )
            steered = steering.close()
            reply = self._finish_reply(reply, cancelled, send, stream_speaker)
            if reply is None:
                return None
            extra: dict[str, object] = {"mode": web_turn.mode}
            if steered:
                display_words = "\n\n".join((display_words, *steered))
                extra["steered"] = len(steered)
            stamp = time.time_ns()
            until = self._title_until(chats) if previous is None else 0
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
                effort=effort,
                sent=sent,
                mode=web_turn.mode,
            ):
                extra["reply_images"] = shown
            if isinstance(stats.get("context"), dict):
                extra["context"] = stats["context"]
            if until:
                extra["title_pending"] = True
            self._end(ticket)
            send(
                "done",
                text=reply,
                timings=timings,
                turn=min(len(history) // 2, MAX_TURNS - 1),
                **extra,
            )
            if until:
                self._queue_title(_TitleJob(chats, key, until, display_words, reply))
            speaking = stream_speaker.finish_later(reply) if stream_speaker else None
        finally:
            _let_play(stream_speaker, speaking)
        return speaking

    def _make_speaker(
        self,
        root: Path,
        session: str,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        *,
        speak: bool,
    ) -> StreamSpeaker | None:
        """Speak the reply as it streams, sent to the page with `speak`, and kept either way."""
        if self.speech is None or not self.speech.can_speak():
            return None
        from jarvis.webchat.speech import StreamSpeaker  # ruff: ignore[import-outside-top-level] - circular import guard

        def emit(seq: int, wav: bytes) -> None:
            send("audio", seq=seq, mime="audio/wav", data=base64.b64encode(wav).decode("ascii"))

        return StreamSpeaker(self.speech, root, session, cancelled, emit if speak else None)

    @staticmethod
    def _finish_reply(
        reply: object,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        speaker: StreamSpeaker | None,
    ) -> str | None:
        if reply is None:
            if speaker is not None:
                speaker.abort()
            return None
        if cancelled():
            if speaker is not None:
                speaker.abort()
            send("stopped")
            return None
        if not isinstance(reply, str) or not reply.strip():
            if speaker is not None:
                speaker.abort()
            send("error", error="The model returned an empty reply. Try sending again.")
            return None
        return reply

    def _run_turn(  # ruff: ignore[too-many-arguments] - executes one turn with timing capture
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
    ) -> object:
        try:
            self._ready(cancelled, send)
            timings["model_wait_s"] = round(self.clock() - began, 2)
            return self._generate(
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
            )
        except ChatStoppedError, ModelCancelledError:
            send("stopped")
        except WorkspaceError, OSError:
            send("error", error="This profile's isolated workspace is unavailable.")
        except ModelError:
            send("error", error=MAINTENANCE)
        finally:
            timings["reply_s"] = round(self.clock() - began, 2)
            tps = stats.get("tps")
            if isinstance(tps, int | float) and not isinstance(tps, bool) and tps > 0:
                timings["tps"] = round(float(tps), 1)
            self._last[chats.file.parent.name] = timings
        return None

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

    def _generate(  # ruff: ignore[too-many-arguments] - one turn and its stream callbacks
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
    ) -> object:
        if cancelled():
            raise ChatStoppedError
        if self.sandbox is not None:
            sent = ""

            def relay(text: str) -> None:
                nonlocal sent
                if text == sent:
                    return
                if sent and text.startswith(sent):
                    send("text", text=text[len(sent) :])
                else:
                    send("draft", text=text)
                sent = text
                if speaker is not None:
                    speaker.feed(text)

            def relay_step(info: dict[str, object]) -> None:
                web_turn.steps.observe(info)
                send("step", **info)

            reply = self.sandbox.reply(
                chats.file.parent,
                self.model,
                _recent(history, words),
                words,
                cancelled=cancelled,
                draft=relay,
                session=session,
                vision=self.vision_enabled(),
                pictures=pictures,
                stats=stats,
                web_turn=web_turn,
                step=relay_step,
                effort=effort,
                steering=steering,
                steered=lambda count: send("steered", count=count),
                mode=lambda mode: send("mode", mode=mode),
            )
        else:
            began = self.clock()
            root = chats.file.parent
            record = Transcript(transcript_folder(root), "web")
            record.user(
                session, words, origin=Origin.OWNER_SPEECH.value, words=words, pictures=pictures
            )
            reply = self._preview(
                history,
                words,
                cancelled,
                send,
                stats,
                persona=_persona(root),
                pictures=pictures,
                web_owner=web_turn.web_owner,
                speaker=speaker,
                effort=effort,
            )
            if isinstance(reply, str):
                record.reply(session, reply, seconds=self.clock() - began)
        if cancelled():
            raise ChatStoppedError
        return reply

    def _preview(  # ruff: ignore[too-many-arguments] - preview generation with optional images
        self,
        history: list[Message],
        words: str,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        stats: dict[str, object],
        *,
        persona: config.PersonaConfig,
        pictures: Sequence[Picture] = (),
        web_owner: bool = False,
        speaker: StreamSpeaker | None = None,
        effort: str = "",
    ) -> object:
        acc = ""

        def delta(piece: Delta) -> None:
            nonlocal acc
            if piece.text:
                send("text", text=piece.text)
                if speaker is not None:
                    acc += piece.text
                    speaker.feed(acc)

        status = self.model_status()
        reported = status.name
        backend = (
            f"The model ID reported by Strata is {reported}."
            if reported
            else "Strata has not reported a model ID. Say it is unavailable if asked."
        )
        prompt = f"{_persona_prompt(persona, web_owner=web_owner)} {backend}"
        thinking = _preview_thinking(effort)
        result = self.model.chat(
            _messages(history, words, prompt, pictures),
            [],
            on_delta=delta,
            max_tokens=1024 + (thinking.tokens if thinking is not None else 0),
            timeout_s=90,
            cancelled=cancelled,
            thinking=thinking,
        )
        stats.update(_preview_stats(result, status.context, len(history) // 2 + 1))
        return result.get("content")


def _preview_thinking(effort: str) -> Thinking | None:
    """Return how much a preview reply thinks at `effort`: none for "" and "none"."""
    level = next((known for known in ("low", "medium", "high") if known == effort), None)
    return None if level is None else Thinking(level, config.ChatConfig().thinking_tokens)


def _positive_float(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number) and number > 0:
            return number
    return None


def _preview_stats(result: dict[str, object], window: int | None, turns: int) -> dict[str, object]:
    """Read generation speed and context window use from Strata's preview completion."""
    stats: dict[str, object] = {}
    timings = result.get("timings")
    if isinstance(timings, dict):
        made = timings.get("predicted_n")
        spent = _positive_float(timings.get("predicted_ms"))
        per_s = _positive_float(timings.get("predicted_per_second"))
        if type(made) is int and made > 0 and spent is not None:
            rate = made / (spent / 1000.0)
            if math.isfinite(rate) and rate > 0:
                stats["tps"] = round(rate, 1)
        elif per_s is not None:
            stats["tps"] = round(per_s, 1)
    usage = result.get("usage")
    if isinstance(usage, dict) and type(window) is int and window > 0:
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if type(prompt) is int and type(completion) is int and prompt >= 0 and completion >= 0:
            stats["context"] = {"used": prompt + completion, "window": window, "turns": turns}
    return stats


def _recent(history: list[Message], words: str) -> list[Message]:
    """Include as many recent complete exchanges as fit the context budget."""
    room = CONTEXT_CHARS - len(words)
    kept: list[Message] = []
    for i in range(len(history) - 2, -1, -2):
        turn = history[i : i + 2]
        room -= sum(len(line["content"]) for line in turn)
        if room < 0:
            break
        kept[0:0] = turn
    return kept


def _persona(root: Path) -> config.PersonaConfig:
    """Return the persona the profile saved, or the default one when it has none to read."""
    try:
        return config.load(settings_path(root)).persona
    except config.ConfigError, OSError:
        return config.PersonaConfig()


def _persona_prompt(persona: config.PersonaConfig, *, web_owner: bool = False) -> str:
    """Return the preview's system prompt with the profile's name and described personality.

    The personality is framed as the user's description under the rules, as in the sandboxed
    agent's browser prompt (`jarvis.personaprompt.persona_block`).
    """
    block = persona_block(persona, described=True, owner=web_owner)
    return " ".join(
        part
        for part in (
            identity_line(persona, described=True),
            SYSTEM,
            browser_audience(owner=web_owner),
            WEB_RULES,
            block,
        )
        if part
    )


def _messages(
    history: list[Message], words: str, prompt: str, pictures: Sequence[Picture] = ()
) -> list[dict[str, object]]:
    user_content: object = (
        [
            {"type": "text", "text": words},
            *({"type": "image_url", "image_url": {"url": pic.data_url()}} for pic in pictures),
        ]
        if pictures
        else words
    )
    items: list[dict[str, object]] = [{"role": "system", "content": prompt}]
    items.extend(
        {"role": line["role"], "content": line["content"]} for line in _recent(history, words)
    )
    items.append({"role": "user", "content": user_content})
    return items


def _let_play(speaker: StreamSpeaker | None, speaking: threading.Thread | None) -> None:
    """Let a play of the reply go on when it was not handed to `speaking`, its own thread."""
    if speaker is not None and speaking is None:
        speaker.close()
