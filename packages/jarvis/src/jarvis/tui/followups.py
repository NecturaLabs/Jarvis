"""One terminal's pending messages. Only the active agent can take a steer."""

from __future__ import annotations

import threading
from collections import deque
from typing import TYPE_CHECKING

from prompt_toolkit.filters import Condition
from prompt_toolkit.keys import Keys

from jarvis.redact import credential_input
from jarvis.tui.frames import NEWLINE, SEND_NOW
from jarvis.tui.media import PastedMessage, PasteStore
from jarvis.tui.viewport import fit

if TYPE_CHECKING:
    from collections.abc import Callable

    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

    from jarvis.tui.footer import StatusInfo


class FollowUps:
    """Keep next-turn messages separate from instructions for the current turn."""

    def __init__(self, status: StatusInfo | None = None) -> None:
        """Keep queue state in memory for this session."""
        self.status = status
        self.pastes = status.media.pastes if status else PasteStore()
        self.queued: deque[str | PastedMessage] = deque()
        self.pending: list[str | PastedMessage] = []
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
            self.accepted.extend(map(str, taken))
            return [self.pastes.deliver(text) for text in taken]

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
                text = "Steering · " + str(self.pending[-1])
            elif self.queued:
                text = f"Queued {len(self.queued)} · " + str(self.queued[0])
            elif credential_input(self.pastes.expand(draft)):
                text = "Keep passwords out of chat"
            elif self.pastes.expand(draft).lstrip().startswith(("/", "!")):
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
            and not credential_input(self.pastes.expand(text))
            and not self.pastes.expand(text).lstrip().startswith(("/", "!"))
            and not (self.status and self.status.media.selected(text))
        )

    def bind(self, keys: KeyBindings, buffer: Buffer, interrupt: Callable[[], None]) -> None:
        """Accept only chat messages. Shell and slash commands stay editable."""

        @keys.add(Keys.Ignore)
        @keys.add("enter")
        @keys.add("c-q")
        @keys.add("c-s")
        def send(event: KeyPressEvent) -> None:
            if event.data in NEWLINE:
                if buffer.selection_state:
                    buffer.cut_selection()
                buffer.insert_text("\n")
                return
            if event.data in SEND_NOW:
                send_now(event)
                return
            if event.key_sequence[-1].key == Keys.Ignore:
                return
            text = buffer.text.strip()
            if not self._chat(text):
                return
            with self.lock:
                key = event.key_sequence[-1].key
                steer = key == Keys.ControlS or (key != Keys.ControlQ and self.mode == "steer")
                target = self.pending if steer else self.queued
                target.append(self.pastes.submit(text))
            buffer.reset()

        @keys.add("c-x", "c-s", eager=True)
        def send_now(_event: KeyPressEvent) -> None:
            self._send_now(buffer, interrupt)

        @keys.add("up", filter=Condition(lambda: not buffer.text))
        def undo(_event: KeyPressEvent) -> None:
            with self.lock:
                if self.pending or self.queued:
                    text = (self.pending or self.queued).pop()
                    buffer.insert_text(self.pastes.recall(text))

    def _send_now(self, buffer: Buffer, interrupt: Callable[[], None]) -> None:
        draft = buffer.text.strip()
        include = self._chat(draft)
        with self.lock:
            messages = [*self.pending, *self.queued]
            if include:
                messages.append(self.pastes.submit(draft))
            if not messages:
                return
            self.pending.clear()
            self.queued.clear()
            visible = "\n".join(map(str, messages))
            body = "\n".join(map(self.pastes.deliver, messages))
            self.queued.append(PastedMessage(visible, body) if visible != body else body)
            interrupt()
        if include:
            buffer.reset()
