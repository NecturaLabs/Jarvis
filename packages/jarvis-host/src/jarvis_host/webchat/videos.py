"""`watch_video` in the web chat: the worker asks, the server watches.

A profile's worker runs in a sandbox with no speech engine, no graphics card and no way to start
the sandboxes FFmpeg and yt-dlp run in, so its `watch_video` (`media.watch.RELAY`) sends the
call, already allowed by the worker's own checks, to the server as one `{"watch": …}` line, and
waits for the `{"watched": …}` line the server writes back on its input. The server
(`VideoHost`) checks the call again as it would any outside data: a web address, or a file in
that profile's own workspace, opened one name at a time from the workspace following no link. It
watches it here with the same `Watcher`, under the same one-at-a-time lock as Jarvis's own, and
stops it when the turn is stopped. The worker checks the frames it gets back as any picture.
"""

import base64
import binascii
import functools
import json
import logging
import queue
import re
import threading
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from jarvis import logfiles
from jarvis.operations import (
    ArgumentError,
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    current_request,
    request_scope,
    validate_args,
)
from jarvis.pictures import Picture, PictureError, prepare
from jarvis.policy import Origin
from jarvis.web.page import is_one_word
from jarvis_host.media import rustmedia, watch
from jarvis_host.speechproc import backend
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

WORKSPACE = PurePosixPath("/workspace")  # the profile's workspace, as its worker sees it
CHECK_S = 0.5  # how often the worker looks whether its request was stopped while it waits
MAX_ANSWER_TEXT = 200_000
MAX_TURN_VIDEOS = 3  # videos one web chat reply watches
MAX_TURN_WATCH_S = 2 * 3600.0  # the most watching adds to a reply's time
GONE = "the chat's server did not answer, so the video was not watched."
_FRAME_NAME = re.compile(r"frame at [0-9hms]{2,12}\Z")


def ask_server(call: dict[str, Any]) -> None:
    """Write the worker's `{"watch": …}` line, which the server reads."""
    print(json.dumps({"watch": call}), flush=True)


class VideoRelay:
    """The worker's side: hands each call to the server and waits for what it found."""

    def __init__(self, send: Callable[[dict[str, Any]], None] = ask_server) -> None:
        """Send each call with `send`; the answers come through `answer`."""
        super().__init__()
        self._send = send
        self._answers: queue.SimpleQueue[object] = queue.SimpleQueue()
        self._calls = 0

    def answer(self, event: object) -> None:
        """Take the server's answer to a call (None: the server is gone, no answer comes)."""
        self._answers.put(event)

    def watch(self, args: dict[str, Any]) -> Result:
        """Have the server watch `args`, already allowed, and return what it found (`answered`).

        Raises:
            OperationStoppedError: the request was stopped while it waited.
        """
        call = {key: args[key] for key in ("source", "start", "end", "frames") if key in args}
        self._calls += 1
        self._send({"id": self._calls, **call})
        request = current_request()
        while True:
            try:
                answer = self._answers.get(timeout=CHECK_S)
            except queue.Empty:
                if request is not None and request.cancelled():
                    msg = "watching the video was stopped."
                    raise OperationStoppedError(msg) from None
                continue
            # An answer to a call given up on earlier is not this one's.
            if answer is None or (isinstance(answer, dict) and answer.get("id") == self._calls):
                break
        link = urlsplit(str(call["source"])).scheme in {"http", "https"}
        return answered(answer, Origin.WEB if link else Origin.FILE)


def answered(answer: object, origin: Origin) -> Result:
    """Return the server's answer as the call's result, its frames checked again.

    Raises:
        OperationError: the answer is an error, or not one at all.
        OperationRefusedError: the server refused the call.
    """
    if not isinstance(answer, dict):
        raise OperationError(GONE)
    error = answer.get("error")
    if isinstance(error, str) and answer.get("refused") is True:
        raise OperationRefusedError(error[:500])
    if isinstance(error, str):
        raise OperationError(error[:500])
    text, note, looks = answer.get("text"), answer.get("note"), answer.get("looks")
    if not isinstance(text, str) or not isinstance(note, str) or not isinstance(looks, list):
        raise OperationError(GONE)
    frames = []
    for number, look in enumerate(looks[: watch.MAX_FRAMES], start=1):
        frame = _frame(look, number)
        if frame is not None:
            frames.append(frame)
    return Result(text[:MAX_ANSWER_TEXT], origin, looks=tuple(frames), note=note[:500])


