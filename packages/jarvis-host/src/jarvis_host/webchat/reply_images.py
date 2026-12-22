"""Pass only bounded, re-encoded pictures from a web worker to its own chat."""

import base64
import binascii
import json
import os
import re
import stat
from pathlib import Path
from typing import TypedDict

from jarvis import contract, paths
from jarvis.pictures import Picture, PictureError, prepare

MAX_REPLY_IMAGES = 4
MAX_KEPT_IMAGES = 24
MAX_REPLY_IMAGE_BYTES: int = contract.LIMITS["reply_picture"]["bytes"]
_MAX_CACHE_BYTES = 5 * 1024 * 1024
MAX_ENCODED_IMAGE = (MAX_REPLY_IMAGE_BYTES + 2) // 3 * 4
_CACHE_NAME = re.compile(r"[0-9a-f]{24}\.(png|jpg)")
MIMES = frozenset(contract.CHOICES["reply_picture_type"])
_SHOWN_OPS = frozenset({"show_image", "browser_screenshot"})


class ReplyImage(TypedDict):
    """An opaque reference to a picture saved with one turn, not an external URL."""

    id: str
    caption: str


def _caption(raw: object) -> str:
    return (
        "".join(c for c in raw[:300] if c.isprintable()) if isinstance(raw, str) else ""
    ) or "Image from the web"


def _prepare(data: bytes, caption: str) -> Picture | None:
    try:
        # Bound the work as well as the final bytes. Transparent photos can need a second resize.
        for side in (1024, 640, 320):
            picture = prepare(
                data,
                caption,
                max_side=side,
                max_pixels=1024**2,
                max_png_bytes=MAX_REPLY_IMAGE_BYTES,
                drop_metadata=True,
            )
            if len(picture.data) <= MAX_REPLY_IMAGE_BYTES:
                return picture
    except PictureError:
        pass
    return None


def _read_cached(path: Path, folder: Path) -> bytes:
    parent = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return b""
            return source.read(_MAX_CACHE_BYTES + 1)
    finally:
        os.close(parent)


class ShownImages:
    """Emit only successful image or browser screenshot results from the worker's picture cache."""

    def __init__(self) -> None:
        """Start a turn without any pictures."""
        self._seen: set[str] = set()

    def record(self, event: dict[str, object]) -> None:
        """Relay a successful image tool result, not model output or a path supplied in chat."""
        if (
            event.get("event") != "tool_result"
            or event.get("op") not in _SHOWN_OPS
            or event.get("ok") is not True
            or len(self._seen) >= MAX_REPLY_IMAGES
        ):
            return
        raw = event.get("picture")
        if not isinstance(raw, str) or raw in self._seen:
            return
        path = Path(raw)
        folder = paths.chat_pictures_dir()
        if path.parent != folder or not _CACHE_NAME.fullmatch(path.name):
            return
        try:
            data = _read_cached(path, folder)
        except OSError:
            return
        if not 0 < len(data) <= _MAX_CACHE_BYTES:
            return
        if (picture := _prepare(data, _caption(event.get("caption")))) is not None:
            self._seen.add(raw)
            print(
                json.dumps(
                    {
                        "shown_image": base64.b64encode(picture.data).decode("ascii"),
                        "caption": picture.name,
                    }
                ),
                flush=True,
            )


def clean_reply_image(data: object, caption: object) -> Picture | None:
    """Check worker bytes again at the server boundary before keeping or serving them."""
    if not isinstance(data, str) or not 0 < len(data) <= MAX_ENCODED_IMAGE:
        return None
    try:
        decoded = base64.b64decode(data, validate=True)
    except binascii.Error, ValueError:
        return None
    if len(decoded) > MAX_REPLY_IMAGE_BYTES or not decoded.startswith(
        (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")
    ):
        return None
    picture = _prepare(decoded, _caption(caption))
    return picture if picture is not None and picture.mime in MIMES else None
