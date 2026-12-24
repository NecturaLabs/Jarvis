"""A request in the line of `jarvis-web`, for the work that this process does of it."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.usage import Spent

if TYPE_CHECKING:
    import threading
    from pathlib import Path

    from jarvis_host.webchat.turns import Keeper


@dataclass(slots=True, eq=False)
class Ticket:
    """One request: who asked it, how it is stopped, and what became of it."""

    profile: str
    request: str
    stop: threading.Event
    keeper: Keeper  # the program, where the line is
    steering: Steering = field(default_factory=Steering)
    cut: bool = False  # the service is restarting: its run is kept to resume
    resume_file: Path | None = None
    asked: bool = False  # the person stopped it, not a sign-out or a revoked profile
    replaced: bool = False  # and sent another message in its place: its words stay in the chat
    kept: bool = False  # it was stopped in the line, and the chat keeps it
    signed_out: bool = False  # its session signed out: nothing of it is kept for later
    timings: dict[str, float] | None = None  # how long the parts of its answer took
    spent: Spent = field(default_factory=Spent)  # the tokens it used, finished or not
    written: int = 0  # the bytes by which its account's workspace grew
