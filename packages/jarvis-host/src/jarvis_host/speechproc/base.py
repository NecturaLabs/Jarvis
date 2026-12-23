"""What the web server asks of speech, whether it is made in place or by the speech process.

Sound is 16-bit mono PCM as plain bytes, so nothing here, or in who uses it, needs NumPy.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Sequence
    from contextlib import AbstractContextManager

type State = Literal["available", "unavailable"]
# Who asks: the voice service's own speech goes first (`turns.Turns`).
type Lane = Literal["voice", "web", "tool"]


class NothingSpokenError(ValueError):
    """The voice made no sound for the text."""


@dataclass(frozen=True, slots=True)
class Heard:
    """What more sound brought to a dictation."""

    words: str = ""  # all that is heard so far, when a pass was made
    ended: bool = False  # the request is over: its speaker has stopped


class Listening(Protocol):
    """One dictation: sound in, words out."""

    @property
    def seconds(self) -> float:
        """How much sound was taken."""
        ...

    def add(self, pcm: bytes) -> None:
        """Take more sound, at 16 kHz."""
        ...

    def hear(self) -> Heard:
        """Listen to what was added, if it is time to."""
        ...

    def finish(self) -> str:
        """Return the words of the whole recording, "" when a request was none."""
        ...

    def recording(self) -> bytes:
        """Return all the sound that was taken."""
        ...


class WakeEar(Protocol):
    """One connection's wake word detector."""

    def heard(self, frames: bytes) -> int | None:
        """Return the number of the first whole frame a wake word ended in, or None."""
        ...

    def phrase(self) -> str:
        """Return the wake word that was heard last."""
        ...


class Engine(Protocol):
    """Speech to words and words to speech for the web server."""

    def keep(self, voices: Sequence[str]) -> threading.Thread:
        """Have `voices` loaded, on a thread of its own, and ready again after a restart."""
        ...

    def ready(self) -> bool:
        """Whether it can be asked now."""
        ...

    def speak(
        self,
        text: str,
        voice: str,
        *,
        fallback: str = "",
        stopped: Callable[[], bool] | None = None,
    ) -> tuple[bytes, int]:
        """Return `text` spoken and its sample rate."""
        ...

    def hear(self, pcm: bytes) -> str:
        """Return the words of a recording at 16 kHz."""
        ...

    def hear_video(self, pcm: bytes, timeout_s: float) -> str:
        """Return the words of a piece of a video's sound, in any language."""
        ...

    def dictation(
        self, *, request: bool, stopped: Callable[[], bool] | None = None
    ) -> AbstractContextManager[Listening]:
        """Listen while something is said; a `request` ends by itself after a pause.

        Once `stopped()` is true, nothing of it is transcribed that still waits for its turn.
        """
        ...

    def wake(self) -> AbstractContextManager[WakeEar]:
        """Listen for the wake words."""
        ...

    def hearing(self) -> State:
        """Whether speech becomes text now: "available" or "unavailable"."""
        ...
