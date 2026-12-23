"""The work of one request for the Rust program, which keeps the line, the queue and the run.

`host-rs/web/src/runs/turn.rs` opens a socket for each piece of work and writes what it is:

- `reply`: answer a message (`ChatService.reply`), or go on with it after a restart;
- `command` and `compact`: sum a chat up, for a message that says so or for the page's button;
- `title`: name a new chat, `keep`: save a message that was stopped in the line;
- `recover`: tell what a restart left of a request.

After that both sides write lines of JSON at any time, each with a `say`. The thread that does the
work never writes to the socket: a second one sends what it said, a third takes what comes.

It waits for the program with no lock held: for a turn of the model, for a checkpoint, and while the
program does the engine's part of a reply (`turn_front.py`). The first two are answered out of the
program's own line and disk, never by asking here first. The engine waits for this side only once
its event is on the way here, and its checkpoints are answered as any other. So a wait always ends
(ADR 0070). When the program ends, the work stops, and saves nothing that the next
program will do again.

A side that has nothing to say for `PING_S` says `here`. One that says nothing for `SILENT_S`, or
takes nothing, hangs, and is left as if it had ended. The work itself may take as long as it needs.
"""

import contextlib
import json
import logging
import math
import queue
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

from jarvis import contract
from jarvis.jsonutil import unbroken_json
from jarvis.logline import event
from jarvis.model import ModelCancelledError, ModelError
from jarvis_host import stratalog
from jarvis_host.webchat import run_meta
from jarvis_host.webchat.chat import ChatBusyError, ChatStoppedError, _Job, _Request
from jarvis_host.webchat.chaterrors import end_told
from jarvis_host.webchat.compact import BUSY, CANCELLED, compact_held, compact_run
from jarvis_host.webchat.runs import Run, event_line
from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.stopped_turns import keep_waiting
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.tickets import _Ticket
from jarvis_host.webchat.titles import infer_title
from jarvis_host.webchat.weblog import run_labels, title_labels

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from typing import BinaryIO

    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.server import Site

type Asked = dict[str, Any]

LOG = logging.getLogger(__name__)
# How long a message waits for work of its profile that a crash of the program cut. A stopped
# sandbox is ended within seconds. What outlives that keeps the profile, and the page hears "busy".
ENDS_WITHIN_S = 60.0
PING_S: float = contract.LIMITS["work"]["sign_ms"] / 1000
SILENT_S: float = contract.LIMITS["work"]["silence_ms"] / 1000


@dataclass(slots=True)
class _Steers(Steering):
    """Added words that the program keeps, and lets go once the worker reads them."""

    reads: Callable[[], None] | None = None

    @override
    def pending(self) -> list[str]:
        reads, self.reads = self.reads, None
        if reads is not None:
            reads()
        return super().pending()


