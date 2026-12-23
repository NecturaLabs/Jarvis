"""Writing a file so that readers see the old content or the new, never a part of either."""

import errno
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis.posixutil import (
    O_CLOEXEC,
    O_DIRECTORY,
    O_NOFOLLOW,
    O_NONBLOCK,
    fchmod_if_supported,
    flock_exclusive,
)

if TYPE_CHECKING:
    from collections.abc import Generator

# How long a change waits for others in the folder. They take milliseconds, but a command in an
# account's sandbox could hold the lock for good. `jarvis_system::alone` waits as long.
FOLDER_WAIT_S: Final = 5.0
_AGAIN_S: Final = 0.002


class FolderBusyError(TimeoutError):
    """Others held a folder all the time, so nothing was changed there."""


@contextmanager
def alone_in(folder: Path | int) -> Generator[None]:
    """Hold a folder while a file in it is looked at once more and replaced, added to or deleted.

    Each program of Jarvis takes this lock for that, those in Rust too, so of two changes the second
    sees the first. One that ends lets go of it. A folder without locks, such as on some drives of
    the network, is worked in as before. Never hold one folder twice: the second would wait. Who
    needs several takes that of a folder before those of the folders in it, so that no two programs
    wait for each other.

    Raises `FolderBusyError` when others hold it all the time, and `FileNotFoundError` when it is
    gone: one who made it anew would not wait for this change.
    """
    held = _open_alone(folder)
    try:
        yield
    finally:
        if held is not None:
            os.close(held)


def _open_alone(folder: Path | int) -> int | None:
    """Open a folder and hold it. At a path it is the folder that is there after the wait.

    Raises:
        FileNotFoundError: it is gone.
    """
    where, within = (".", folder) if isinstance(folder, int) else (folder, None)
    until = time.monotonic() + FOLDER_WAIT_S
    while True:
        try:
            held = os.open(where, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC, dir_fd=within)
        except FileNotFoundError:
            raise
        except OSError:  # whoever changes something there says why it cannot
            return None
        try:
            _take(held, until)
            if isinstance(folder, int) or os.path.samestat(folder.lstat(), os.fstat(held)):
                return held
        except BaseException:
            os.close(held)
            raise
        os.close(held)


def hold(folder: int, wait_s: float) -> float:
    """Hold an open folder as `alone_in` does, until the last copy of this descriptor is closed.

    It returns what is left of the wait, for whoever holds several.

    Raises `FolderBusyError` when others hold it all the time.
    """
    start = time.monotonic()
    _take(folder, start + wait_s)
    return max(wait_s - (time.monotonic() - start), 0.0)


def _take(held: int, until: float) -> None:
    """Wait for the lock.

    Raises:
        FolderBusyError: others held it all the time.
    """
    while True:
        try:
            flock_exclusive(held, nonblocking=True)
        except BlockingIOError:
            if time.monotonic() >= until:
                raise FolderBusyError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT)) from None
            time.sleep(_AGAIN_S)
        except OSError:
            return
        else:
            return


def _fill(fd: int, data: bytes, mode: int) -> None:
    fchmod_if_supported(fd, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def read_text(path: Path, *, links: bool = True) -> str:
    """Return the file's text (UTF-8); without `links`, only that of a regular file, not a link's.

    Raises:
        PermissionError: it is no regular file, without `links`. A link is another `OSError`.
    """
    if links:
        return path.read_text(encoding="utf-8")
    fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        msg = f"{path.name} must be a regular file, not a link"
        raise PermissionError(msg)
    with os.fdopen(fd, encoding="utf-8") as file:
        return file.read()


def write_atomic(path: Path, text: str, mode: int = 0o644) -> None:
    """Write `text` to `path` through an exclusive temp file in the same folder and a rename.

    The temp file has a fresh random name, so nothing left at a predictable name (a stale file, a
    link) is ever written through.
    """
    write_atomic_bytes(path, text.encode(), mode)


def write_atomic_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Write `data` to `path` the way `write_atomic` writes text."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        _fill(fd, data, mode)
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
