"""A request in the line of `ChatService`, and how its worker asks for its turns there."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from jarvis_host.webchat import run_meta
from jarvis_host.webchat.runs import ProfileLease
from jarvis_host.webchat.steering import Steering

if TYPE_CHECKING:
    import threading
    from pathlib import Path

    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.turns import Keeper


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
