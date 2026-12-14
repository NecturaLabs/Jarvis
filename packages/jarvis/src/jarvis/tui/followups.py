"""One terminal's pending messages. Only the active agent can take a steer."""

from __future__ import annotations

import string
import threading
from collections import deque
from typing import TYPE_CHECKING

from prompt_toolkit.filters import Condition
from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.keys import Keys

from jarvis.tui.viewport import fit

if TYPE_CHECKING:
    from collections.abc import Callable

    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

    from jarvis.tui.footer import StatusInfo


# Match prompt_toolkit's existing xterm mapping for Kitty's Ctrl+Enter.
_SEND_NOW = ("\x1b[13;5u", "\x1b[27;5;13~")
ANSI_SEQUENCES.setdefault(_SEND_NOW[0], Keys.ControlM)
ANSI_SEQUENCES.setdefault("\x1b[27u", Keys.Escape)
for letter in string.ascii_lowercase:
    ANSI_SEQUENCES.setdefault(f"\x1b[{ord(letter)};5u", Keys(f"c-{letter}"))


class FollowUps:
    """Keep next-turn messages separate from instructions for the current turn."""

    def __init__(self, status: StatusInfo | None = None) -> None:
        """Keep queue state in memory for this session."""
        self.status = status
        self.queued: deque[str] = deque()
        self.pending: list[str] = []
        self.accepted: list[str] = []
        self.lock = threading.Lock()

    @property
    def mode(self) -> str:
        """Read the current choice on every turn so changes take effect immediately."""
        return self.status.while_working if self.status else "steer"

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
            if self.status and self.status.media.selected(draft):
                text = "Attachment draft · send when idle"
            elif self.pending:
                text = "Steering · " + self.pending[-1]
            elif self.queued:
                text = f"Queued {len(self.queued)} · " + self.queued[0]
            elif draft.lstrip().startswith(("!", "/")):
                text = "Command draft · send when idle"
            elif draft:
                other = "CTRL+Q queue" if self.mode == "steer" else "CTRL+S steer"
                text = f"ENTER {self.mode} · CTRL+ENTER send now"
                if len(text) + len(other) + 3 <= width:
                    text += f" · {other}"
            else:
                text = ""
        return fit(text, width)

    def _chat(self, text: str) -> bool:
        return bool(
            text
            and not text.startswith(("/", "!"))
            and not (self.status and self.status.media.selected(text))
        )

    def bind(self, keys: KeyBindings, buffer: Buffer, interrupt: Callable[[], None]) -> None:
        """Accept only chat messages. Shell and slash commands stay editable."""

        @keys.add("enter")
        @keys.add("c-q")
        @keys.add("c-s")
        def send(event: KeyPressEvent) -> None:
            if event.data in _SEND_NOW:
                send_now(event)
                return
            text = buffer.text.strip()
            if not self._chat(text):
                return
            with self.lock:
                key = event.key_sequence[-1].key
                steer = key == Keys.ControlS or (key != Keys.ControlQ and self.mode == "steer")
                target = self.pending if steer else self.queued
                target.append(text)
            buffer.reset()

        @keys.add("c-x", "c-s", eager=True)
        def send_now(_event: KeyPressEvent) -> None:
            draft = buffer.text.strip()
            include = self._chat(draft)
            with self.lock:
                messages = [*self.pending, *self.queued]
                if include:
                    messages.append(draft)
                if not messages:
                    return
                self.pending.clear()
                self.queued.clear()
                self.queued.append("\n".join(messages))
                interrupt()
            if include:
                buffer.reset()

        @keys.add("up", filter=Condition(lambda: not buffer.text))
        def undo(_event: KeyPressEvent) -> None:
            with self.lock:
                if self.pending or self.queued:
                    buffer.insert_text((self.pending or self.queued).pop())