def _frame(look: object, number: int) -> Picture | None:
    if not isinstance(look, dict) or not isinstance(look.get("data"), str):
        return None
    name = look.get("name")
    name = name if isinstance(name, str) and _FRAME_NAME.fullmatch(name) else f"frame {number}"
    try:
        data = base64.b64decode(look["data"], validate=True)
        return prepare(data, name, max_side=watch.FRAME_SIDE, drop_metadata=True)
    except binascii.Error, PictureError:
        log.warning("a frame the server sent could not be read as a picture")
        return None


def encoded(result: Result) -> dict[str, Any]:
    """Return a result as the server's `watched` answer."""
    return {
        "text": result.text,
        "note": result.note,
        "looks": [
            {"name": look.name, "data": base64.b64encode(look.data).decode("ascii")}
            for look in result.looks
        ],
    }


class VideoHost:
    """The server's side: watches what a profile's worker asked for, on this PC."""

    def __init__(
        self,
        watcher: Callable[[], watch.Watcher] | None = None,
        classes: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        """Watch with `watcher()`, made for each call, so it hears with the speech settings of now.

        `classes()` are the owner's tool settings (`boundaries.classes`), read when a turn starts.
        """
        super().__init__()
        self._make = watcher or _host_watcher
        self._classes = classes or _owner_classes

    def offered(self) -> bool:
        """Whether the owner leaves `watch_video` on, which then holds for the web chat too."""
        return self._classes().get(watch.NAME) != "deny"

    def answer(
        self, asked: object, workspace: Path, cancelled: Callable[[], bool]
    ) -> dict[str, Any]:
        """Return the `watched` answer to the worker's call `asked` for the profile's `workspace`.

        Each FFmpeg and yt-dlp run stops when `cancelled` turns true.
        """
        number = asked.pop("id", None) if isinstance(asked, dict) else None
        number = number if type(number) is int else None
        return {"id": number, **self._answer(asked, workspace, cancelled)}

    def _answer(
        self, asked: object, workspace: Path, cancelled: Callable[[], bool]
    ) -> dict[str, Any]:
        try:
            watcher = self._make()
            args = validate_args(watcher.operations()[0], asked)
            url, path = _source(str(args["source"]).strip(), workspace)
            # Not the owner's request: a profile's, so no owner-only check passes in it.
            with request_scope(foreign=True, cancelled=cancelled):
                return encoded(watcher.watch_admitted(url, path, args))
        except (ArgumentError, OperationRefusedError) as exc:
            return {"error": str(exc), "refused": True}
        except (OperationError, OperationStoppedError) as exc:
            return {"error": str(exc)}
        except Exception:
            log.exception("a video could not be watched for the web chat")
            return {"error": watch.say("watch", "ended")}


class TurnVideos:
    """One worker turn's video calls on the server: one at a time, each on a thread of its own.

    `write` sends a line to the worker; `cancelled` says the turn was stopped. The time a call
    takes is the turn's waiting (`spent`), not its own time, up to `MAX_TURN_WATCH_S` in all; a
    turn watches at most `MAX_TURN_VIDEOS`. The worker's `VideoRelay` waits for each answer, so a
    second call while one runs is no worker of Jarvis's: it ends the turn (`WorkspaceError`).
    """

    def __init__(
        self,
        host: VideoHost,
        workspace: Path,
        write: Callable[[bytes], None],
        cancelled: Callable[[], bool],
    ) -> None:
        """Watch for the profile whose workspace is `workspace`."""
        super().__init__()
        self._host, self._workspace, self._write = host, workspace, write
        self._cancelled = cancelled
        self._ended = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        # A call is running until its answer is sent: the worker may ask again as soon as it
        # reads it, before the thread that sent it has ended.
        self._watching = False
        self._began: float | None = None
        self._spent = 0.0
        self._calls = 0

    def asked(self, call: object) -> None:
        """Start watching the worker's `call` on a thread of its own.

        Raises:
            WorkspaceError: a call is already running: the worker broke the protocol.
        """
        with self._lock:
            if self._watching:
                raise WorkspaceError
            self._calls += 1
            if self._calls > MAX_TURN_VIDEOS:
                number = call.get("id") if isinstance(call, dict) else None
                msg = f"one reply watches at most {MAX_TURN_VIDEOS} videos; answer from those."
                self._send({"id": number, "error": msg})
                return
            self._began = time.monotonic()
            self._watching = True
            self._thread = threading.Thread(
                target=logfiles.carrying(self._run),
                args=(call,),
                name="jarvis-web-video",
                daemon=True,
            )
            self._thread.start()

    def _run(self, call: object) -> None:
        began = time.monotonic()
        answer: dict[str, Any] = {"error": watch.say("watch", "ended")}
        try:
            answer = self._host.answer(
                call, self._workspace, lambda: self._cancelled() or self._ended.is_set()
            )
        finally:
            with self._lock:  # the watch is done: sending the answer is not the watch's time
                self._spent += time.monotonic() - began
                self._began = None
                self._watching = False
            log.info(
                "a web chat profile's video watch %s in %.0f s (workspace %s)",
                "failed" if "error" in answer else "ended",
                time.monotonic() - began,
                self._workspace.name,
            )
        self._send(answer)

    def _send(self, answer: dict[str, Any]) -> None:
        self._write(json.dumps({"watched": answer}).encode() + b"\n")

    def spent(self) -> float:
        """Return the seconds this turn's calls have taken, a running one's included, capped."""
        with self._lock:
            running = 0.0 if self._began is None else time.monotonic() - self._began
            return min(MAX_TURN_WATCH_S, self._spent + running)

    def end(self) -> None:
        """Stop a call still running: the turn is over."""
        self._ended.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=0.5)  # its runs see the stop within a second and end alone


