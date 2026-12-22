"""How this server reaches the files of a web profile: never through a link.

A profile's worker can write its folders `config/` and `state/` (`sandbox.worker_command`), and this
server, which runs outside that sandbox, keeps and reads files there too. A worker that was taken
over could leave a link in place of a file or folder, to have the server read or change another
account's files or the owner's. Two things keep that from working:

- The worker is shown the folders in `SHOWN` alone, each mounted by itself. What is mounted cannot
  be renamed, deleted or replaced from inside, so those paths stay folders while a worker runs. The
  rest of the profile, with its chats, is not in the sandbox at all.
- The server looks at each folder on the way before it works there, one part at a time and without
  following a link: once for a folder in `SHOWN` (`checked`), and by keeping it open for any other,
  so that what is put at its name afterwards moves nothing (`held`). A file is opened with
  `O_NOFOLLOW`, or replaced or removed by its name, which follows no link.

SQLite takes no open folder: it looks up the file's full path by itself and opens its journals by
that. Its files are therefore only opened in a folder that a worker cannot replace, and what SQLite
opened is compared with what was meant (`database`, `MemoryStore`).
"""

import contextlib
import os
import sqlite3
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis.transcript import PICTURES
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Generator

# What a worker sees of its profile, a folder before those in it.
SHOWN: Final = (
    "home",
    "data",
    "config",
    "config/jarvis",
    "state",
    "state/jarvis",
    "state/jarvis/checks",
    "state/jarvis/transcripts",
    f"state/jarvis/transcripts/{PICTURES}",
)
_FOLDER: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class LinkError(WorkspaceError, OSError):
    """A part of a path in a profile is a link, or no folder: nothing is done there."""


class RefusedError(sqlite3.OperationalError):
    """A profile's database is not opened: something else is at its place."""


def open_folder(profile: Path, folder: Path, *, make: bool = True) -> int:
    """Open a folder of a profile without following a link; the caller closes the descriptor.

    With `make` the folder is made, and those above it, the owner's only.

    Raises:
        FileNotFoundError: it is not there, without `make`.
        LinkError: a part of the path is a link, or no folder.
    """
    if make:  # the profile itself is no worker's to replace
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    at = os.open(profile, _FOLDER)
    for part in folder.relative_to(profile).parts:
        try:
            inner = _step(at, part, make=make)
        except FileNotFoundError:
            raise
        except OSError as exc:
            msg = "a folder of a web profile is a link, or cannot be opened"
            raise LinkError(msg) from exc
        finally:
            os.close(at)
        at = inner
    return at


def _step(above: int, part: str, *, make: bool) -> int:
    """Open the folder `part` of an open folder, made first with `make`."""
    if make:
        with contextlib.suppress(FileExistsError):
            os.mkdir(part, 0o700, dir_fd=above)
    return os.open(part, _FOLDER, dir_fd=above)


@contextlib.contextmanager
def held(profile: Path, folder: Path, *, make: bool = True) -> Generator[Path]:
    """Hold a folder of a profile open and give a path that stays that folder.

    Neither a link on the way nor one put there later leads what is done by that path somewhere
    else. The path means nothing to another process, unless it was given the descriptor. Without
    `make`, a folder that is not there is a `FileNotFoundError`; a link is always a `LinkError`.
    """
    at = open_folder(profile, folder, make=make)
    try:
        yield Path(f"/proc/self/fd/{at}")
    finally:
        os.close(at)


def checked(profile: Path, folder: Path) -> Path:
    """Return the real path of one of the `SHOWN` folders, made when missing, if no link is on it.

    For what outlives one step or is done by another process, where an open folder does not serve:
    no worker can replace these folders.

    Raises:
        ValueError: it is another folder, which a worker could replace after this look.
    """
    if folder.relative_to(profile).as_posix() not in SHOWN:
        msg = f"a worker may replace {folder.name}: hold it open instead"
        raise ValueError(msg)
    with held(profile, folder):
        return folder


def database(file: Path, timeout: float) -> sqlite3.Connection:
    """Open the SQLite file of a profile, made when missing, and never another one.

    The folder it is in must be out of a worker's reach. The file is made and looked at without
    opening it: closing a descriptor of it would drop the locks SQLite holds on it in this process.

    Raises:
        RefusedError: a link or something else is there, or it cannot be opened.
    """
    real = file.parent.resolve() / file.name
    try:
        with contextlib.suppress(FileExistsError):  # also where a link leads to no file
            os.mknod(real, stat.S_IFREG | 0o600)
        regular = stat.S_ISREG(real.lstat().st_mode)
    except OSError as exc:
        msg = "a web profile's database cannot be made or read"
        raise RefusedError(msg) from exc
    if not regular:
        msg = "a web profile's database is a link, or no file"
        raise RefusedError(msg)
    db = sqlite3.connect(f"{real.as_uri()}?mode=rw", timeout=timeout, uri=True)
    # SQLite follows a link while it works out the full path, and none when it opens that path or
    # the journals beside it. So the path it worked out must be the one that was meant.
    if db.execute("PRAGMA database_list").fetchone()[2] != str(real):
        db.close()
        msg = "a web profile's database became a link"
        raise RefusedError(msg)
    return db
