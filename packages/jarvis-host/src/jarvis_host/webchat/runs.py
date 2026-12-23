"""A request as a job the server owns: its events in order, kept for a page to follow.

A run belongs to one profile and one chat. Every event it makes gets a `seq` (from 1, in order);
the latest events are kept in memory (bounded by bytes) and every one is also appended to a file
in the service's own `runs/` folder, outside the profile's mount, so a page that left (a tab
closed, a phone asleep) can follow it again from where it stopped, and a restarted service finds
what a run had done. Closing a page's stream does not end the run; only its owner does.
"""

import json
import os
import queue
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, BinaryIO, Self

from jarvis import contract
from jarvis.agent.constants import MAINTENANCE
from jarvis.posixutil import O_DIRECTORY, O_NOFOLLOW, flock_exclusive
from jarvis_host.webchat.wire import clean_todos

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator
    from pathlib import Path

    from jarvis_host.webchat.steering import Steering
    from jarvis_host.webchat.web_state import WebTurn

_LIMITS = contract.LIMITS["run"]
MEMORY_BYTES: int = _LIMITS["memory_bytes"]  # the newest events kept in memory
FILE_BYTES: int = _LIMITS["file_bytes"]  # a run's file; past it only the events that matter go in
# what those may add, so a worker that spams them is bounded
ESSENTIAL_BYTES: int = _LIMITS["essential_bytes"]
SUBSCRIBER_BYTES: int = _LIMITS["page_bytes"]  # what a page may lag behind before it is let go
TERMINAL = frozenset(contract.CHOICES["run_end"])
LIVE_ONLY = frozenset(contract.CHOICES["run_live"])  # not numbered, not kept: heard now or never
ESSENTIAL = frozenset({*TERMINAL, *contract.CHOICES["run_essential"]})
PING_S = 5.0
BUSY_ELSEWHERE = "Jarvis is working in another chat. Your message will send when it finishes."
NO_RUN: str = contract.TEXTS["run"]["none"]
RESTARTING = "Jarvis is restarting. Try again in a moment."


