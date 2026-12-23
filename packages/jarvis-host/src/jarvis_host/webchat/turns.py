"""The model's turns, as a worker asks for them one model call at a time.

One model serves every profile, so a long run must not hold it from its first call to its last:
the worker asks (`{"turn": "want"}`), the server grants turns first come, first served across
all profiles (`{"turn": "go"}` on the worker's input) and the worker gives it back with
`{"turn": "done"}`. `TurnRelay` is the sandbox's side of that: it takes the worker's lines, polls
the service (`Turns`) for the grant and writes it, and tells the page when a running request
waits long for its turn (`model_wait`).
"""

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from jarvis.model import ModelError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

WAIT_TOLD_S = 2.0  # a running request waits this long for a turn before the page is told
HOLD_MAX_S = 1800.0  # one model call may hold the turn this long; a worker past it is ended
GO = b'{"turn": "go"}\n'


class Turns(Protocol):
    """What a request's worker may ask of the model line: one turn per model call."""

    def want(self) -> None:
        """Join the line for a turn (a request that holds its first one takes it at once)."""
        ...

    def poll(self) -> bool:
        """Return whether the turn asked for is now granted (once per grant)."""
        ...

    def ahead(self) -> int:
        """Return how many requests are ahead of this one for a turn."""
        ...

    def done(self) -> None:
        """Give the turn back."""
        ...

    def close(self) -> None:
        """Leave the line and give back whatever turn is held (the worker ended)."""
        ...


class Keeper(Turns, Protocol):
    """The Rust program, for a request that it keeps in its line (`turn_worker.py`)."""

    def follow(self, asked: dict[str, object], server: dict[str, object]) -> Iterator[Any]:
        """Have it do the engine's part of a reply, and yield what it says until the last line."""
        ...

    def say(self, what: str, /, **values: object) -> None:
        """Send it one line."""
        ...

    def ending(self) -> None:
        """Say that the reply is done: the profile's next request may follow at once."""
        ...

    def title(self, key: str, until: int, words: str, reply: str) -> None:
        """Ask for a name for this new chat once nobody needs the model."""
        ...


class TurnHeldTooLongError(ModelError):
    """A worker held the model's turn for longer than one model call may take."""


@dataclass(slots=True)
class TurnRelay:
    """Answer one worker's turn lines: ask the service, grant on its word, tell the page.

    `write` puts a line on the worker's input; `waiting` hears how many requests are ahead when a
    request waits for a turn longer than `WAIT_TOLD_S`, and None when it stops waiting.
    """

    turns: Turns | None
    write: Callable[[bytes], None]
    waiting: Callable[[int | None], None] | None = None
    clock: Callable[[], float] = time.monotonic
    asked_at: float | None = None
    held_at: float | None = None
    told: int | None = None  # the `ahead` the page was last told, while it waits
    waited_s: float = 0.0  # time spent waiting for turns: the request's clock does not count it

    def want(self) -> None:
        """The worker wants a turn."""
        if self.asked_at is not None or self.held_at is not None:
            return  # one ask at a time; a worker that asks again is not given a second turn
        if self.turns is None:
            self.held_at = self.clock()
            self.write(GO)
            return
        self.asked_at = self.clock()
        self.turns.want()
        self.tick()

    def done(self) -> None:
        """The worker's model call is over."""
        self.held_at = None
        if self.turns is not None:
            self.turns.done()

    def tick(self) -> None:
        """Grant the turn when it is free; tell the page when the wait is long.

        Raises:
            TurnHeldTooLongError: the worker has held the turn for `HOLD_MAX_S`.
        """
        now = self.clock()
        if self.held_at is not None and now - self.held_at > HOLD_MAX_S:
            raise TurnHeldTooLongError
        if self.asked_at is None or self.turns is None:
            return
        if self.turns.poll():
            self.waited_s += now - self.asked_at
            self.asked_at = None
            self.held_at = now
            if self.told is not None and self.waiting is not None:
                self.waiting(None)
            self.told = None
            self.write(GO)
            return
        if now - self.asked_at >= WAIT_TOLD_S and self.waiting is not None:
            ahead = self.turns.ahead()
            if ahead != self.told:
                self.told = ahead
                self.waiting(ahead)

    @property
    def asking(self) -> bool:
        """Whether a turn is asked for and not yet granted (the reader looks sooner)."""
        return self.asked_at is not None

    def close(self) -> None:
        """The worker ended: give back what it held and leave the line."""
        self.asked_at = None
        self.held_at = None
        if self.turns is not None:
            self.turns.close()
