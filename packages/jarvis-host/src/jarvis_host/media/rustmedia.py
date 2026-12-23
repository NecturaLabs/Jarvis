"""Videos through the Rust program `jarvis-tools` (ADR 0076).

The program downloads and watches: it starts the sandboxes, holds what they reach and reads what
they wrote. Python keeps who may ask and for which address or file, how speech becomes text, how a
frame is prepared for the model, who hears that a download has ended, and all of it for when there
is no program.
"""

from __future__ import annotations

import functools
import logging
import os
import queue
import stat
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

from jarvis.operations import OperationError, OperationStoppedError, Result, current_request
from jarvis.pictures import Picture, PictureError, prepare
from jarvis.policy import Origin
from jarvis_host.audioerror import AudioError
from jarvis_host.media import download, watch
from jarvis_host.media.download import Downloads, owner_address
from jarvis_host.media.watch import Watcher

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import AudioConfig
    from jarvis.config_tools import ToolsConfig
    from jarvis.operations import Operation
    from jarvis_host.toolprogram import ToolProgram

log = logging.getLogger(__name__)

SESSION: Final = "media"  # the program keeps nothing between two calls
# Each step has a limit of its own in the program. These are for a program that hangs.
DOWNLOAD_WITHIN_S: Final = download.DEADLINE_S + 600
WATCH_WITHIN_S: Final = 3 * 3600.0
# How long a program that crashed may have had a video that Python then watches from its start.
AGAIN_S: Final = 5.0


class RustDownloads(Downloads):
    """`media_download`, done by the program and by Python where there is none."""

    def __init__(self, program: ToolProgram, **seams: Any) -> None:  # ruff: ignore[any-type] - `Downloads`' own
        """Use `program`; `seams` are those of `Downloads`."""
        super().__init__(**seams)
        self._program = program

    @override
    def _start(self, args: dict[str, Any]) -> Result:
        url = owner_address(args)
        with self._lock:
            if self._busy:  # Python has one, from when there was no program
                raise OperationError(download.say("download", "busy"))
        call = {
            "url": url,
            "audio": args["kind"] == "audio",
            "folder": str(self._folder().absolute()),
            "home": str(Path.home()),
            "sockets": str(self._sockets().absolute()),
        }
        begun: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()
        threading.Thread(
            target=self._through, args=(call, begun), name="jarvis-download", daemon=True
        ).start()
        said = begun.get()
        if said is None:
            return super()._start(args)
        if (failed := said.get("failed")) is not None:
            raise OperationError(failed["text"])
        return Result(said["text"], acted=True, note=said["note"])

    def _through(
        self, call: dict[str, Any], begun: queue.SimpleQueue[dict[str, Any] | None]
    ) -> None:
        """Have the program download, and say how that ended.

        `begun` gets the first word: that it started, why it could not, or None when Python must.
        """
        started = False

        def back(said: dict[str, Any]) -> None:
            nonlocal started
            if said["type"] == "started":
                started = True
                begun.put(said)

        try:
            said = self._program.call(
                "media_download", call, session=SESSION, within=DOWNLOAD_WITHIN_S, back=back
            )
        except Exception:  # what waits for the first word must hear one
            log.exception("a download through the tool program failed")
            said = {}
        if started:
            line = (said or {}).get("line") or download.say("download", "failed")
            self._ended(line)
        else:
            begun.put(said or None)


