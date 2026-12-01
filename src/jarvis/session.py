"""The one conversation the voice service and the chat window keep together (`[channels] shared`).

Speaking to Jarvis is like dictating into its chat: one session, one transcript (ADR 0035). Both
the voice service and the chat window keep that conversation in one private file
(`~/.local/state/jarvis/conversation.json`, 0600, with a lock file beside it): every request the
owner makes of either, its reply, the work behind it and the summary of older turns. Before an
owner's request, an agent reads the file again when the other wrote it since (`pull`); after, it
writes its conversation back (`push`). Each turn says how it was asked and answered ("said aloud",
"typed in the chat"), and a chat reply reaches the voice's model as plain words.

Each save carries a new revision. When the other side wrote between this side's read and its
write (both answering at once), the write keeps the other's conversation and adds this side's new
turns after it, so no turn is lost; what this side condensed meanwhile is condensed again later.
Forgetting replaces the file (`replace`). A request heard in PC audio keeps its own conversation
in memory only (`Agent`), as before: it is never written here.
"""

import contextlib
import errno
import fcntl
import logging
import os
import secrets
import time
from typing import TYPE_CHECKING, Literal

from jarvis.memory import Conversation, Turn

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from pathlib import Path

type Channel = Literal["voice", "chat"]

LOCK_WAIT_S = 2.0  # how long a request waits for the other process to finish with the file
log = logging.getLogger(__name__)


class SessionBusyError(OSError):
    """The other process held the conversation's lock for longer than `LOCK_WAIT_S`."""


class Session:
    """One channel's hold on the conversation file the voice and the chat share."""

    def __init__(self, path: Path, channel: Channel) -> None:
        """Share the conversation in `path` as `channel`."""
        super().__init__()
        self._path = path
        self._channel: Channel = channel

    @property
    def channel(self) -> Channel:
        """The channel this side answers in."""
        return self._channel

    @property
    def path(self) -> Path:
        """The shared conversation's file."""
        return self._path

    def pull(self, mine: Conversation) -> Conversation | None:
        """Return the shared conversation when it changed since `mine` was read or written.

        None means `mine` is current. A missing file is an empty conversation: the other side
        forgot it, or nothing was said yet.
        """
        with self._locked():
            return self._newer(mine)

    def push(self, mine: Conversation, new: Sequence[Turn]) -> Conversation:
        """Write `mine` and return what was written.

        When the other side wrote since `mine` was read, its conversation is kept and `new` (the
        turns this side added since) go after it, in their order.
        """
        with self._locked():
            theirs = self._newer(mine)
            if theirs is not None:
                for turn in new:
                    theirs.add(turn)
                mine = theirs
            self._write(mine)
            return mine

    def replace(self, mine: Conversation) -> None:
        """Write `mine` over whatever the file holds (forgetting, a conversation resumed)."""
        with self._locked():
            self._write(mine)

    def _newer(self, mine: Conversation) -> Conversation | None:
        shared = Conversation(mine.budget, mine.idle_s, reader=self._channel)
        shared.load(self._path)
        if shared.revision == mine.revision:
            return None
        return shared

    def _write(self, conversation: Conversation) -> None:
        conversation.revision = secrets.token_hex(8)
        conversation.save(self._path)

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = self._path.with_name(f"{self._path.name}.lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            deadline = time.monotonic() + LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        msg = "the shared conversation is busy"
                        raise SessionBusyError(errno.EWOULDBLOCK, msg) from None
                    time.sleep(0.02)
            yield
        finally:
            os.close(fd)