def _source(source: str, workspace: Path) -> tuple[str, Path | None]:
    """Return the web address, or the file in `workspace`, that `source` names.

    Raises:
        OperationRefusedError: neither a web address nor a path inside the workspace.
    """
    parts = urlsplit(source)
    if parts.scheme in {"http", "https"} and parts.hostname and is_one_word(source):
        return source, None
    path = PurePosixPath(source)
    if not path.is_absolute() or ".." in path.parts or not path.is_relative_to(WORKSPACE):
        msg = "only a web address or a video file in your workspace can be watched."
        raise OperationRefusedError(msg)
    inside = path.relative_to(WORKSPACE)
    if not inside.parts:
        msg = "that is the workspace itself, not a video file."
        raise OperationRefusedError(msg)
    return "", workspace.resolve() / inside  # opened from `/` following no link (`Watcher`)


def _host_watcher() -> watch.Watcher:
    """Return the server's watcher, which hears the sound with the owner's speech settings."""
    from jarvis import config  # ruff: ignore[import-outside-top-level] - only a watch needs the settings

    cfg = config.load()
    engine = functools.cache(lambda: backend.web_engine(cfg, keep=False))

    def refused(_: str) -> Path:
        msg = "the server watches only what the worker allowed."
        raise OperationRefusedError(msg)

    def link_refused(source: str) -> str:
        return str(refused(source))

    return rustmedia.watcher(
        cfg.tools,
        link_refused,
        refused,
        lambda pcm, timeout_s: engine().hear_video(pcm, timeout_s),
        single=lambda _path: True,  # a workspace file's other name may be anywhere
    )


def _owner_classes() -> dict[str, str]:
    from jarvis import config  # ruff: ignore[import-outside-top-level] - read when a turn starts

    return dict(config.load().boundaries.classes)
