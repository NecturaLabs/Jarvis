"""The model's turns, as a worker asks for them one model call at a time.

One model serves every profile, so a long run must not hold it from its first call to its last:
turns go first come, first served across all profiles, one for each call.
"""

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Iterator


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
