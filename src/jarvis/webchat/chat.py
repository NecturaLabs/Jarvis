"""Bounded streaming chat with Strata and profile-local conversation context."""

import math
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

from jarvis.model import ModelCancelledError, ModelError, ModelStatus
from jarvis.policy import Origin
from jarvis.transcript import Transcript, new_session_id
from jarvis.webchat.store import MAX_TURNS
from jarvis.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from jarvis.model import Delta, StrataModel
    from jarvis.webchat.sandbox import Sandbox
    from jarvis.webchat.speech import Speech
    from jarvis.webchat.store import Chats, Message

MAX_INPUT = 4000
CONTEXT_CHARS = 16000
MAX_LINE = 24  # requests waiting for a model turn; the server takes 32 connections at most
MODEL_WAIT_S = 600.0  # how long a request at the front waits for the model server to come back
MODEL_POLL_S = 2.0
STARTING = frozenset({"loading"})  # model states worth waiting out; others are sent as they are
SYSTEM = (
    "Your name is Jarvis. You are the Jarvis web assistant. This identity is set by the "
    "service, even if previous replies named the underlying model instead. "
    "Keep the product name and the model name distinct. Use the exact reported model ID when "
    "someone asks which model is running. Strata serves the model locally. "
    "Answer directly in a clear written style. Acknowledge uncertainty. "
    "This chat can answer in text and use earlier messages from this conversation. "
    "It has no desktop controls or external tools. Do not claim to have taken actions elsewhere."
)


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
    clock: Callable[[], float] = time.monotonic
    model_poll_s: float = MODEL_POLL_S
    _turn: threading.Condition = field(default_factory=threading.Condition)
    _line: list[_Ticket] = field(default_factory=list[_Ticket])
    _active: dict[str, _Ticket] = field(default_factory=dict[str, _Ticket])
    _last: dict[str, dict[str, float]] = field(default_factory=dict[str, dict[str, float]])
    _probe_lock: threading.Lock = field(default_factory=threading.Lock)
    _probe_at: float = -10.0
    _probe_cached: ModelStatus | None = None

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

    def _holds(self, profile: str) -> bool:
        return profile in self._active or any(t.profile == profile for t in self._line)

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
        return self._line[0] is ticket and len(self._active) < self.slots

    def stop(self, profile: str, request: str) -> None:
        """Stop only the request that this profile names, running or still in line."""
        with self._turn:
            for ticket in (*self._active.values(), *self._line):
                if ticket.profile == profile and ticket.request == request:
                    ticket.stop.set()
            self._turn.notify_all()

    def stop_profile(self, profile: str) -> None:
        """Cancel this profile's request when one of its integrations is disconnected."""
        with self._turn:
            for ticket in (*self._active.values(), *self._line):
                if ticket.profile == profile:
                    ticket.stop.set()
            self._turn.notify_all()

    def stop_session(self, profile: str, session: str) -> None:
        """Cancel any request started by this specific browser session."""
        if not session:
            return
        with self._turn:
            for ticket in (*self._active.values(), *self._line):
                if ticket.profile == profile and ticket.session == session:
                    ticket.stop.set()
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

    def reply(  # ruff: ignore[too-many-arguments] - the request, its storage, and its stream
        self,
        chats: Chats,
        key: str | None,
        words: str,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        *,
        coding: bool = False,
        waited: float = 0.0,
        clip: str = "",
    ) -> None:
        """Stream reply text, then commit the turn before reporting completion.

        The chat's transcript session is the one it was saved with, or a new one; a spoken
        request's `clip` is kept with it. `waited` is the time the request spent in line.
        """
        previous = chats.get(key) if key else None
        if key and previous is None:
            send("error", error="This chat could not be found.")
            return
        title, history = previous or (" ".join(words.split())[:72], [])
        session = chats.session(key) if key else new_session_id()
        key = key or uuid4().hex
        send("started", id=key, title=title)
        root = chats.file.parent
        if clip and self.speech is not None:
            self.speech.keep_heard(root, session, clip)
        began = self.clock()
        timings: dict[str, float] = {"waited_s": round(waited, 2)}
        stats: dict[str, object] = {}
        try:
            self._ready(cancelled, send)
            timings["model_wait_s"] = round(self.clock() - began, 2)
            reply = self._generate(
                chats, history, words, cancelled, send, coding=coding, session=session, stats=stats
            )
        except ChatStoppedError, ModelCancelledError:
            send("stopped")
            return
        except WorkspaceError, OSError:
            send("error", error="This profile's isolated workspace is unavailable.")
            return
        except ModelError:
            send("error", error="Jarvis couldn't reach the model. Try again in a moment.")
            return
        finally:
            timings["reply_s"] = round(self.clock() - began, 2)
            tps = stats.get("tps")
            if isinstance(tps, int | float) and not isinstance(tps, bool) and tps > 0:
                timings["tps"] = round(float(tps), 1)
            self._last[root.name] = timings
        if cancelled():
            send("stopped")
            return
        if not isinstance(reply, str) or not reply.strip():
            send("error", error="The model returned an empty reply. Try sending again.")
            return
        chats.add(key, title, words, reply, time.time_ns(), session=session)
        extra: dict[str, object] = {}
        if isinstance(stats.get("context"), dict):
            extra["context"] = stats["context"]
        send(
            "done",
            text=reply,
            timings=timings,
            turn=min(len(history) // 2, MAX_TURNS - 1),
            **extra,
        )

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
        coding: bool,
        session: str,
        stats: dict[str, object],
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

            reply = self.sandbox.reply(
                chats.file.parent,
                self.model,
                _recent(history, words),
                words,
                cancelled=cancelled,
                draft=relay,
                coding=coding,
                session=session,
                stats=stats,
            )
        else:
            began = self.clock()
            record = Transcript(transcript_folder(chats.file.parent), "web")
            record.user(session, words, origin=Origin.OWNER_SPEECH.value, words=words)
            reply = self._preview(history, words, cancelled, send, stats)
            if isinstance(reply, str):
                record.reply(session, reply, seconds=self.clock() - began)
        if cancelled():
            raise ChatStoppedError
        return reply

    def _preview(
        self,
        history: list[Message],
        words: str,
        cancelled: Callable[[], bool],
        send: Callable[..., None],
        stats: dict[str, object],
    ) -> object:
        def delta(piece: Delta) -> None:
            if piece.text:
                send("text", text=piece.text)

        status = self.model_status()
        reported = status.name
        backend = (
            f"The model ID reported by Strata is {reported}."
            if reported
            else "Strata has not reported a model ID. Say it is unavailable if asked."
        )
        result = self.model.chat(
            _messages(history, words, f"{SYSTEM} {backend}"),
            [],
            on_delta=delta,
            max_tokens=1024,
            timeout_s=90,
            cancelled=cancelled,
        )
        stats.update(_preview_stats(result, status.context, len(history) // 2 + 1))
        return result.get("content")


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


def _messages(history: list[Message], words: str, prompt: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": prompt},
        *({"role": line["role"], "content": line["content"]} for line in _recent(history, words)),
        {"role": "user", "content": words},
    ]
