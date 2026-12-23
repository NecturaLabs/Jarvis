"""The note of an update that is being made, which the Rust program reads and writes too.

It is written before the first service stops, and it goes once the update is done or undone. So one
that is there while no update runs is of an update that was cut short, by a power cut say, and the
next one goes by it (`host-rs/services/src/unfinished.rs`).
"""

import base64
import contextlib
import fcntl
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis import paths
from jarvis.secretfile import read_private, write_private_json

if TYPE_CHECKING:
    from collections.abc import Collection, Generator

VERSION: Final = 1
_BOOT = Path("/proc/sys/kernel/random/boot_id")
_NAME = re.compile(r"[0-9a-fA-F]{40,}")  # of a commit or a build: words of a command, and paths


@dataclass(frozen=True, slots=True)
class Kept:
    """A file as it was; `held` is None when there was none."""

    held: str | None
    rights: int

    @classmethod
    def of(cls, contents: bytes | None, rights: int) -> Kept:
        """Keep these contents."""
        return cls(None if contents is None else base64.b64encode(contents).decode(), rights)

    @property
    def contents(self) -> bytes | None:
        """What it held. A `ValueError` says that the note is damaged."""
        return None if self.held is None else base64.b64decode(self.held, validate=True)


@dataclass(frozen=True, slots=True)
class Moves:
    """How the checkout was to move, and what it takes to undo that."""

    before: str = ""
    target: str = ""
    programs_before: str | None = None
    files: dict[str, Kept] = field(default_factory=dict[str, Kept])


@dataclass(frozen=True, slots=True)
class Unfinished:
    """What an update that is cut short leaves to the next one."""

    ran: tuple[str, ...]
    moves: Moves | None
    boot: str = ""

    @property
    def is_of_this_start(self) -> bool:
        """Whether the PC did not start since. What is off since a later start is off itself."""
        return bool(self.boot) and self.boot == _boot()


class UnreadableError(Exception):
    """The note is there and cannot be used."""


UNKNOWN: Final = Unfinished((), Moves())


def _boot() -> str:
    try:
        return _BOOT.read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _folder() -> Path:
    """The state folder of the first profile, which alone is updated."""
    return paths.live_state_dir()


def file() -> Path:
    """Where the note is."""
    return _folder() / "update-unfinished.json"


def write(ran: Collection[str], moves: Moves | None) -> None:
    """Write it down, for good: a power cut right after this leaves it there."""
    whole = {"version": VERSION, "boot": _boot(), "ran": list(ran)}
    write_private_json(file(), whole | {"moves": moves and asdict(moves)})
    folder = os.open(_folder(), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def read() -> Unfinished | None:
    """Return it, or None when there is none.

    Raises:
        UnreadableError: it is not the owner's private file, or not what this version writes.
    """
    try:
        text = read_private(file())
        return None if text is None else _read(json.loads(text))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise UnreadableError(str(exc)) from exc


def _read(whole: dict[str, Any]) -> Unfinished:
    left = Unfinished(tuple(whole["ran"]), None, whole["boot"])
    if whole["version"] != VERSION:
        msg = "another version of Jarvis wrote it"
        raise ValueError(msg)
    if (moves := whole["moves"]) is None:
        return left
    files = {name: Kept(**kept) for name, kept in moves["files"].items()}
    found = Moves(moves["before"], moves["target"], moves["programs_before"], files)
    names = (found.before, found.target, found.programs_before)
    if not all(_NAME.fullmatch(name) for name in names if name is not None):
        msg = "it names no commit"
        raise ValueError(msg)
    for kept in files.values():
        _ = kept.contents
    return Unfinished(left.ran, found, left.boot)


def remove() -> None:
    """Take it away."""
    file().unlink(missing_ok=True)


def services_are_back() -> None:
    """Take it away if it was only about services, which run again."""
    with contextlib.suppress(UnreadableError):
        if (left := read()) is not None and left.moves is None:
            remove()


def is_left() -> bool:
    """Whether an update was cut short, and none is made now."""
    if not file().exists():
        return False
    with _alone() as alone:
        return alone and file().exists()


@contextlib.contextmanager
def _alone() -> Generator[bool]:
    lock = os.open(
        _folder() / "update.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600
    )
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield True
    except BlockingIOError:
        yield False
    finally:
        os.close(lock)


def turned_off() -> None:
    """Note that the owner turned the services off, so the next update must not start them.

    While an update is made, the note is that one's own.
    """
    if not file().exists():
        return
    with _alone() as alone, contextlib.suppress(UnreadableError):
        if alone and (left := read()) is not None:
            if left.moves is None:
                remove()
            else:
                whole = cast("dict[str, Any]", json.loads(file().read_text(encoding="utf-8")))
                write_private_json(file(), whole | {"ran": []})