class _Program:
    """The program's end of one piece of work."""

    def __init__(self, held: socket.socket, profile: str) -> None:
        self._held = held
        self._out: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self._changed = threading.Condition()  # over the five below
        self._has_turn = False
        self._ahead = 0
        self._asked = self._kept = 0  # checkpoints
        self._gone = False
        self._told: queue.SimpleQueue[Asked | None] = queue.SimpleQueue()  # of the engine's part
        self.ticket = _Ticket(profile, "", threading.Event(), started=True, keeper=self)
        self.ticket.steering = _Steers(reads=partial(self.say, "reads"))

    def say(self, what: str, /, **values: object) -> None:
        """Send one line, after those before it."""
        self._out.put(event_line({"say": what, **values}))

    @contextlib.contextmanager
    def heard(self, lines: BinaryIO) -> Generator[None]:
        """Send and take lines until the block ends and all that was said is sent."""
        threads = [
            threading.Thread(target=self._send, name="jarvis-web-says", daemon=True),
            threading.Thread(
                target=self._listen, args=(lines,), name="jarvis-web-hears", daemon=True
            ),
        ]
        for thread in threads:
            thread.start()
        try:
            yield
        finally:
            self._out.put(None)
            threads[0].join()
            with contextlib.suppress(OSError):
                self._held.shutdown(socket.SHUT_RDWR)
            threads[1].join()

    def _send(self) -> None:
        with contextlib.suppress(OSError):
            while (line := self._next()) is not None:
                self._held.sendall(line)
            return
        with contextlib.suppress(OSError):  # the other thread hears that the program is gone
            self._held.shutdown(socket.SHUT_RDWR)
        while self._out.get() is not None:
            pass

    def _next(self) -> bytes | None:
        """Wait for what to send next, or for the time to show that this side is there."""
        try:
            return self._out.get(timeout=PING_S)
        except queue.Empty:
            return event_line({"say": "here"})

    def _listen(self, lines: BinaryIO) -> None:
        try:
            for line in lines:
                if not line.endswith(b"\n"):
                    break  # the program ended as it wrote this
                self._hear(json.loads(line))
        except OSError:  # a silent program's, too
            with contextlib.suppress(OSError):  # what is being sent to it ends
                self._held.shutdown(socket.SHUT_RDWR)
        except (ValueError, TypeError, LookupError) as exc:
            event(
                LOG,
                "web.work.unreadable",
                "A line of Jarvis Web's front program could not be read",
                level=logging.ERROR,
                error=type(exc).__name__,
            )
        finally:  # whatever it was, nobody may wait for this end any more
            ticket = self.ticket
            ticket.cut = True  # what is still under way goes on in the next program
            ticket.stop.set()
            with self._changed:
                self._gone = True
                self._changed.notify_all()
            self._told.put(None)

    def _hear(self, said: Asked) -> None:
        ticket = self.ticket
        match said["say"]:
            case "steer":
                ticket.steering.add(said["text"], said["id"])
            case "stop":
                ticket.asked, ticket.replaced = said["asked"], said["replaced"]
                ticket.signed_out, ticket.cut = said["signed_out"], said["cut"]
                ticket.stop.set()
            case "told" | "watch" | "ended":
                self._told.put(said)
            case what:
                with self._changed:
                    if what == "turn":
                        self._has_turn = True
                    elif what == "ahead":
                        self._ahead = said["count"]
                    elif what == "kept":
                        self._kept = said["at"]
                    self._changed.notify_all()

    def checkpoint(self, state: dict[str, object]) -> None:
        """Return once the program has kept from where to go on, or is gone."""
        with self._changed:
            self._asked += 1
            at = self._asked
            self.say("checkpoint", at=at, state=state)
            self._changed.wait_for(lambda: self._kept >= at or self._gone)

    def follow(self, asked: Asked, server: Asked) -> Iterator[Asked]:
        """Have the program do the engine's part of a reply, and yield what it says.

        The last line says how it ended. There is none when the program is gone.
        """
        self.say("engine", asked=unbroken_json(asked), server=server)
        while (said := self._told.get()) is not None:
            yield said
            if said["say"] == "ended":
                return

    def want(self) -> None:
        """Join the line for a turn of the model."""
        self.say("want")

    def poll(self) -> bool:
        """Return whether the turn asked for has come, once for each."""
        with self._changed:
            has_turn, self._has_turn = self._has_turn, False
            return has_turn

    def ahead(self) -> int:
        """Return how many requests are ahead, as the program said last."""
        with self._changed:
            return self._ahead

    def done(self) -> None:
        """Give the turn back."""
        self.say("gives")

    def close(self) -> None:
        """Leave the line and give back whatever turn is held."""
        self.say("leaves")

    def ending(self) -> None:
        """Say that the reply is done: the profile's next request may follow at once."""
        self.say("ending")

    def title(self, key: str, until: int, words: str, reply: str) -> None:
        """Ask for a name for this new chat once nobody needs the model."""
        self.say("title", chat=key, until=until, words=words, reply=reply)


class _Run(Run):
    """A run whose events the program numbers and keeps."""

    def __init__(self, program: _Program, asked: Asked) -> None:
        meta = asked["meta"]
        super().__init__(
            asked["profile"],
            meta["chat"],
            meta["request"],
            title=meta["title"],
            words=meta["display"],
            started_at=meta["started_at"],
            file=Path(asked["events"]) if asked["events"] else None,
        )
        self.seq = asked["seq"]  # the events up to here are in the file
        self._program = program

    @override
    def emit(self, kind: str, /, **values: object) -> None:
        kind, values = self.noted(kind, values)
        self._program.say("event", kind=kind, values=values)


def work(site: Site, _question: dict[str, object], held: socket.socket) -> None:
    """Do what the first line on `held` asks for. The last line says that it is over."""
    held.settimeout(SILENT_S)
    with held, held.makefile("rb") as lines:
        first = b""
        with contextlib.suppress(OSError):
            first = lines.readline()
        if not first.endswith(b"\n"):
            return  # the program ended, or hangs
        asked: Asked = json.loads(first)
        program = _Program(held, asked["profile"])
        with program.heard(lines):
            chats = Chats(site.root / "profiles" / asked["profile"] / "chat.sqlite3")
            WORK[asked["do"]](site.chat, program, chats, asked)
            program.say("end")


def _job(program: _Program, chats: Chats, asked: Asked) -> tuple[_Job, _Request]:
    """Return a request of the program's as `ChatService` has its own."""
    meta, ticket = asked["meta"], program.ticket
    ticket.request, ticket.chat = meta["request"], meta["chat"]
    ticket.command = asked["do"] == "command"
    ticket.resume_file = (
        Path(asked["file"]) if asked["file"] else None
    )  # beside it are its pictures
    request = _Request(
        chats,
        meta["chat"] if asked["known"] else None,
        asked["words"],
        resume=run_meta.Resume.from_meta(meta) if asked["goes_on"] else None,
        clip=asked["clip"],
        images=tuple(meta["images"]),
        speak=asked["speak"],
        opus=asked["opus"],
    )
    return _Job(_Run(program, asked), ticket, meta), request


