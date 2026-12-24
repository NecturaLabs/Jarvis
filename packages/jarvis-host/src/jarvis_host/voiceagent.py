"""What the voice service hears is worked out by a program.

It is `jarvis-tools`, whose agent asks the model, runs the tools and keeps the conversation
(`host-rs/agent/src/voice.rs`). This process keeps the microphone, the speaker and the timers around
a request. Both talk over a private socket, one JSON object per line (`contracts/voice_agent.json`).

Whose words a request holds is said here, by how they were heard, and never read from the words. The
program asks before each step whether to go on. The answer waits while words said over the reply are
still made out, so that nothing begins that the owner is about to stop.
"""

from __future__ import annotations

import contextlib
import contextvars
import itertools
import json
import logging
import queue
import socket
import threading
import time
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, BinaryIO, Final, cast

from jarvis import contract, logfiles
from jarvis.hooks import Steer
from jarvis.jsonutil import obj
from jarvis.model import ModelError
from jarvis.policy import Origin
from jarvis_host import hostprogram, toolprogram
from jarvis_host.media import download
from jarvis_host.voicetools import VoiceTools

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping
    from pathlib import Path

    from jarvis.audit import AuditLog
    from jarvis.hooks import Hooks, Outcome
    from jarvis.operations import Registry
    from jarvis.pictures import Picture

log = logging.getLogger(__name__)

NO_ENGINE: Final[str] = contract.REPLIES["endings"]["no_engine"]
LOST: Final[str] = contract.REPLIES["endings"]["lost"]  # after it may have acted

LOOK_S: Final = 0.02  # how often a stop is looked for
SILENT_S: Final = 30.0  # without a word from one that is to stop: it says so while a tool runs on
AHEAD_S: Final = 75.0  # longer than the model may read ahead (`host-rs/agent/src/ahead.rs`)
GLANCE_S: Final = 25.0  # longer than the model may look (`host-rs/agent/src/glance.rs`)
OUTCOMES: Final = frozenset({"completed", "stopped", "failed"})


class _LostError(Exception):
    """The program ended, or said something that makes no sense."""


class _Line:
    """The program while it runs, with what it says in order."""

    def __init__(self, path: Path, service: Service) -> None:
        """Start the program at `path`. An `OSError` says why it cannot be used."""
        super().__init__()
        process, self._link, reader = toolprogram.begin(path, agent=service.about)
        self._process = process
        self._link.settimeout(None)
        # One line at a time: calls answer from threads of their own.
        self._saying = threading.Lock()
        self.said: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()
        # What it says of readings ahead: which one, and whether the model read it.
        self.read: queue.SimpleQueue[tuple[object, object]] = queue.SimpleQueue()
        # The same of the pictures it was asked about: whether one shows it, and what went wrong.
        self.seen: queue.SimpleQueue[tuple[object, object, object]] = queue.SimpleQueue()
        self.gone = threading.Event()
        self.closing = False  # it is to end, as this process does
        self._downloaded = service.downloaded
        threading.Thread(
            target=self._listen, args=(reader,), name="jarvis-voice-agent", daemon=True
        ).start()

    def _listen(self, reader: BinaryIO) -> None:
        downloads = 0  # that go on
        with contextlib.suppress(OSError, ValueError), reader:
            for line in reader:
                if not isinstance(said := json.loads(line), dict):
                    break  # it makes no sense, as one that is no JSON
                if said.get("type") == "read":
                    self.read.put((said.get("request"), said.get("read")))
                elif said.get("type") == "seen":
                    self.seen.put((said.get("request"), said.get("shows"), said.get("error")))
                elif said.get("type") == "download":
                    ended = said.get("ended")  # in one line, long after its request
                    downloads += 1 if ended is None else -1
                    if ended is not None:
                        self._downloaded(str(ended))
                else:
                    self.said.put(said)
        self.gone.set()
        self.said.put(None)
        self.read.put((None, False))
        self.seen.put((None, None, "the program ended"))
        if downloads > 0 and not self.closing:  # one at a time: it ended with the program
            self._downloaded(download.say("download", "failed"))

    def send(self, kind: str, **fields: object) -> None:
        """Say something to the program. One that is gone is told by what it says last."""
        said = json.dumps({"type": kind, **fields}, ensure_ascii=False)
        line = said.encode(errors="replace") + b"\n"  # half a character is no reason to say nothing
        with contextlib.suppress(OSError), self._saying:
            self._link.sendall(line)

    def end(self) -> None:
        """Hang up and wait until the program has ended."""
        hostprogram.hang_up(self._link)
        hostprogram.end(self._process, hostprogram.LAST_S)

    def cut(self) -> None:
        """Hang up without waiting: nobody goes on with it."""
        self.gone.set()
        with contextlib.suppress(OSError):
            self._link.shutdown(socket.SHUT_RDWR)
        threading.Thread(target=self.end, name="jarvis-voice-agent-end", daemon=True).start()


