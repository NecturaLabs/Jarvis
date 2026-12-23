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


@contextmanager
def alone_in(folder: Path | int) -> Generator[None]:
    """Hold a folder while a file in it is looked at once more and replaced, added to or deleted.

    Each program of Jarvis takes this lock for that, those in Rust too, so of two changes the second
    sees the first. One that ends lets go of it. A folder without locks, such as on some drives of
    the network, is worked in as before. Never hold one folder twice: the second would wait.
    When others hold it all the time, a `TimeoutError` says so.
    """
    where, within = (".", folder) if isinstance(folder, int) else (folder, None)
    try:
        held = os.open(where, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC, dir_fd=within)
    except OSError:  # whoever changes something there says why it cannot
        yield
        return
    try:
        _take(held)
        yield
    finally:
        os.close(held)


def _take(held: int) -> None:
    """Wait for the lock.

    Raises:
        TimeoutError: others held it all the time.
    """
    until = time.monotonic() + FOLDER_WAIT_S
    while True:
        try:
            flock_exclusive(held, nonblocking=True)
        except BlockingIOError:
            if time.monotonic() >= until:
                raise TimeoutError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT)) from None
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
