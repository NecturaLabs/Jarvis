"""Writing a file so that readers see the old content or the new, never a part of either."""

import os
import stat
import tempfile
from pathlib import Path

from jarvis.posixutil import O_CLOEXEC, O_NOFOLLOW, O_NONBLOCK, fchmod_if_supported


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
