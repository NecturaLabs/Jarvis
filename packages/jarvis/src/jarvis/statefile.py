"""One way to read and write Jarvis's private JSON state files (`~/.local/state/jarvis/`).

A state file is a JSON object written atomically with mode 0600 and a version number. Reading one
checks it is the owner's own regular file, not a link, readable by nobody else and not larger than
a cap (`secretfile.read_private`), then its version:

- no version is the oldest one the caller knows (`first`);
- an older version is brought up to date by the caller's steps, one per version;
- a newer version, or a file that is not a JSON object, is set aside as `<name>.bad-<UTC time>`
  (kept with mode 0600, the newest few only) and the caller starts from its empty default, with
  one warning logged.

A file that cannot be read (not private, a link, another user's, not text) is not read and stays
where it is until a write or a removal needs its name: it is set aside first, as a damaged one is,
so it is never replaced or deleted unseen. When it cannot be moved, the write fails.

A file set aside is deleted with the file it was: `set_aside_copies` finds it for whatever
forgets or expires Jarvis's state.
"""

import contextlib
import errno
import glob
import json
import logging
import os
import stat
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from jarvis import contract
from jarvis.jsonutil import obj
from jarvis.posixutil import (
    O_CLOEXEC,
    O_NOFOLLOW,
    O_NONBLOCK,
    fchmod_if_supported,
    flock_exclusive,
)
from jarvis.secretfile import read_private, write_private

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

log = logging.getLogger(__name__)

MAX_BYTES = 32 * 1024 * 1024  # a state file larger than this is not Jarvis's own
_LOOK_S = 0.02  # between two tries for a lock
KEPT_BAD = 3  # the set-aside copies kept for each file, newest first
# What is added to the name of a file that is set aside, now and by releases before.
MARKS: tuple[str, ...] = tuple(contract.kept()["set_aside"])
BAD_MARK = MARKS[0]

type Step = Callable[[dict[str, Any]], dict[str, Any]]


class StateFileError(ValueError):
    """A damaged state file: too large, not a JSON object, of no known version, or a step failed."""


class NewerStateError(ValueError):
    """A state file written by a newer Jarvis, which this one must not read or replace."""

    wordless = True


def set_aside_copies(path: Path) -> list[Path]:
    """Return the copies of the file at `path` that were set aside, now or by an earlier release."""
    name = glob.escape(path.name)
    return sorted(copy for mark in MARKS for copy in path.parent.glob(f"{name}{mark}*"))


def _narrow(path: Path) -> None:
    """Make the file at `path` 0600; a symbolic link is left as it is and never followed.

    Raises:
        OSError: the file could not be opened or changed.
    """
    try:
        fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return
        if exc.errno != errno.EACCES:
            raise
        path.chmod(0o600)  # its mode lets nobody open it; a link would have said ELOOP
        return
    try:
        fchmod_if_supported(fd, 0o600)
    finally:
        os.close(fd)


