"""One terminal's pending messages. Only the active agent can take a steer."""

from __future__ import annotations

import threading
from collections import deque
from typing import TYPE_CHECKING

from prompt_toolkit.filters import Condition

from jarvis.tui.viewport import fit

if TYPE_CHECKING:
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent


class FollowUps:
    """Keep next-turn messages separate from instructions for the current turn."""

    def __init__(self) -> None:
        """Keep queue state in memory for this session."""
        self.queued: deque[str] = deque()
        self.pending: list[str] = []
        self.accepted: list[str] = []
        self.lock = threading.Lock()

    def steering(self) -> bool:
        """Whether the agent has new instructions waiting."""
        with self.lock:
            return bool(self.pending)

    def take(self) -> list[str]:
        """Transfer pending instructions to the agent exactly once."""
        with self.lock:
            taken, self.pending = self.pending, []
            self.accepted.extend(taken)
            return taken

    def finish(self) -> list[str]:
        """Run any unused steers first on the next turn."""
        with self.lock:
            self.queued.extendleft(reversed(self.pending))
            self.pending.clear()
            shown, self.accepted = self.accepted, []
            return shown

    def label(self, draft: str, width: int) -> str:
        """Show the head of the queue without exposing command text as a pending action."""
        with self.lock:
            if self.pending:
                text = "Steering · " + self.pending[-1]
            elif self.queued:
                text = f"Queued {len(self.queued)} · " + self.queued[0]
            elif draft.lstrip().startswith(("!", "/")):
                text = "Command draft · send when idle"
            elif draft:
                text = "ENTER queue · CTRL+S steer"
            else:
                text = ""
        return fit(text, width)

    def bind(self, keys: KeyBindings, buffer: Buffer) -> None:
        """Accept only chat messages. Shell and slash commands stay editable."""

        @keys.add("enter")
        @keys.add("c-s")
        def send(event: KeyPressEvent) -> None:
            text = buffer.text.strip()
            if not text or text.startswith(("/", "!")):
                return
            with self.lock:
                target = self.pending if event.data == "\x13" else self.queued
                target.append(text)
            buffer.reset()

        @keys.add("up", filter=Condition(lambda: not buffer.text))
        def undo(_event: KeyPressEvent) -> None:
            with self.lock:
                if self.pending or self.queued:
                    buffer.insert_text((self.pending or self.queued).pop())
