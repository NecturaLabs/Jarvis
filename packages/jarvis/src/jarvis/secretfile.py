"""Private files (mode 0600, written atomically) for tokens and keys."""

import errno
import json
import os
import re
import secrets
import stat
from typing import TYPE_CHECKING

from jarvis.contract import TEXTS
from jarvis.files import write_atomic
from jarvis.posixutil import (
    HAS_POSIX_PERMS,
    O_CLOEXEC,
    O_NOFOLLOW,
    O_NONBLOCK,
    fchmod_if_supported,
    is_effective_owner_uid,
    is_owner_uid,
)

if TYPE_CHECKING:
    from pathlib import Path

# Why a private file is not read, the same from the Rust programs.
_TEXTS = TEXTS["private_file"]


def _make_folders(folder: Path) -> None:
    """Make `folder` and any missing folders above it, each 0700."""
    missing: list[Path] = []
    for candidate in (folder, *folder.parents):
        if candidate.is_dir():
            break
        missing.append(candidate)
    # `parents=True` would give the folders above the last one the default mode.
    for candidate in reversed(missing):
        candidate.mkdir(mode=0o700, exist_ok=True)


def private_folder(folder: Path) -> None:
    """Make `folder` exist and be private: made 0700, and narrowed to 0700 when it is wider.

    A folder that belongs to someone else is left as it is.
    """
    _make_folders(folder)
    if HAS_POSIX_PERMS:
        status = folder.stat()
        if is_effective_owner_uid(status.st_uid) and stat.S_IMODE(status.st_mode) & 0o077:
            folder.chmod(0o700)


def ensure_private_file(path: Path) -> None:
    """Make sure the file at `path` exists and only its owner can use it (0600).

    A missing file is created empty, so whoever writes it later (a server logging there) finds
    it private; a wider one of your own is narrowed. A link is never followed: it is an `OSError`,
    as is a file that cannot be made or opened.
    """
    fd = os.open(path, os.O_RDONLY | os.O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)
    try:
        if HAS_POSIX_PERMS:
            status = os.fstat(fd)
            if is_effective_owner_uid(status.st_uid) and stat.S_IMODE(status.st_mode) & 0o077:
                fchmod_if_supported(fd, 0o600)
    finally:
        os.close(fd)


def write_private(path: Path, data: str) -> None:
    """Write `data` to `path` atomically with mode 0600, making any missing folders 0700."""
    _make_folders(path.parent)
    write_atomic(path, data, 0o600)


def _check_private(path: Path, status: os.stat_result) -> None:
    if not stat.S_ISREG(status.st_mode) or not is_owner_uid(status.st_uid):
        msg = _TEXTS["kind"].format(path=path)
        raise PermissionError(msg)
    if HAS_POSIX_PERMS and status.st_mode & 0o077:
        msg = _TEXTS["open"].format(path=path)
        raise PermissionError(msg)


def read_private(path: Path) -> str | None:
    """Return the file's text, or None when it does not exist.

    The file is opened once and checked through that descriptor, so what is checked is what is
    read.

    Raises:
        PermissionError: the file is a symbolic link, is not a regular file, belongs to another
            user or is readable by group or others.
        OSError: the file could not be opened or is not text, for another reason.
    """
    try:
        fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            raise
        msg = _TEXTS["link"].format(path=path)
        raise PermissionError(msg) from exc
    try:  # before `fdopen`, which refuses a folder and leaves its descriptor open
        _check_private(path, os.fstat(fd))
    except OSError:
        os.close(fd)
        raise
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        try:
            return handle.read()
        except UnicodeDecodeError as exc:
            msg = _TEXTS["text"].format(path=path)
            raise OSError(msg) from exc


def write_private_json(path: Path, value: dict[str, object]) -> None:
    """Write a JSON object privately."""
    write_private(path, json.dumps(value, indent=1, sort_keys=True))


KEY_VARIABLE = "STRATA_API_KEY"
_BEARER_TOKEN = re.compile(r"[-a-zA-Z0-9._~+/]+=*")
_MAX_BEARER_LENGTH = 4096
MAX_KEY_INPUT = 65536  # the most of a key file `jarvisctl setup --remote` reads


def remote_key(text: str | None) -> str | None:
    """Read one bearer token, supplied raw or as the backend's environment line."""
    value = (text or "").strip().removeprefix(f"{KEY_VARIABLE}=")
    return value if len(value) <= _MAX_BEARER_LENGTH and _BEARER_TOKEN.fullmatch(value) else None


def _key_line(text: str | None) -> str | None:
    """Return the value of the first `STRATA_API_KEY=...` line of an environment file's text.

    A value in one pair of single or double quotes is read without them, as systemd reads the
    same file for Strata, so both send the same key.
    """
    for line in (text or "").splitlines():
        name, sep, value = line.partition("=")
        value = value.strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if sep and name.strip() == KEY_VARIABLE and value:
            return value
    return None


def read_api_key(path: Path) -> str | None:
    """Return the key from a private `STRATA_API_KEY=...` environment file, or None."""
    return _key_line(read_private(path))


def remote_key_input(text: str) -> str | None:
    """Read the key from what `jarvisctl setup --remote` gets: a whole backend key file or a token.

    The backend keeps its key in an environment file whose `STRATA_API_KEY=` line can sit among
    other lines, so that line is found wherever it is. Without one, a lone token is the key.
    """
    if len(text) > MAX_KEY_INPUT:
        return None
    value = _key_line(text)
    if value is not None:
        return remote_key(value)
    lines = [line for line in text.splitlines() if line.strip()]
    return remote_key(lines[0]) if len(lines) == 1 else None


def ensure_api_key(path: Path) -> str:
    """Return the key in the environment file at `path`, adding a random one if there is none.

    Other lines of the file (the owner's own variables and comments) are kept.
    """
    existing = read_api_key(path)
    if existing:
        return existing
    key = secrets.token_urlsafe(32)
    kept = [
        line
        for line in (read_private(path) or "").splitlines()
        if line.partition("=")[0].strip() != KEY_VARIABLE
    ]
    write_private(path, "\n".join([*kept, f"{KEY_VARIABLE}={key}"]) + "\n")
    return key