@dataclass(frozen=True, slots=True)
class StateFile:
    """A private JSON state file at `path`, now at `version`.

    `steps[i]` brings a file of version `first + i` to `first + i + 1`, so there is one step for
    each version between `first` and `version`. `key` names the field holding the version.
    """

    path: Path
    version: int
    what: str  # how a warning names the file: "the saved reminders"
    steps: tuple[Step, ...] = field(default=())
    first: int = 1
    key: str = "version"
    max_bytes: int = MAX_BYTES

    def __post_init__(self) -> None:
        """Check there is one step for each version between `first` and `version`.

        Raises:
            ValueError: the steps do not bridge the versions.
        """
        needed = self.version - self.first
        if len(self.steps) != needed:
            msg = f"{self.path.name}: {needed} steps needed, {len(self.steps)} given"
            raise ValueError(msg)

    @contextlib.contextmanager
    def locked(self, wait_s: float) -> Generator[None]:
        """Hold the file's lock, from what a change reads to what it writes.

        Every program takes it to change the file, the Rust ones too (`State::lock`). It is on a
        file of its own, `<name>.lock`, which nobody removes while Jarvis runs.

        Raises:
            OSError: another program held it for `wait_s` seconds.
        """
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = self.path.with_name(f"{self.path.name}.lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)
        try:
            deadline = time.monotonic() + wait_s
            while True:
                try:
                    flock_exclusive(fd, nonblocking=True)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        msg = f"another program is changing {self.what}"
                        raise OSError(errno.EWOULDBLOCK, msg) from None
                    time.sleep(_LOOK_S)
            yield
        finally:
            os.close(fd)

    def read(self) -> dict[str, Any] | None:
        """Return the file's object at the current version, or None to start from the default.

        None when the file is missing; when it cannot be read (left in place until a write or a
        removal sets it aside); and when it is damaged or of a newer version (set aside, so it
        is kept). Each but the missing file logs one warning.
        """
        try:
            return self.read_strict()
        except OSError as exc:  # a link, another user's, not private, not text, unreadable
            log.warning(
                "the file holding %s could not be read, so it is not used; it is set aside "
                "before anything replaces it: %s",
                self.what,
                exc,
            )
        except NewerStateError as exc:
            log.warning("the file holding %s could not be used: %s", self.what, exc)
            self.set_aside()
        return None

    def look(self) -> dict[str, Any] | None:
        """Return the object as `read` does, but move nothing: for a reader without the lock.

        By the time it moved a file it could not use, another process may have put a good one in
        that place. The next write or removal sets the file aside.
        """
        try:
            text = self._text()
            return None if text is None else self.parse(text)
        except (OSError, StateFileError, NewerStateError) as exc:
            log.warning(
                "the file holding %s could not be used; it is set aside before anything replaces "
                "it: %s",
                self.what,
                exc,
            )
        return None

    def begin(self) -> dict[str, Any] | None:
        """Return the object that a change starts from; the caller holds the lock.

        One that cannot be used is looked at again, as a reading may fail for a moment, and then
        set aside at once. So nothing that a change did not see is written over. An `OSError`
        passes when it can be neither read nor set aside.
        """
        try:
            text = self._text()
            return None if text is None else self.parse(text)
        except OSError, StateFileError, NewerStateError:
            self._keep_unread()
        text = self._text()
        return None if text is None else self.parse(text)

    def read_strict(self) -> dict[str, Any] | None:
        """Return the file's object at the current version; None when missing or damaged.

        A damaged file is set aside, with a warning. For a caller that must not replace a file it
        could not read, or one a newer Jarvis wrote, those pass through and the file stays: the
        `OSError` of `read_private` (a link, another user's file, one not private, unreadable)
        and `NewerStateError`.
        """
        try:
            text = self._text()
            return None if text is None else self.parse(text)
        except StateFileError as exc:
            log.warning("the file holding %s could not be used: %s", self.what, exc)
            self.set_aside()
            return None

    def _text(self) -> str | None:
        """Return the file's text, or None when it is missing.

        The size is checked before reading, so a huge file is never read in.

        Raises:
            StateFileError: the file is larger than `max_bytes`.
        """
        try:
            size = os.lstat(self.path).st_size
        except FileNotFoundError:
            return None
        if size > self.max_bytes:
            msg = f"{self.path.name} is larger than {self.max_bytes} bytes"
            raise StateFileError(msg)
        return read_private(self.path)

    def parse(self, text: str) -> dict[str, Any]:
        """Return the object in `text`, brought to the current version.

        Raises:
            StateFileError: `text` is too large, not a JSON object or of no known version, or a
                step failed on it.
        """
        data, found = self._checked(text)  # its NewerStateError passes through too
        try:
            for step in self.steps[found - self.first :]:
                data = obj(step(data))
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            msg = f"{self.path.name} could not be brought up to version {self.version} ({exc})"
            raise StateFileError(msg) from exc
        data[self.key] = self.version
        return data

    def _checked(self, text: str) -> tuple[dict[str, Any], int]:
        """Return the object in `text` and its version, running no step on it.

        Raises:
            StateFileError: `text` is too large, not a JSON object or of no known version.
            NewerStateError: `text` was written by a newer Jarvis.
        """
        if len(text) > self.max_bytes:
            msg = f"{self.path.name} is larger than {self.max_bytes} bytes"
            raise StateFileError(msg)
        try:
            loaded: object = json.loads(text)
        except (ValueError, RecursionError) as exc:
            msg = f"{self.path.name} is not JSON ({exc})"
            raise StateFileError(msg) from exc
        if not isinstance(loaded, dict):
            msg = f"{self.path.name} is not a JSON object"
            raise StateFileError(msg)
        data = cast("dict[str, Any]", loaded)
        found: object = data.get(self.key, self.first)
        if isinstance(found, bool) or not isinstance(found, int) or found < self.first:
            msg = f"{self.path.name} has no version Jarvis knows ({found!r})"
            raise StateFileError(msg)
        if found > self.version:
            msg = f"{self.path.name} was written by a newer Jarvis (version {found})"
            raise NewerStateError(msg)
        return data, found

    def write(self, data: dict[str, Any], **dumps: Any) -> None:  # ruff: ignore[any-type] - json.dumps options
        """Write `data` with the current version, atomically and with mode 0600.

        A file there now that cannot be read is set aside first. An `OSError` passes when it
        cannot be moved, and the file stays, or when the new one cannot be written.
        """
        self._keep_unread()
        write_private(self.path, json.dumps({**data, self.key: self.version}, **dumps))

    def remove(self) -> None:
        """Delete the file, if there is one; one that cannot be read is set aside instead.

        An `OSError` passes when it can be neither moved nor deleted.
        """
        self._keep_unread()
        self.path.unlink(missing_ok=True)

    def _keep_unread(self) -> None:
        """Set aside a file that is there but cannot be used, before it is replaced or removed.

        Cannot be used: unreadable, damaged, or written by a newer Jarvis, found here even when
        nothing read it first (it changed after this process loaded it).

        Raises:
            OSError: it could not be set aside, so it must stay.
        """
        try:
            text = self._text()
            if text is not None:
                self._checked(text)  # no step runs: a step may write files itself
        except (OSError, StateFileError, NewerStateError) as exc:
            log.warning("the file holding %s could not be read: %s", self.what, exc)
            if self.set_aside() is None and os.path.lexists(self.path):
                msg = f"{self.path.name} could not be set aside, so it is not replaced"
                raise OSError(msg) from exc

    def set_aside(self) -> Path | None:
        """Rename the file to `<name>.bad-<UTC time>`, keep the newest few such, and return it.

        None when there is nothing to move (another process moved it first) and when it could
        not be moved (logged).
        """
        try:
            aside = self._move_aside()
        except FileNotFoundError:
            return None
        except OSError as exc:
            log.warning("the file holding %s could not be set aside: %s", self.what, exc)
            return None
        log.warning("the file holding %s was kept as %s", self.what, aside.name)
        try:
            _narrow(aside)
        except OSError as exc:
            log.warning("%s could not be made private: %s", aside.name, exc)
        self._prune()
        return aside

    def keep_copy(self) -> Path | None:
        """Keep the file as it is now as `<name>.bad-<UTC time>` too, for a write that drops some.

        The file stays in its place. None when no copy could be made (logged).
        """
        aside = self._aside()
        try:
            os.link(self.path, aside, follow_symlinks=False)
        except OSError as exc:
            log.warning("the file holding %s could not be copied: %s", self.what, exc)
            return None
        self._prune()
        return aside

    def _aside(self) -> Path:
        """Return a name of its own for a copy: the second, then its nanoseconds."""
        second = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        name = f"{self.path.name}{BAD_MARK}{second}-{time.time_ns() % 10**9:09d}"
        return self.path.with_name(name)

    def _move_aside(self) -> Path:
        """Rename the file in one step to a name of its own (`_aside`).

        So a file written meanwhile is moved whole or left where it is, never deleted, and
        processes at it together never replace each other's copy. A missing file raises
        `FileNotFoundError`, and another `OSError` passes when it cannot be moved.

        Raises:
            IsADirectoryError: it is a folder, which stays.
        """
        if stat.S_ISDIR(os.lstat(self.path).st_mode):
            msg = f"{self.path.name} is a folder"
            raise IsADirectoryError(msg)
        return self.path.replace(self._aside())

    def _prune(self) -> None:
        """Delete all but the newest `KEPT_BAD` set-aside copies of this file."""
        prefix = f"{glob.escape(self.path.name)}{BAD_MARK}"
        kept = sorted(self.path.parent.glob(f"{prefix}*"), key=lambda p: p.name, reverse=True)
        for old in kept[KEPT_BAD:]:
            try:
                old.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("an old copy of %s could not be deleted: %s", self.what, exc)