class _Request:
    """One request at the program, with the hooks of whoever made it."""

    def __init__(self, line: _Line, name: str, hooks: Hooks, tools: Callable[[], Registry]) -> None:
        super().__init__()
        self._tools = VoiceTools(tools, hooks)
        self._line, self._name, self._hooks = line, name, hooks
        self._stopped = self._told_over = False
        self._last = time.monotonic()  # when it last said something, or was told to stop
        self._cue: threading.Thread | None = None

    def run(self, **asked: object) -> tuple[str, Outcome]:
        """Have it worked out, and return the reply and how it ended.

        Raises:
            _LostError: the program ended, or said something that makes no sense.
        """
        self._line.send("ask", request=self._name, **asked)
        try:
            return self._until_done(self._hears)
        except _LostError:
            raise
        except BaseException:
            # The request ends there too, so that the conversation goes on with the next one.
            self._stop()
            try:
                self._until_done(self._hears_nothing)
            except _LostError:
                self._line.cut()  # it may work on, and would take no other request
            raise
        finally:
            self._settle()

    def _until_done(self, hears: Callable[[dict[str, Any]], None]) -> tuple[str, Outcome]:
        while True:
            try:
                said = self._line.said.get(timeout=LOOK_S)
            except queue.Empty:
                self._look()
                if self._stopped and time.monotonic() - self._last > SILENT_S:
                    log.error("the program that answers does not stop")  # ruff: ignore[logging-error-instead-of-exception] - nothing was sent
                    raise _LostError from None
                continue
            self._last = time.monotonic()
            if said is None:
                self._line.said.put(None)  # for whoever asks next
                raise _LostError
            self._look()
            if said.get("request") != self._name:
                continue
            if said.get("type") == "done":
                reply, outcome = said.get("reply"), said.get("outcome")
                if not isinstance(reply, str) or outcome not in OUTCOMES:
                    raise _LostError
                return reply, cast("Outcome", outcome)
            try:
                hears(said)
            except KeyError as exc:
                raise _LostError from exc

    def _look(self) -> None:
        if self._stopped:
            return
        if self._hooks.cancelled():  # waits while words are made out
            self._stop()
        elif not self._told_over and self._hooks.steering():
            self._told_over = True
            self._line.send("spoken_over", request=self._name)

    def _stop(self) -> None:
        self._stopped, self._last = True, time.monotonic()
        self._line.send("stop", request=self._name)

    def _settle(self) -> None:
        """Wait for a line about a model that loads: nothing else is said over it."""
        if self._cue is not None:
            self._cue.join()
            self._cue = None

    def _hears(self, said: dict[str, Any]) -> None:
        hooks, kind = self._hooks, said["type"]
        if kind in {"say", "cue"}:
            self._says(said)
        elif kind == "question":
            self._answer(said)
        elif kind == "row":
            if hooks.recorded is not None:
                hooks.recorded(obj(said["event"]))
        elif kind == "session":
            logfiles.label(session=str(said["name"]))
            hooks.session(str(said["name"]))
        elif kind == "slow":
            hooks.started_slow(str(said["tool"]))
        elif kind != "still_ends":
            {"answering": hooks.answering, "hush": hooks.hush, "quiet": hooks.quiet}[kind]()

    def _says(self, said: dict[str, Any]) -> None:
        if said["type"] == "cue":
            self._settle()
            cues = {"waking": self._hooks.waking, "still_waiting": self._hooks.still_waiting}
            says = cues[said["name"]]
            self._cue = threading.Thread(
                target=logfiles.carrying(says), name="jarvis-cue", daemon=True
            )
            self._cue.start()
        elif not self._stopped and self._hooks.speak is not None:
            # Nothing that was written before a stop is said after it.
            self._settle()
            self._hooks.speak(str(said["text"]))

    def _use_tool(self, asked: dict[str, Any]) -> None:
        """Do a step of a call on a thread of its own: the request goes on meanwhile."""
        self._settle()  # the model is there, so its line comes before what the call plays

        def use() -> None:
            said = self._tools.answer(asked)
            self._line.send("answer", question=asked["question"], said=said)

        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(use,), name="jarvis-tool", daemon=True).start()

    def _answer(self, asked: dict[str, Any]) -> None:
        if asked["what"] == "tool":
            self._use_tool(asked)
            return
        match asked["what"]:
            case "goes_on":
                said: object = not self._stopped
            case "narrate":
                said = self._hooks.narrate(str(asked["line"]))
            case "cut_call":
                said = self._tools.start_of(str(asked["name"]), str(asked["arguments"]))
            case "words":
                self._told_over = False  # those said from now on are told again
                said = [self._over(steer) for steer in self._hooks.steer()]
            case "until_heard":
                self._settle()
                said = self._hooks.until_heard()
                self._look()  # a stop, or the words, before the answer
            case "heard":
                self._settle()
                said = self._hooks.heard_reply()
            case _:
                raise _LostError
        self._line.send("answer", question=asked["question"], said=said)

    @staticmethod
    def _over(steer: str | Steer) -> dict[str, object]:
        """Return words said over the request, as whose they are by how they were heard."""
        said = steer if isinstance(steer, Steer) else Steer(steer)
        about = {"origin": said.origin.value, "heard": said.heard, "overlap": said.pc_overlap}
        return {"text": said.text, **about}

    def _hears_nothing(self, said: dict[str, Any]) -> None:
        if said["type"] == "question":
            answer = {"goes_on": False, "until_heard": False, "words": []}.get(said["what"])
            self._line.send("answer", question=said["question"], said=answer)


