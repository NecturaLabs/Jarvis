"""Keep only bounded, re-encoded pictures of what a web request shows in its chat.

The tools of the request hand them over (`host-rs/web/src/toolhost/shown.rs`).
"""

import base64
import binascii
from typing import TypedDict

from jarvis import contract
from jarvis.pictures import Picture, PictureError, prepare

MAX_REPLY_IMAGES = 4
MAX_KEPT_IMAGES = 24
MAX_REPLY_IMAGE_BYTES: int = contract.LIMITS["reply_picture"]["bytes"]
MAX_ENCODED_IMAGE = (MAX_REPLY_IMAGE_BYTES + 2) // 3 * 4
MIMES = frozenset(contract.CHOICES["reply_picture_type"])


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
