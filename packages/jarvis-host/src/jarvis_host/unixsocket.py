"""Private Unix sockets in the runtime folder: made for this user alone, and who connected."""

import contextlib
import fcntl
import os
import socket
import stat
import struct
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

_UCRED = struct.Struct("3i")  # pid, uid, gid


def lock_path(path: Path) -> Path:
    """Return the file held locked by the process that serves the socket at `path`."""
    return path.with_suffix(".lock")


def peer_credentials(conn: socket.socket) -> tuple[int, int] | None:
    """Return the connecting process's PID and user ID."""
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _UCRED.size)
    except OSError:
        return None
    pid, uid, _gid = _UCRED.unpack(raw)
    return pid, uid


def listen(path: Path, backlog: int = 8) -> tuple[socket.socket, int]:
    """Bind `path` (0600, in a folder made 0700), replacing a stale socket.

    Returns the socket and the descriptor of its lock file, held while serving: a second process
    stops here rather than replacing the socket.

    Raises:
        OSError: the folder or socket could not be made, or another process is serving it.
    """
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        msg = f"{folder} is not a folder of this user"
        raise OSError(msg)
    folder.chmod(0o700)
    lock = os.open(lock_path(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock)
        msg = f"another Jarvis is already serving {path}"
        raise OSError(msg) from None
    try:
        return _bound(path, backlog), lock
    except OSError:
        os.close(lock)
        raise


def _bound(path: Path, backlog: int) -> socket.socket:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()  # left by a run that was killed
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(path))  # in a 0700 folder, so nobody else can reach it meanwhile
        path.chmod(0o600)
        sock.listen(backlog)
    except OSError:
        sock.close()
        raise
    return sock
