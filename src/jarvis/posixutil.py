"""Small cross-platform wrappers for POSIX-only file flags, permissions and locks.

On Linux and macOS every wrapper uses the real POSIX primitive (`fcntl.flock`, `os.fchmod`,
`os.O_NOFOLLOW`, `os.getuid`, `os.geteuid`) with no behavioural change. On Windows (the tester
CLI build, ADR 0060), missing POSIX attributes fall back cleanly so the tester CLI runs natively.
"""

from __future__ import annotations

import os
from typing import Final

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

O_NOFOLLOW: Final[int] = getattr(os, "O_NOFOLLOW", 0)
O_CLOEXEC: Final[int] = getattr(os, "O_CLOEXEC", 0)
O_NONBLOCK: Final[int] = getattr(os, "O_NONBLOCK", 0)
O_DIRECTORY: Final[int] = getattr(os, "O_DIRECTORY", 0)
HAS_POSIX_PERMS: Final[bool] = os.name != "nt" and hasattr(os, "getuid")


def fchmod_if_supported(fd: int, mode: int) -> None:
    """Apply `os.fchmod(fd, mode)` on POSIX; no-op on Windows."""
    if hasattr(os, "fchmod"):
        os.fchmod(fd, mode)


def is_owner_uid(uid: int) -> bool:
    """Return whether `uid` matches the current user's real UID (always True on Windows)."""
    if not HAS_POSIX_PERMS:
        return True
    return uid == os.getuid()


def is_effective_owner_uid(uid: int) -> bool:
    """Return whether `uid` matches the current user's effective UID (always True on Windows)."""
    if not HAS_POSIX_PERMS:
        return True
    return uid == os.geteuid()


def flock_exclusive(fd: int, *, nonblocking: bool = False) -> None:
    """Acquire an exclusive advisory lock on `fd` (POSIX `fcntl.flock`; no-op on Windows)."""
    if fcntl is None:
        return
    mod = fcntl
    op = mod.LOCK_EX | (mod.LOCK_NB if nonblocking else 0)
    mod.flock(fd, op)


def flock_shared(fd: int, *, nonblocking: bool = False) -> None:
    """Acquire a shared advisory lock on `fd` (POSIX `fcntl.flock`; no-op on Windows)."""
    if fcntl is None:
        return
    mod = fcntl
    op = mod.LOCK_SH | (mod.LOCK_NB if nonblocking else 0)
    mod.flock(fd, op)


def flock_unlock(fd: int) -> None:
    """Release an advisory lock on `fd` (POSIX `fcntl.flock`; no-op on Windows)."""
    if fcntl is None:
        return
    mod = fcntl
    mod.flock(fd, mod.LOCK_UN)
