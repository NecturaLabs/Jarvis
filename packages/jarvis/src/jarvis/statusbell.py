"""The status bell: rung whenever what `jarvisctl status` says may have changed.

The voice loop rings it as it moves from one state to the next, the control commands after a pause
or a resume, and the model client when a load starts or ends and after an unload. A client that
follows the status over the control socket (`subscribe` with `"status": true`, see `control`)
listens for it, so the state reaches the Omarchy bar as it changes without anything asking the
model server on a short timer.

To say the status may have changed, call `ring()` from the voice service's process. It never
blocks on a listener and never raises.
"""

import contextlib
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


class Bell:
    """The listeners to tell when the status may have changed."""

    def __init__(self) -> None:
        """Start with nobody listening."""
        super().__init__()
        self._lock = threading.Lock()
        self._listeners: list[Callable[[], None]] = []

    def ring(self) -> None:
        """Call every listener; one that raises is skipped."""
        with self._lock:
            listeners = tuple(self._listeners)
        for listener in listeners:
            with contextlib.suppress(Exception):
                listener()

    @contextlib.contextmanager
    def listen(self, listener: Callable[[], None]) -> Generator[None]:
        """Call `listener` on each ring until the `with` ends; it must return at once."""
        with self._lock:
            self._listeners.append(listener)
        try:
            yield
        finally:
            with self._lock, contextlib.suppress(ValueError):
                self._listeners.remove(listener)

    def listeners(self) -> int:
        """Return how many listeners there are."""
        with self._lock:
            return len(self._listeners)


BELL = Bell()  # this process's own; the voice service's is the one the control socket follows


def ring() -> None:
    """Say the status may have changed (a state, a pause, a model load). Never raises."""
    with contextlib.suppress(Exception):
        BELL.ring()
