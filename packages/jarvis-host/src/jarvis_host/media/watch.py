"""Watch a video for the model: its transcript, frames it sees as pictures, and its facts.

`watch_video` takes a web address of a video, or a video file on the PC, and gives the model what
the video says (a transcript, marked every few minutes), several frames spread across it (or
across the part asked about), each a picture of its own the model sees next (`Result.looks`),
and its facts: length, and for a link the title, channel, upload date and counts. Nothing plays,
no window opens, and every file it makes is in a private folder removed when the call ends.

`jarvis-tools` watches (ADR 0076): it starts the sandboxes of yt-dlp, FFprobe and FFmpeg, holds
what they reach, opens a file once and reads what they wrote. Without the program nothing is
watched, and the tool says so.

Here is who may ask and for what. A link is admitted as `web_read` admits one (any public address,
ADR 0053). A file must be readable under `[files]` (`Boundary.readable`). Only the owner's own
request starts one (not PC audio without their grant). The speech is transcribed here, a piece at a
time as the program asks, by the owner's speech server, or by Voxtype with Jarvis's own config
file, and each frame is prepared for the model.

Everything that comes back was made by anyone: the transcript and facts are outside text (web or
file), the frames outside pictures. In the web chat, whose sandbox has no speech engine and no
graphics card, the call is relayed to the server, which watches it here (`RELAY`).
"""

from __future__ import annotations

import functools
import logging
import os
import stat
import time
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from jarvis import paths
from jarvis.files import write_atomic
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    current_request,
)
from jarvis.pictures import Picture, PictureError, prepare
from jarvis.policy import Origin
from jarvis.web.page import is_one_word
from jarvis_host.audioerror import AudioError
from jarvis_host.media.download import LIMITS, SESSION, program_of, read_regular, say
from jarvis_host.pc.ownerrequest import refuse_unless_owner

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import AudioConfig
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

log = logging.getLogger(__name__)


NAME = "watch_video"
MAX_FRAMES: Final[int] = LIMITS["most_frames"]
# pixels on a frame's longest side, as the model sees it: 720p's own
FRAME_SIDE: Final[int] = LIMITS["frame_side"]
MAX_FRAME_BYTES: Final[int] = LIMITS["frame_bytes"]
# Each step has a limit of its own in the program. This is for a program that hangs.
WITHIN_S: Final = 3 * 3600.0
VOXTYPE_SETTINGS = "voxtype-video.toml"
LOCK_FILE = ".watching"  # in the work folder: one video at a time in all of Jarvis on this PC
RELAY: Callable[[dict[str, Any]], Result] | None = None  # set by the web chat worker only
NOT_WATCHED = say("watch", "not_one_to_watch")


def at_home(path: Path) -> bool:
    """Return whether a file is one of the user's own."""
    return path.is_relative_to(Path.home())


