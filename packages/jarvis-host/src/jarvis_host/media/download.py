"""Download one video, or its sound, from an address the owner gave (`media_download`).

`jarvis-tools` downloads (ADR 0076): `yt-dlp` as a job of its own that the request does not wait
for, in a sandbox that reaches public addresses only, through a proxy of the job's own. The call
says it started, and the line saying how it ended is said by the voice service (`tell`, its
notices) or, in the chat window, shown there. One job runs at a time in each process;
`jarvisctl -p` does not offer it (`offers`): it exits before a download ends.

Here is who may ask, and for which address: one the owner wrote or said in their own words of the
request, never one from a page, a file or PC audio. Without the program nothing is downloaded, and
the tool says so. A program that answers the voice service's requests itself (`[agent] program`)
decides and downloads the same way (`host-rs/agent/src/groups/media.rs`); only how it ended is
told here.
"""

from __future__ import annotations

import functools
import logging
import os
import queue
import stat
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from jarvis import contract, paths
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis.web.page import is_one_word
from jarvis_host import announce
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.workspace import SANDBOX_WORKSPACE
from jarvis_host.web.ops import written_addresses

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

log = logging.getLogger(__name__)

SESSION: Final = "media"  # the program keeps nothing between two calls
FOLDER = Path("~/Downloads")
SANDBOX_FOLDER = Path(SANDBOX_WORKSPACE) / "Downloads"  # the sandbox profile's own (ADR 0043)
LIMITS: Final[dict[str, Any]] = contract.MEDIA["limits"]
# The program ends a download by its own limit. This is for a program that hangs.
WITHIN_S: Final[float] = LIMITS["download_s"] + 600
# How a file that sandboxed code made is opened: no link is followed and no pipe waited for.
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def say(about: str, name: str, /, **fill: object) -> str:
    """Return the words for `name`, with each `{key}` filled in."""
    words: str = contract.MEDIA["said"][about][name]
    return words.format(**fill)


def downloads_folder() -> Path:
    """Return where downloads go: `~/Downloads`, or the sandbox profile's own folder."""
    sandbox = paths.profile() == paths.SANDBOX
    return (SANDBOX_FOLDER if sandbox else FOLDER).expanduser()


def read_regular(path: Path, limit: int) -> bytes | None:
    """Return a file that sandboxed code wrote, or None when it is a link, a pipe or too large."""
    try:
        fd = os.open(path, _READ)
    except OSError:
        return None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as handle:
        return handle.read(limit)


def owner_address(args: dict[str, Any]) -> str:
    """Return the address to download, if the owner gave it in their own words of this request.

    Raises:
        OperationRefusedError: the request is not surely the owner's own, or the address is not
            in their words.
    """
    request = refuse_unless_owner(
        current_request(),
        say("download", "action"),
        allowed_outside=frozenset(),
        allow_overlap=False,
    )
    url = str(args["url"]).strip()
    given = is_one_word(url) and url in written_addresses(request)
    if urlsplit(url).scheme not in {"http", "https"} or not given:
        raise OperationRefusedError(say("download", "not_given"))
    return url


class Downloads:
    """The `media_download` operation. The program runs one download at a time."""

    def __init__(
        self,
        program: ToolProgram,
        folder: Callable[[], Path] = downloads_folder,
        *,
        tell: Callable[[str], None] | None = None,
        sockets: Callable[[], Path] = paths.runtime_dir,
    ) -> None:
        """Download into `folder()`; `tell` hears how each job ended, else it is announced."""
        super().__init__()
        self._program = program
        self._folder = folder
        self._tell = tell
        self._sockets = sockets  # a short path: a Unix socket's may be at most 107 bytes

    def speak_with(self, tell: Callable[[str], None]) -> None:
        """Pass the line saying how a job ended to `tell` from now on (a front end's own way)."""
        self._tell = tell

    def _start(self, args: dict[str, Any]) -> Result:
        call = {
            "url": owner_address(args),
            "audio": args["kind"] == "audio",
            "folder": str(self._folder().absolute()),
            "home": str(Path.home()),
            "sockets": str(self._sockets().absolute()),
        }
        begun: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
        threading.Thread(
            target=self._through, args=(call, begun), name="jarvis-download", daemon=True
        ).start()
        said = begun.get()
        if (failed := said.get("failed")) is not None:
            raise OperationError(failed["text"])
        return Result(said["text"], acted=True, note=said["note"])

    def _through(self, call: dict[str, Any], begun: queue.SimpleQueue[dict[str, Any]]) -> None:
        """Have the program download, and say how that ended.

        `begun` gets the first word: that it started, or why it could not.
        """
        started = False

        def back(said: dict[str, Any]) -> None:
            nonlocal started
            if said["type"] == "started":
                started = True
                begun.put(said)

        try:
            said = self._program.call(
                "media_download", call, session=SESSION, within=WITHIN_S, back=back
            )
        except Exception:  # what waits for the first word must hear one
            log.exception("a download through the tool program failed")
            said = None
        if started:
            self.tell((said or {}).get("line") or say("download", "failed"))
        else:
            begun.put(said or {"failed": {"text": say("download", "failed")}})

    def tell(self, line: str) -> None:
        """Say how a download ended."""
        if self._tell is None:
            announce.publish(line, announce.PROCESS)
        else:
            self._tell(line)  # the voice service says it, and announces it as it does

    def operations(self) -> Sequence[Operation]:
        """Return `media_download`."""
        return (
            Operation.of(
                "media_download",
                self._start,
                spoken_summary=lambda args: say(
                    "download",
                    "does",
                    kind=args.get("kind", "video"),
                    site=urlsplit(str(args.get("url", ""))).hostname or say("download", "that"),
                ),
            ),
        )


def program_of(tools: ToolsConfig) -> ToolProgram:
    """Return the program for videos: one of its own.

    A download takes long. A file or a window that hangs ends the program it was asked of, and so
    what else that runs.
    """
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools), "media")


@functools.cache
def _downloads(program: ToolProgram) -> Downloads:
    return Downloads(program)


def downloads(tools: ToolsConfig) -> Downloads:
    """Return this process's own downloads, whichever agent asks."""
    return _downloads(program_of(tools))
