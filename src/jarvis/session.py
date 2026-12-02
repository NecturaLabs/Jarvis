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
Forgetting replaces the file (`replace`) and gives it a new `era`, by which the other side
knows the conversation was replaced and makes its operations forget what they kept from it.
A request heard in PC audio keeps its own conversation
in memory only (`Agent`), as before: it is never written here.

A write that fails keeps the revision this side last read, so the turns it could not write are
written with the next (`Agent._pull` keeps them over the other side's newer file). A file that is
there but cannot be read is set aside and the conversation this side holds is written in its
place; a side that holds none of the session yet (it has neither read nor written it) has nothing
to put back and goes on as if the file were new.
"""

import contextlib
import errno
import fcntl
import logging
import os
import secrets
import time
from typing import TYPE_CHECKING, Literal

from jarvis.memory import (
    DAMAGED,
    Conversation,
    Turn,
    conversation_file,
    expire_outside,
    set_aside,
)
from jarvis.transcript import new_session_id

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from pathlib import Path

type Channel = Literal["voice", "chat"]

LOCK_WAIT_S = 2.0  # how long a request waits for the other process to finish with the file
log = logging.getLogger(__name__)


class SessionBusyError(OSError):
    """The other process held the conversation's lock for longer than `LOCK_WAIT_S`."""


class Session:
    """One channel's hold on the conversation file the voice and the chat share."""

    def __init__(
        self,
        path: Path,
        channel: Channel,
        *,
        outside_idle_s: float = 0.0,
        wall: Callable[[], float] = time.time,
    ) -> None:
        """Share the conversation in `path` as `channel`.

        `outside_idle_s` is how long the session may go unused, by either side, before what
        outside or private text marks in it is dropped (`memory.expire_outside`); 0 keeps it
        until cleared. Either side's last write says when it was last used, on the `wall` clock,
        since the two run in separate processes.
        """
        super().__init__()
        self._path = path
        self._channel: Channel = channel
        self._outside_idle_s = outside_idle_s
        self._wall = wall

    def expire_outside(self, conversation: Conversation) -> int:
        """Drop what outside or private text marks once the session went unused long enough.

        Return how much went (`memory.expire_outside`). `conversation` must be the one read or
        written last: its save time is the session's last use.
        """
        if not conversation.saved_at:
            return 0
        idle = self._wall() - conversation.saved_at
        return expire_outside(conversation, idle, self._outside_idle_s)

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
        forgot it, or nothing was said yet. `mine` itself means the file could not be read and
        `mine` was written in its place, all of it.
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
            if theirs is not None and theirs is not mine:
                for turn in new:
                    theirs.add(turn)
                if self._channel in mine.budgets:  # this side's room, for the other's condensing
                    theirs.budgets[self._channel] = mine.budgets[self._channel]
                if self._channel in mine.views:  # this side's own summary, paid for just now
                    theirs.views[self._channel] = mine.views[self._channel]
                mine = theirs
            self._write(mine)
            return mine

    def claim(self, mine: Conversation) -> bool:
        """Give `mine` a transcript session id when it has none, and write it at once (ADR 0036).

        Done under the lock, so two sides starting a conversation together agree on one id: the
        second finds the file changed. Return False, writing nothing, when the other side wrote
        since `mine` was read: read it again (`pull`), then claim again.
        """
        with self._locked():
            theirs = self._newer(mine)
            if theirs is not None and theirs is not mine:
                return False
            if not mine.session:
                mine.session = new_session_id()
                self._write(mine)
            return True

    def replace(self, mine: Conversation) -> None:
        """Write `mine` over whatever the file holds (forgetting, a conversation resumed).

        It becomes another conversation (`Conversation.era`): the other side, reading it, drops
        what its operations kept from the one before.
        """
        with self._locked():
            mine.era = secrets.token_hex(8)
            self._write(mine)

    def expire(self, cutoff: float) -> bool:
        """Delete the shared conversation when its file was last written before `cutoff`.

        Return whether it was deleted. The file's own time says when either side last wrote it, so
        a conversation either side still uses is never deleted. Done under the lock, and a file
        that is not there, or cannot be deleted, is no error.
        """
        if not self._path.exists():
            return False
        with self._locked():
            try:
                if self._path.stat().st_mtime >= cutoff:
                    return False
                self._path.unlink()
            except FileNotFoundError:
                return False
            except OSError as exc:
                log.warning("the old shared conversation could not be deleted: %s", exc)
                return False
            return True

    def adopt(self, earlier: Path) -> None:
        """Make the conversation saved in `earlier` the session, once, and remove `earlier`.

        Nothing changes when the session already has a file. The copy is private from its first
        byte and written under the lock, so the other side never reads it half made, and it gets
        a revision of its own: a side that has read nothing yet must take it as new.
        """
        with self._locked():
            if self._path.exists():
                return
            data = conversation_file(earlier).read_strict()  # a damaged one is set aside
            if data is None:
                return
            data["revision"] = secrets.token_hex(8)
            conversation_file(self._path).write(data, ensure_ascii=False)
            earlier.unlink()

    def _newer(self, mine: Conversation) -> Conversation | None:
        shared = Conversation(mine.budget, mine.idle_s, reader=self._channel)
        try:
            shared.read(self._path)
        except FileNotFoundError:
            pass  # forgotten (`chat.resume = false`), or nothing said yet: an empty conversation
        except DAMAGED as exc:
            log.warning("the shared conversation could not be read (%s); writing this side's", exc)
            set_aside(self._path)
            if not mine.revision:  # nothing of the session to put back: as if it were new
                return None
            self._write(mine)
            return mine
        if shared.revision == mine.revision:
            return None
        return shared

    def _write(self, conversation: Conversation) -> None:
        before = conversation.revision, conversation.saved_at
        conversation.revision, conversation.saved_at = secrets.token_hex(8), self._wall()
        try:
            conversation.save(self._path, at=conversation.saved_at)
        except BaseException:
            # Not written: the next read must not take it as read.
            conversation.revision, conversation.saved_at = before
            raise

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
