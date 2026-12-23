"""Keep the model server's own log from growing for ever, without a restart of the model server.

Strata appends to the file for as long as it runs and never starts another. Once the file is large,
its newest part is copied into the dated log folder, where it is kept and deleted like every other
log (`jarvis.logfiles`), and the file is emptied. Strata opens it to append, so it goes on at the
beginning. A line it writes in the moment between the last copy and the emptying is lost.
"""

import contextlib
import logging
import os
import threading
from datetime import datetime
from typing import TYPE_CHECKING, Final

from jarvis import contract, paths
from jarvis.logfiles import FILES
from jarvis.logline import event, kind
from jarvis.posixutil import O_CLOEXEC, O_NOFOLLOW, flock_exclusive
from jarvis.secretfile import private_folder

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger(__name__)

FULL_BYTES: Final[int] = FILES["model_log_bytes"]  # about half a day of steady use
_PIECE: Final = 1024 * 1024


def move_when_full(file: Path | None = None, *, full: int = FULL_BYTES) -> threading.Thread | None:
    """Move the log aside on a thread of its own when it is over `full` bytes; return the thread.

    Asked at the start and after each request: a look at the size is all it takes otherwise.
    """
    file = file or paths.strata_log_file()
    try:
        if file.lstat().st_size <= full:
            return None
    except OSError:  # no model server here
        return None
    mover = threading.Thread(target=_move, args=(file, full), name="jarvis-model-log", daemon=True)
    mover.start()
    return mover


def _move(file: Path, full: int) -> None:
    try:
        moved = move(file, paths.logs_dir(), full=full)
    except OSError as exc:
        log.warning("the model server's log could not be moved aside: %s", kind(exc))
        return
    if moved:
        event(
            log,
            "logs.model_log_moved",
            contract.TEXTS["log_files"]["model_log_moved"],
            bytes=moved,
        )


def move(file: Path, logs: Path, *, full: int = FULL_BYTES) -> int:
    """Copy the newest `full` bytes of `file` to today's folder in `logs`, and empty it.

    Returns how large it was; 0 when it is not over `full`, or another process moves it.

    Raises:
        OSError: the file could not be opened, copied or emptied. It then stays as it is.
    """
    source = os.open(file, os.O_RDWR | O_CLOEXEC | O_NOFOLLOW)
    with os.fdopen(source, "r+b", buffering=0) as old:
        try:
            flock_exclusive(source, nonblocking=True)
        except BlockingIOError:
            return 0
        size = os.fstat(source).st_size
        if size <= full:
            return 0
        now = datetime.now().astimezone()
        folder = logs / now.date().isoformat()
        private_folder(logs)
        private_folder(folder)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_CLOEXEC | O_NOFOLLOW
        kept = folder / f"{now.strftime('%H-%M-%S')}-strata.log"
        copy = os.open(kept, flags, 0o600)
        with os.fdopen(copy, "wb", buffering=0) as new:
            try:
                old.seek(size - full)
                while piece := old.read(_PIECE):  # what comes meanwhile, too
                    new.write(piece)
            except OSError:  # a full disk: the log stays as it is
                with contextlib.suppress(OSError):
                    kept.unlink()
                raise
        old.truncate(0)
        return size