class RustWatcher(Watcher):
    """`watch_video`, done by the program and by Python where there is none."""

    def __init__(
        self,
        program: ToolProgram,
        admit: Callable[[str], str],
        readable: Callable[[str], Path],
        transcribe: Callable[[bytes, float], str],
        **seams: Any,  # ruff: ignore[any-type] - `Watcher`'s own
    ) -> None:
        """Use `program`; the rest is as for `Watcher`."""
        super().__init__(admit, readable, transcribe, **seams)
        self._program = program

    @override
    def watch_admitted(self, url: str, path: Path | None, args: dict[str, Any]) -> Result:
        shown: list[Picture] = []
        source: dict[str, Any] = (
            {"url": url}
            if path is None
            else {"file": {"path": str(path), "single": self._single(path)}}
        )
        call = {
            "source": source,
            **{key: args.get(key) for key in ("start", "end", "frames")},
            "work": str(self._work().absolute()),
            "lock": str(self._lock().absolute()),
            "sockets": str(self._sockets().absolute()),
        }
        request = current_request()
        began = time.monotonic()
        try:
            said = self._program.call(
                "watch_video",
                call,
                session=SESSION,
                within=WATCH_WITHIN_S,
                back=functools.partial(self._back, shown),
                stopped=request.cancelled if request is not None else None,
            )
        except TimeoutError:
            said = {}
        if not said:  # there is none, or it had the video and ended
            if said is not None and time.monotonic() - began > AGAIN_S:
                raise OperationError(watch.say("watch", "ended"))
            return super().watch_admitted(url, path, args)
        if (failed := said.get("failed")) is not None:
            if failed["kind"] == "stopped":
                raise OperationStoppedError(failed["text"])
            raise OperationError(failed["text"])
        seen = said["seen"]
        origin = Origin.WEB if url else Origin.FILE
        return Result(seen["text"], origin, looks=tuple(shown), note=seen["note"])

    def _back(self, shown: list[Picture], said: dict[str, Any]) -> dict[str, Any] | None:
        """Answer what the program asks: the words in some sound, or whether a frame is one."""
        if said["type"] == "hear":
            return {"words": self._heard(said["piece"])}
        if said["type"] == "show":
            picture = _picture(Path(said["file"]), said["name"])
            if picture is not None:
                shown.append(picture)
            return {"ok": picture is not None}
        return None

    def _heard(self, piece: dict[str, Any]) -> str | None:
        samples = _samples(Path(piece["file"]), piece["first"], piece["end"])
        if samples is None:
            return None
        try:
            words = self._transcribe(samples, piece["limit"])
        except AudioError as exc:  # Voxtype missing, failed or too slow: say so, go on
            log.warning("a piece of a video's sound was not transcribed: %s", exc)
            return None
        if not self._program.can_read(words=words):  # it goes on without them, as above
            log.warning("the words of a piece of a video's sound were not used")
            return None
        return words


def _samples(file: Path, first: int, end: int) -> bytes | None:
    """Return some 16-bit samples, or None when what the sandbox left there is no file."""
    try:
        fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return os.pread(fd, (end - first) * 2, first * 2)
    finally:
        os.close(fd)


def _picture(file: Path, name: str) -> Picture | None:
    data = download.read_regular(file, watch.MAX_FRAME_BYTES)
    if not data:
        return None
    try:
        return prepare(data, name, max_side=watch.FRAME_SIDE, drop_metadata=True)
    except PictureError:
        log.warning("a frame FFmpeg wrote could not be read as a picture")
        return None


def _program(tools: ToolsConfig) -> ToolProgram:
    """Return the program for videos: one of its own.

    A download takes long. A file or a window that hangs ends the program it was asked of, and so
    what else that runs.
    """
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools), "media")


@functools.cache
def _downloads(program: ToolProgram) -> RustDownloads:
    return RustDownloads(program)


def downloads(tools: ToolsConfig) -> Downloads:
    """Return this process's own downloads: one at a time, whichever agent asks."""
    return _downloads(_program(tools)) if tools.media == "rust" else download.SHARED


def watcher(
    tools: ToolsConfig,
    admit: Callable[[str], str],
    readable: Callable[[str], Path],
    transcribe: Callable[[bytes, float], str],
    *,
    single: Callable[[Path], bool] = watch.at_home,
) -> Watcher:
    """Return what watches videos: Python, or the program when the settings choose it."""
    if tools.media != "rust":
        return Watcher(admit, readable, transcribe, single=single)
    return RustWatcher(_program(tools), admit, readable, transcribe, single=single)


def operations(
    tools: ToolsConfig,
    audio: AudioConfig,
    admit: Callable[[str], str],
    readable: Callable[[str], Path],
) -> list[Operation]:
    """Return `media_download` and `watch_video`, over what `admit` and `readable` allow."""
    watching = watcher(tools, admit, readable, watch.transcriber(audio))
    return [*downloads(tools).operations(), *watching.operations()]
