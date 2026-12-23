"""Whose speech is made next: the voice service's own at once, everyone else's a piece at a time."""

import collections
import contextlib
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

POLL_S = 0.25  # how often a request that waits its turn looks whether it was stopped


class StoppedError(RuntimeError):
    """The request was stopped before its speech was made."""


class Turns:
    """Orders the pieces of speech being made.

    What the voice service says never waits: it is made beside the one piece another request may
    be at, as when each process had its own models. No other piece begins until it is done. The
    others take turns, one piece each, in the order they asked.
    """

    def __init__(self) -> None:
        """Start with nobody speaking."""
        super().__init__()
        self._changed = threading.Condition()
        self._first = 0  # requests of the voice service being made
        self._line: collections.deque[object] = collections.deque()
        self._busy = False

    @contextlib.contextmanager
    def first(self) -> Generator[None]:
        """Make the voice service's own speech."""
        with self._changed:
            self._first += 1
        try:
            yield
        finally:
            with self._changed:
                self._first -= 1
                self._changed.notify_all()

    @contextlib.contextmanager
    def one(self, stopped: Callable[[], bool]) -> Generator[Turn]:
        """Make other speech; the block calls the turn's `next_piece` before each piece.

        That call waits for the piece's turn and raises `StoppedError` once `stopped()` is true.
        `end` gives the turn to the next one before then, once the piece is made.
        """
        turn = Turn(self, stopped)
        try:
            yield turn
        finally:
            turn.end()

    def take(self, mine: object, stopped: Callable[[], bool]) -> None:
        """Wait until it is `mine`'s turn.

        Raises:
            StoppedError: `stopped()` turned true first.
        """
        with self._changed:
            self._line.append(mine)
            try:
                while self._busy or self._first or self._line[0] is not mine:
                    if stopped():
                        raise StoppedError
                    self._changed.wait(POLL_S)
                self._busy = True
            finally:
                self._line.remove(mine)
                self._changed.notify_all()

    def give(self) -> None:
        """End the turn `take` gave."""
        with self._changed:
            self._busy = False
            self._changed.notify_all()


class Turn:
    """The turns of one request."""

    def __init__(self, turns: Turns, stopped: Callable[[], bool]) -> None:
        """Take them of `turns` until `stopped()`."""
        super().__init__()
        self._turns = turns
        self._stopped = stopped
        self._mine = False

    def next_piece(self) -> None:
        """Wait for the next piece's turn.

        Raises:
            StoppedError: the request was stopped first.
        """
        self.end()
        if self._stopped():
            raise StoppedError
        self._turns.take(self, self._stopped)
        self._mine = True

    def end(self) -> None:
        """Let others go on, if it is this one's turn."""
        if self._mine:
            self._mine = False
            self._turns.give()
