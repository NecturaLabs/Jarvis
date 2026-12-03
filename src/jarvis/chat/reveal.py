"""How much of a reply being written the chat shows, frame by frame (`chat.reply_text`).

Animated, the words appear a few characters a frame, at least at reading speed and faster
when the model gets ahead, so the window is never more than a short buffer behind it. Instant,
each piece shows whole at the next frame. Frames run only while something is left to show.
"""

import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

FRAME_S = 0.04  # a frame every 40 ms while words are left to show: Textual keeps up at that rate
CHARS_PER_S = 150.0  # the least it types: steady reading speed
CATCH_UP_S = 0.3  # what is left to show goes in about this long: the window keeps up
MAX_BEHIND = 240  # the most characters it is ever behind what the model wrote


class Reveal:
    """The reply as far as it is written (`target`) and as far as it is shown (`shown`)."""

    def __init__(self, clock: Callable[[], float], *, animated: bool = True) -> None:
        """Time the frames by `clock`; `animated` types the words out, else shows them at once."""
        super().__init__()
        self.animated = animated
        self._clock = clock
        self.target: str = ""
        self.shown: str = ""
        self._last: float | None = None  # when the last frame was drawn, while typing

    @property
    def pending(self) -> bool:
        """Whether words are left to show: frames run only then."""
        return self.shown != self.target

    def take(self, text: str) -> None:
        """Take the reply as far as it is written now.

        An older, shorter copy of the same words (a checked sentence after the live words)
        changes nothing. Other words start again from what they share with those shown.
        """
        if text and self.target.startswith(text):
            return
        self.target = text
        if not text.startswith(self.shown):
            shared = 0
            for old, new in zip(self.shown, text, strict=False):
                if old != new:
                    break
                shared += 1
            self.shown = text[:shared]

    def frame(self) -> str:
        """Return what to show now, moved on by the time since the last frame."""
        now = self._clock()
        if not self.animated:
            self.shown = self.target
        else:
            elapsed = (
                FRAME_S if self._last is None else min(max(0.0, now - self._last), FRAME_S * 2)
            )
            left = len(self.target) - len(self.shown)
            step = max(1, math.ceil(max(CHARS_PER_S, left / CATCH_UP_S) * elapsed))
            end = max(len(self.shown) + step, len(self.target) - MAX_BEHIND)
            self.shown = self.target[: min(end, len(self.target))]
        self._last = now if self.pending else None  # caught up: the next words start afresh
        return self.shown

    def flush(self) -> str:
        """Show everything written at once: the reply is whole."""
        self.shown = self.target
        self._last = None
        return self.shown

    def clear(self) -> None:
        """Forget the words: they were not the reply."""
        self.target = ""
        self.shown = ""
        self._last = None