def _reply(service: ChatService, program: _Program, chats: Chats, asked: Asked) -> None:
    job, request = _job(program, chats, asked)
    run, meta, stop = job.run, job.meta, job.ticket.stop
    speaking: threading.Thread | None = None
    before = service.last_timings(run.profile)

    def stopped() -> None:
        """Keep a message that is stopped as it waits for cut work, like one in the line."""
        if job.ticket.asked and not job.ticket.cut:
            replaced = job.ticket.replaced
            job.ticket.kept = keep_waiting(chats, run, meta, request.resume, replaced=replaced)

    with run_labels(run, str(meta["session"])):
        with end_told(run, job.ticket), service.lent(job.ticket, job, ENDS_WITHIN_S, stopped):
            speaking = service.reply(
                chats,
                request.key,
                request.words,
                stop.is_set,
                run.emit,
                waited=asked["waited_s"],
                clip=request.clip,
                web_owner=meta["web_owner"] is True,
                images=request.images,
                speak=request.speak,
                opus=request.opus,
                effort=str(meta["effort"]),
                new_key=run.chat,
                session_id=str(meta["session"]),
                sent_ms=asked["meta"]["sent_ms"],
                resume=request.resume,
                checkpoint=program.checkpoint,
            )
        last = service.last_timings(run.profile)  # an earlier message's, if this one kept none
        program.say("over", timings=None if last is before else last, failed=run.failure)
        if speaking is not None:
            speaking.join()
    stratalog.move_when_full()


def _command(service: ChatService, program: _Program, chats: Chats, asked: Asked) -> None:
    job, request = _job(program, chats, asked)
    with run_labels(job.run, str(job.meta["session"])):
        with end_told(job.run, job.ticket), service.lent(job.ticket, job, ENDS_WITHIN_S):
            compact_run(service, job, request, job.ticket.stop.is_set)
        program.say("over", timings=None, failed=job.run.failure)


def _compact(service: ChatService, program: _Program, chats: Chats, asked: Asked) -> None:
    ticket = program.ticket
    try:
        with service.lent(ticket, None, ENDS_WITHIN_S):
            stopped = ticket.stop.is_set
            body, status = compact_held(service, chats, asked["chat"], asked["focus"], stopped)
    except ChatStoppedError:
        body, status = CANCELLED
    except ChatBusyError:
        body, status = {"error": BUSY}, HTTPStatus.CONFLICT
    program.say("answer", value={"status": status, "body": body})


def _title(service: ChatService, program: _Program, chats: Chats, asked: Asked) -> None:
    """Name a chat, and answer whether that is over: False when someone needed the model."""
    key, until, stop = asked["chat"], asked["until"], program.ticket.stop

    def gives_way() -> bool:
        return stop.is_set() or time.time_ns() >= until

    title = None
    with title_labels(asked["request"], asked["profile"]):
        try:
            if asked["infers"] and chats.wants_title(key, until):
                title = infer_title(service.model, asked["words"], asked["reply"], gives_way)
        except ModelCancelledError:
            program.say("answer", value=False)
            return
        except ModelError, sqlite3.Error, OSError:
            pass
        with contextlib.suppress(sqlite3.Error, OSError):
            chats.finish_title(key, until, title, cancelled=lambda: program.ticket.signed_out)
    program.say("answer", value=True)


def _keep(service: ChatService, program: _Program, chats: Chats, asked: Asked) -> None:
    """Save a message that was stopped in the line, and answer whether there was a reason to."""
    job, request = _job(program, chats, asked)
    kept = False
    # The next program that asks what is left of the message waits until it is saved.
    with (
        contextlib.suppress(ChatStoppedError, ChatBusyError),
        service.lent(job.ticket, None, ENDS_WITHIN_S),
    ):
        kept = keep_waiting(chats, job.run, job.meta, request.resume, replaced=asked["replaced"])
    program.say("answer", value=kept)


def _recover(service: ChatService, program: _Program, chats: Chats, asked: Asked) -> None:
    """Answer with what a restart left of a request, once the work for it before that has ended.

    That is what to go on with, the chat that has its reply already, or null for nothing.
    """
    with (
        contextlib.suppress(ChatStoppedError),  # the program is gone
        service.lent(program.ticket, None, math.inf),
    ):
        program.say("answer", value=run_meta.cut_meta(Path(asked["file"]), chats))


WORK: Final[dict[str, Callable[[ChatService, _Program, Chats, Asked], None]]] = {
    "reply": _reply,
    "command": _command,
    "compact": _compact,
    "title": _title,
    "keep": _keep,
    "recover": _recover,
}