class ProfileLease:
    """Hold the profile's run directory until the worker has committed or suspended."""

    def __init__(self) -> None:
        """Start without a reservation."""
        self.fd: int | None = None

    def acquire(self, folder: Path) -> None:
        """Take the lease without waiting for another service.

        Raises:
            OSError: The folder is unavailable or another service holds it.
        """
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.fd = os.open(folder, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        try:
            flock_exclusive(self.fd, nonblocking=True)
        except OSError:
            self.release()
            raise

    def release(self) -> None:
        """Give the profile back once, including on failed startup."""
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def runs_folder(root: Path) -> Path:
    """Return where a profile's runs are kept: beside `profiles/`, outside the profile's mount.

    `root` is the profile's folder, `<state>/profiles/<profile>`.
    """
    return root.parent.parent / "runs" / root.name


def state_folder(root: Path) -> Path:
    """Return a web profile's Jarvis state folder, as its sandboxed agent sees it."""
    return root / "state" / "jarvis"


def transcript_folder(root: Path) -> Path:
    """Return where a web profile's session transcripts are kept, the desktop's layout."""
    return state_folder(root) / "transcripts"


def reference(request: str) -> str:
    """Return the start of a request's ID: what a page shows beside an error, to find its logs."""
    return request[:8]


@dataclass(slots=True)
class Subscription:
    """One page's view of a run: what it missed, then each event as it is made."""

    run: Run
    after: int
    high: int  # the run's last seq when this page joined: older events come from the backlog
    lines: queue.SimpleQueue[bytes | None] = field(default_factory=queue.SimpleQueue[bytes | None])
    queued: int = 0
    dropped: bool = False

    def stream(self, ping_s: float = PING_S) -> Generator[bytes | None]:
        """Yield each event line, the backlog first; None whenever `ping_s` passes quietly.

        Ends when the run has closed and every line was given, or when this page lagged too far
        behind (it follows again from the last `seq` it read).
        """
        try:
            yield from self.run.backlog(self.after, self.high)
            yield from self.live(ping_s)
        finally:
            self.run.unsubscribe(self)

    def live(self, ping_s: float) -> Generator[bytes | None]:
        """Yield each event made since this page joined; None whenever `ping_s` passes quietly."""
        while True:
            try:
                line = self.lines.get(timeout=ping_s)
            except queue.Empty:
                yield None
                continue
            if line is None:
                return
            self.queued -= len(line)
            yield line


class Run:
    """One request's events, numbered, kept in memory and in a file, for any page to follow."""

    def __init__(  # ruff: ignore[too-many-parameters] - what names a run and where its file is
        self,
        profile: str,
        chat: str,
        request: str,
        *,
        title: str = "",
        words: str = "",
        started_at: float | None = None,
        file: Path | None = None,
    ) -> None:
        """Start an empty run (`restore` reads one back from its file)."""
        self.profile = profile
        self.chat = chat
        self.request = request
        self.title = title
        self.words = words  # what the request said, for a page that did not send it
        self.started_at = time.time() if started_at is None else started_at
        self.file = file
        self.inbox: Steering | None = None
        self.issuer = ""  # browser session digest, never part of replay or a public event
        self.seq = 0
        self._reserved = 0
        self.failure = ""  # what kind of error ended it, for the log
        self.finished = False  # a terminal event was made: the request is over
        self.closed = False  # nothing more will come (its reply may still be spoken after `done`)
        self.outcome = ""  # the terminal event it made: "done", "stopped" or "error"
        self._lock = threading.Lock()
        self._events: deque[tuple[int, bytes]] = deque()
        self._memory = 0
        self._written = file.stat().st_size if file is not None and file.exists() else 0
        self._subscribers: list[Subscription] = []
        self._relay: Subscription | None = None  # the one of the Rust program
        self._handle: BinaryIO | None = None
        self._cut = False

    @classmethod
    def restore(  # ruff: ignore[too-many-parameters] - what names a run and where its file is
        cls,
        file: Path,
        profile: str,
        chat: str,
        request: str,
        *,
        title: str = "",
        words: str = "",
        started_at: float | None = None,
    ) -> Self:
        """Read an interrupted run's event file back: its last seq and the newest events."""
        run = cls(
            profile, chat, request, title=title, words=words, started_at=started_at, file=file
        )
        if file.is_file():
            with os.fdopen(os.open(file, os.O_RDWR | O_NOFOLLOW), "rb+") as log:
                while raw := log.readline():
                    if not raw.endswith(b"\n"):
                        run._written = log.truncate(log.tell() - len(raw))
                        break
        with suppress(OSError, ValueError):
            run.seq = max(0, int(file.with_suffix(".cursor").read_text(encoding="ascii")))
        for seq, line in _file_events(file):
            run.seq = max(run.seq, seq)
            run._keep(seq, line)
        return run

    def emit(self, kind: str, /, **values: object) -> None:
        """Make the next event: number it, keep it, and hand it to every page following.

        An `audio` event is heard now or never: it keeps its own `seq` (the piece's place in the
        reply) and is not kept. Nothing is made once the run was cut (`suspend`) or closed.
        """
        if kind == "error":
            values.setdefault("reference", reference(self.request))
        kind, values = self.noted(kind, values)
        with self._lock:
            if self.closed or self._cut:
                return
            if kind in LIVE_ONLY:
                line = event_line({"type": kind, **values})
            else:
                if kind == "started" and isinstance(values.get("title"), str):
                    self.title = str(values["title"])
                self.seq += 1
                line = event_line({"type": kind, "seq": self.seq, **values})
                self._keep(self.seq, line)
                self._persist(line, kind)
                if kind in TERMINAL and not self.finished:
                    self.finished = True
                    self.outcome = kind
            for sub in self._subscribers:
                self._offer(sub, line)

    def noted(self, kind: str, values: dict[str, object]) -> tuple[str, dict[str, object]]:
        """Return an event as it may be kept, and note when it says that no model answered."""
        said = str(values.get("text", "")).split("\n\n") if kind == "done" else []
        if any(part.endswith(MAINTENANCE) for part in said):  # notes may stand around it
            self.failure = "ModelError"  # no model answered: the reply only says so
        if _provisional(kind, values.get("accepted")):
            # Keep the event number, but no payload can be replayed as prose.
            return "progress", {"phase": "generating"}
        return kind, values

    @staticmethod
    def _offer(sub: Subscription, line: bytes) -> None:
        if sub.dropped:
            return
        if sub.queued + len(line) > SUBSCRIBER_BYTES:
            sub.dropped = True
            sub.lines.put(None)
            return
        sub.queued += len(line)
        sub.lines.put(line)

    def _keep(self, seq: int, line: bytes) -> None:
        self._events.append((seq, line))
        self._memory += len(line)
        while self._memory > MEMORY_BYTES and len(self._events) > 1:
            self._memory -= len(self._events.popleft()[1])

    def _persist(self, line: bytes, kind: str) -> None:
        room = FILE_BYTES + (ESSENTIAL_BYTES if kind in ESSENTIAL else 0)
        if self.file is None:
            return
        if self._written + len(line) > room and kind not in TERMINAL:
            # A bounded journal may omit payloads but must never reuse their sequence numbers.
            if self.seq > self._reserved:
                # Reserve a range before delivery so even an abrupt crash cannot reuse a number.
                with suppress(OSError):
                    end = self.seq + 255
                    write_private(self.file.with_suffix(".cursor"), str(end).encode())
                    self._reserved = end
            return
        try:
            if self._handle is None:
                self.file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                self._handle = self.file.open("ab")
            self._handle.write(line)
            self._handle.flush()
        except OSError:
            return
        self._written += len(line)

    def subscribe(self, after: int | None = 0) -> Subscription:
        """Follow this run from the event after `after`, None for the oldest one in memory."""
        with self._lock:
            if after is None:
                after = self._events[0][0] - 1 if self._events else self.seq
            sub = Subscription(self, max(after, 0), self.seq)
            if self.closed:
                sub.lines.put(None)
            else:
                self._subscribers.append(sub)
            return sub

    def relay(self) -> Subscription:
        """Follow this run for the Rust program, which does so once: a new one ends the one before.

        The program may leave and come back at any moment, and a thread waits in each.
        """
        sub = self.subscribe(None)
        with self._lock:
            before, self._relay = self._relay, sub
        if before is not None:
            before.dropped = True
            before.lines.put(None)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        """Stop sending a page events (its stream ended)."""
        with self._lock, suppress(ValueError):
            self._subscribers.remove(sub)

    def backlog(self, after: int, upto: int) -> Iterator[bytes]:
        """Yield the event lines with `after < seq <= upto`, from memory or else from the file."""
        if after >= upto:
            return
        with self._lock:
            first = self._events[0][0] if self._events else upto + 1
            memory = [(seq, line) for seq, line in self._events if after < seq <= upto]
        sent = after
        if first > after + 1 and self.file is not None:  # the older ones are only in the file
            for seq, line in _file_events(self.file):
                if seq >= first or seq > upto:
                    break
                if seq > sent:
                    sent = seq
                    yield line
        for seq, line in memory:
            if seq > sent:
                sent = seq
                yield line

    def restore_turn(self, turn: WebTurn) -> None:
        """Carry the steps and the todo list into a restarted worker's eventual reply."""
        for line in self.backlog(0, self.seq):
            event = json.loads(line)
            if event.get("type") in {"step", "compacted", "resumed"}:
                turn.steps.observe(event)
            elif event.get("type") == "todos":
                turn.todos = clean_todos(event.get("todos"))

    def close(self) -> None:
        """No more events: every page's stream ends once it has read what was made."""
        with self._lock:
            if self.closed:
                return
            self.closed = True
            subscribers, self._subscribers = self._subscribers, []
            handle, self._handle = self._handle, None
            for sub in subscribers:
                sub.lines.put(None)
        if handle is not None:
            with suppress(OSError):
                handle.close()

    def suspend(self) -> None:
        """The service is restarting: make no more events and let every stream end.

        The run's file and checkpoint stay, so the next start resumes it.
        """
        with self._lock:
            self._cut = True
            if self.file and self._reserved:
                with suppress(OSError):
                    write_private(self.file.with_suffix(".cursor"), str(self.seq).encode())
        self.close()

    @property
    def cut(self) -> bool:
        """Whether the run was cut by a restart rather than ended."""
        return self._cut

    def steers(self) -> list[dict[str, str]]:
        """Return pending directions only for this request."""
        return self.inbox.waiting() if self.inbox else []

    def info(self, *, chat: bool = True) -> dict[str, object]:
        """Say what this run is, for a page that was closed to follow it again."""
        info: dict[str, object] = {
            "started_at": self.started_at,
            "seq": self.seq,
            "request": self.request,
            "message": self.words,
        }
        if chat:
            info.update(chat=self.chat, title=self.title)
        return info

    def going(self) -> bool:
        """Whether the request is still being worked on."""
        return not self.finished and not self.closed

    def remove(self) -> None:
        """Forget the run's file: its request ended and its turn is saved."""
        self.close()
        if self.file is not None:
            with suppress(OSError):
                self.file.unlink()
            self.file.with_suffix(".cursor").unlink(missing_ok=True)


def event_line(payload: dict[str, object]) -> bytes:
    """Write one event as a page reads it (`contracts/messages.json`)."""
    return json.dumps(payload, ensure_ascii=False).encode() + b"\n"


def _provisional(kind: object, accepted: object) -> bool:
    return kind == "draft" or (kind == "text" and accepted is not True)


def _file_events(file: Path) -> Iterator[tuple[int, bytes]]:
    """Yield `(seq, line)` for each numbered event in a run's file, skipping damaged lines."""
    try:
        handle = file.open("rb")
    except OSError:
        return
    with handle:
        for raw in handle:
            if not raw.endswith(b"\n"):
                return  # cut mid-write by a crash
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            seq = event.get("seq") if isinstance(event, dict) else None
            if type(seq) is int and seq > 0:
                if _provisional(event.get("type"), event.get("accepted")):
                    # Older journals contain replaceable text. Keep the sequence
                    # cursor even when no words are safe to replay.
                    yield seq, event_line({"type": "progress", "phase": "generating", "seq": seq})
                else:
                    yield seq, raw


def write_private(path: Path, data: bytes) -> None:
    """Write `data` to `path` whole or not at all, readable only by the service."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        tmp.replace(path)
    finally:
        with suppress(OSError):
            tmp.unlink()