class Watcher:
    """The `watch_video` operation. The program watches one video at a time."""

    def __init__(  # ruff: ignore[too-many-parameters] - its two checks, the speech, and where it works
        self,
        program: ToolProgram,
        admit: Callable[[str], str],
        readable: Callable[[str], Path],
        transcribe: Callable[[bytes, float], str],
        *,
        work: Callable[[], Path] = lambda: paths.state_dir() / "video",
        lock: Callable[[], Path] = lambda: paths.live_state_dir() / "video" / LOCK_FILE,
        single: Callable[[Path], bool] = at_home,
        sockets: Callable[[], Path] = paths.runtime_dir,
    ) -> None:
        """Watch what `admit` (an address) or `readable` (a path) allows; `transcribe` hears it.

        `transcribe(pcm, timeout_s)` returns what a piece of 16 kHz sound says. `lock` is the
        file one watch at a time holds: the live profile's, whatever profile this process runs
        in, so Jarvis in either profile and the web chat's server share it. `single(path)` says
        whether a file with a second name on disk (a hard link) is refused, as `read_file` does
        under home.
        """
        super().__init__()
        self._program = program
        self._admit = admit
        self._readable = readable
        self._transcribe = transcribe
        self._work = work
        self._lock = lock
        self._single = single
        self._sockets = sockets

    def watch(self, args: dict[str, Any]) -> Result:
        """Watch the video `args["source"]` names and return what it says and shows.

        Raises:
            OperationRefusedError: not the owner's own request, or not a web address or a path.
        """
        source = str(args["source"]).strip()
        link = urlsplit(source).scheme in {"http", "https"}
        if ("://" in source and not link) or (link and not is_one_word(source)):
            raise OperationRefusedError(NOT_WATCHED)
        # A download and minutes of the PC's time: only for the owner, never PC audio alone.
        refuse_unless_owner(
            current_request(), say("watch", "action"), allow_delegated=True, allow_scheduled=True
        )
        url = self._admit(source) if link else ""
        if not is_one_word(url):  # it may be written as it was met before
            raise OperationRefusedError(NOT_WATCHED)
        path = None if link else self._readable(source)
        began = time.monotonic()
        try:
            if RELAY is not None:  # the web chat's worker: its server watches it
                return RELAY({**args, "source": url or str(path)})
            return self.watch_admitted(url, path, args)
        finally:
            request = current_request()
            if request is not None:
                # Watching takes as long as the video needs, not the request's own time.
                request.waited(time.monotonic() - began)

    def watch_admitted(self, url: str, path: Path | None, args: dict[str, Any]) -> Result:
        """Watch the link `url` or the file at `path`, both already allowed.

        Raises:
            OperationError: another video is being watched, or this one could not be.
            OperationStoppedError: the request was stopped.
        """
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
        try:
            said = self._program.call(
                "watch_video",
                call,
                session=SESSION,
                within=WITHIN_S,
                back=functools.partial(self._back, shown),
                stopped=request.cancelled if request is not None else None,
            )
        except TimeoutError:
            said = None
        if not said:
            raise OperationError(say("watch", "ended"))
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

    def operations(self) -> list[Operation]:
        """Return `watch_video`."""
        return [
            Operation.of(
                "watch_video",
                self.watch,
                spoken_summary=lambda args: say(
                    "watch",
                    "does",
                    site=urlsplit(str(args.get("source", ""))).hostname or say("watch", "that"),
                ),
            )
        ]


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
    data = read_regular(file, MAX_FRAME_BYTES)
    if not data:
        return None
    try:
        return prepare(data, name, max_side=FRAME_SIDE, drop_metadata=True)
    except PictureError:
        log.warning("a frame FFmpeg wrote could not be read as a picture")
        return None


def transcriber(audio: AudioConfig) -> Callable[[bytes, float], str]:
    """Return what transcribes a video's sound; the audio stack loads with the first sound."""
    made = cache(lambda: _transcriber(audio))

    def heard(pcm: bytes, timeout_s: float) -> str:
        return made()(pcm, timeout_s)

    return heard


def _transcriber(audio: AudioConfig) -> Callable[[bytes, float], str]:
    """Return what transcribes a video's sound: the owner's speech server when set, else Voxtype.

    A video may be in any language, so Whisper detects it. Voxtype runs on Jarvis's own config for
    videos: the voice's, without the short window (a piece is a minute long) and with no language
    list. It keeps off the graphics card when the model does not fit beside the local one
    (`cardroom`).
    """
    import numpy as np  # ruff: ignore[import-outside-top-level] - only a watched video needs it

    from jarvis_host.audio import cardroom, model_file, transcribe, voxtype_settings  # ruff: ignore[import-outside-top-level] - loads the audio stack only when a video is watched
    from jarvis_host.audio.speechserver import speech_server  # ruff: ignore[import-outside-top-level] - as above

    server = speech_server(audio.speech_server)
    if server is not None:
        return lambda pcm, _timeout_s: server.transcribe(
            np.frombuffer(pcm, dtype="<i2").astype(np.int16)
        )
    settings = paths.config_dir() / VOXTYPE_SETTINGS
    engine, model = audio.transcribe_engine, audio.transcribe_model
    file = model_file(engine, model)

    def heard(pcm: bytes, timeout_s: float) -> str:
        text = voxtype_settings(
            audio.transcribe_threads,
            short_window=False,
            engine=engine,
            model=model,
            backend=audio.transcribe_backend,
        )
        settings.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_atomic(settings, text, 0o600)
        return transcribe(
            np.frombuffer(pcm, dtype="<i2").astype(np.int16),
            engine,
            model,
            timeout_s=timeout_s,
            settings=settings,
            hide_card=engine in cardroom.WHISPER and not cardroom.on_card(engine, file),
        )

    return heard


def watcher(
    tools: ToolsConfig,
    admit: Callable[[str], str],
    readable: Callable[[str], Path],
    transcribe: Callable[[bytes, float], str],
    *,
    single: Callable[[Path], bool] = at_home,
) -> Watcher:
    """Return what watches videos with the program that the settings name."""
    return Watcher(program_of(tools), admit, readable, transcribe, single=single)
