"""`watch_video` in the web chat: the tools of a request ask, the server watches.

They run in a sandbox with no speech engine, no graphics card and no way to start the sandboxes
that FFmpeg and yt-dlp run in. So `jarvis-web tools` sends a call that it allowed as one
`{"watch": …}` line and waits for the `{"watched": …}` line that comes back
(`host-rs/agent/src/groups/media.rs`). The server (`VideoHost`) checks the call again as it would
any outside data: a web address, or a file in that profile's own workspace, opened one name at a
time from the workspace following no link. It watches it with the same `Watcher` as Jarvis's own
tool, under the same one-at-a-time lock, and stops it when the turn is stopped.
"""

import base64
import functools
import logging
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from jarvis.operations import (
    ArgumentError,
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    request_scope,
    validate_args,
)
from jarvis.web.page import is_one_word
from jarvis_host.media import watch
from jarvis_host.speechproc import client

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

WORKSPACE = PurePosixPath("/workspace")  # the profile's workspace, as its tools see it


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
    engine = functools.cache(lambda: client.web_engine(cfg, keep=False))

    def refused(_: str) -> Path:
        msg = "the server watches only what the worker allowed."
        raise OperationRefusedError(msg)

    def link_refused(source: str) -> str:
        return str(refused(source))

    return watch.watcher(
        cfg.tools,
        link_refused,
        refused,
        lambda pcm, timeout_s: engine().hear_video(pcm, timeout_s),
        single=lambda _path: True,  # a workspace file's other name may be anywhere
    )


def _owner_classes() -> dict[str, str]:
    from jarvis import config  # ruff: ignore[import-outside-top-level] - read when a turn starts

    return dict(config.load().boundaries.classes)