@dataclass(frozen=True, slots=True)
class Service:
    """What this voice service has for its requests. All but `about` may change while it runs."""

    about: Mapping[str, object]  # what the program must know of it at its start
    tools: Callable[[], Registry]  # of which the program asks for those that only it can do
    # Whether the owner let those heard in PC audio act for them at a time.
    authorized: Callable[[float | None], bool] = lambda _at: False
    live: Callable[[], Mapping[str, object]] = dict  # what differs from the settings by now
    sees: Callable[[], bool] = lambda: False  # whether the model can see pictures now
    downloaded: Callable[[str], None] = lambda _line: None  # hears how a download ended


class VoiceAgent:
    """Answers the voice service's requests, by the program that works them out."""

    def __init__(self, path: Path, audit: AuditLog, service: Service) -> None:
        """Have the program at `path` answer what `service` hears."""
        super().__init__()
        self._path, self._audit, self._service = path, audit, service
        self._answering, self._ahead = threading.Lock(), threading.Lock()
        self._looking = threading.Lock()
        self._names = map(str, itertools.count(1))  # of readings ahead and of pictures
        self._line: _Line | None = None
        weakref.finalize(self, _closes, lines := list[_Line]())
        self._lines = lines

    def _running(self) -> _Line:
        """Return the program that runs, a new one after one that ended, or raise an `OSError`."""
        if self._line is None or self._line.gone.is_set():
            if self._line is not None:
                self._line.cut()  # what is left of the one that ended
            self._line = _Line(self._path, self._service)
            self._lines[:] = [self._line]
        return self._line

    def handle(
        self,
        text: str,
        hooks: Hooks,
        origin: Origin = Origin.OWNER_SPEECH,
        *,
        steered_by: Collection[str] = (),
        scheduled: bool = False,
    ) -> str:
        """Answer one request and return the reply.

        Whose it is goes by how the service heard it, and is said beside the words. A request whose
        program is lost is not made again: its tools may have done something.
        """
        heard = origin is Origin.PC_AUDIO
        source = "job" if scheduled else "pc" if heard else "mic"
        with logfiles.request_labels(channel="voice", source=source) as labels, self._answering:
            asked = {
                "words": text,
                "origin": origin.value,
                "delegated": heard
                and not scheduled
                and self._service.authorized(hooks.pc_audio_at),
                "scheduled": scheduled,
                "steered_by": sorted(steered_by),
                "recording": hooks.input_recording,
                "echo": hooks.pc_echo,
                "overlap": hooks.pc_overlap,
                "wake_gap_s": hooks.pc_wake_gap_s,
                "commands": hooks.commands.value,
                "live": self._service.live(),
            }
            try:
                line = self._running()
            except OSError as exc:
                why = hostprogram.nameless(str(exc), self._path)
                log.error("the program that answers cannot be used: %s", why)  # ruff: ignore[logging-error-instead-of-exception] - the reason says it all
                return self._lost(hooks, started=False)
            request = _Request(line, labels["request"], hooks, self._service.tools)
            try:
                reply, outcome = request.run(**asked)
            except _LostError:
                line.cut()
                self._line = None
                log.error("the program that answers was lost during a request")  # ruff: ignore[logging-error-instead-of-exception] - nothing more is known
                return self._lost(hooks, started=True)
            hooks.finished(outcome)
            return reply

    def _lost(self, hooks: Hooks, *, started: bool) -> str:
        """Say that nobody knows what became of a request, or that none was `started`."""
        said = LOST if started else NO_ENGINE
        self._audit.record("engine_lost", started=started)
        if hooks.cancelled():
            hooks.finished("stopped")
            return ""
        if hooks.speak is not None:
            hooks.speak(said)
        hooks.finished("failed")
        self._audit.record("reply", text=said, seconds=0.0)
        return said

    def ready(self) -> None:
        """Have the program started, so that the next request need not wait for that."""
        if self._answering.acquire(blocking=False):  # else it is in use
            try:
                self._running()
            except OSError as exc:  # the request says so
                log.warning("the program that answers does not start: %s", type(exc).__name__)
            finally:
                self._answering.release()

    def prime(self) -> bool:
        """Have the model read the instructions and the tools, and return whether it did."""
        return self._reads_ahead("prompt") is True

    def prime_if_changed(self) -> bool:
        """The same at a wake word, when they are others than the model read last."""
        return self._reads_ahead("if_changed") is True

    def prime_conversation(self) -> bool | None:
        """Have the model read all that the next request begins with, while it is said.

        Return None when there was nothing to do.
        """
        return self._reads_ahead("conversation")

    def _reads_ahead(self, what: str) -> bool | None:
        """Wait until the model read ahead. A request may begin meanwhile."""
        if not self._ahead.acquire(blocking=False):
            return None  # it reads already
        try:
            if not self._answering.acquire(blocking=False):
                return None  # a request reads what it needs
            try:
                line, name = self._running(), next(self._names)
                line.send("ahead", request=name, what=what, live=self._service.live())
            except OSError:
                return False
            finally:
                self._answering.release()
            named: object = ""
            read: object = None
            with contextlib.suppress(queue.Empty):
                while named not in {name, None}:  # an earlier one may have come late
                    named, read = line.read.get(timeout=AHEAD_S)
                return read if isinstance(read, bool) else None
            return False
        finally:
            self._ahead.release()

    def sees(self) -> bool:
        """Whether the model of the mode Jarvis is in can see pictures."""
        return self._service.sees()

    def glance(self, picture: Picture, condition: str) -> bool:
        """Return whether `picture` shows `condition`, for a watch.

        A request may begin meanwhile. Below one that runs nobody looks: the watch asks again.

        Raises:
            ModelError: nobody knows, and why.
        """
        with self._looking:
            if not self._answering.acquire(blocking=False):
                return False  # the watch drops what was seen below a request
            try:
                line, name = self._running(), next(self._names)
                line.send(
                    "glance",
                    request=name,
                    picture=picture.data_url(),
                    condition=condition,
                    live=self._service.live(),
                )
            except OSError as exc:
                raise ModelError(hostprogram.nameless(str(exc), self._path)) from exc
            finally:
                self._answering.release()
            named: object = ""
            shows: object = None
            why: object = "it took too long"
            with contextlib.suppress(queue.Empty):
                while named not in {name, None}:  # an earlier one may have come late
                    named, shows, why = line.seen.get(timeout=GLANCE_S)
            if isinstance(shows, bool) and named == name:
                return shows
            raise ModelError(str(why))


def _closes(lines: list[_Line]) -> None:
    for line in lines:
        line.closing = True
        line.end()
