"""Pictures for the model: read, checked, shrunk and re-encoded before they are sent.

A picture comes from the owner (a file, the clipboard, a screenshot) or from the web. Either
way its bytes are someone else's, so only Pillow's decoders for a few common formats see them,
the pixel count is checked before anything is decoded, and what the model gets is a fresh PNG
(or JPEG, for a photo that stays large) at most `MAX_SIDE` pixels on its longest side. Strata's
picture reader turns each picture into at most `PICTURE_TOKENS` tokens of the model's context.
"""

import base64
import contextlib
import hashlib
import io
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from PIL import Image, ImageOps, UnidentifiedImageError

from jarvis import contract
from jarvis.posixutil import O_NOFOLLOW

# What Strata's picture reader makes of one picture, at most: Jarvis writes it into the profile it
# serves (`services._vision`). Measured 2026-12-09 (#160, tools/picture_bench.py): 300 and 768
# missed 14-pixel text in a screenshot; 4,096, with the picture at `MAX_SIDE`, read every case
# (a 2560x1440 screenshot is 3,602 tokens, about 8 s on the card's reader).
PICTURE_TOKENS: Final[int] = contract.SERVICES["profile"]["picture_tokens"]
PATCH_PIXELS = 32  # one image token covers a square this many pixels wide (16-pixel patches, 2x2)
_LIMITS: Final[dict[str, int]] = contract.LIMITS["picture"]  # `host-rs/web` keeps to them too
_SAID: Final[dict[str, str]] = contract.TEXTS["picture"]
MAX_SIDE: Final[int] = _LIMITS[
    "side"
]  # pixels on the longest side: a 1440p screenshot at its own size
# Refused before decoding: a small file can claim a huge picture.
MAX_PIXELS: Final[int] = _LIMITS["pc_pixels"]
MAX_FILE_BYTES: Final[int] = _LIMITS["pc_file_bytes"]
# A picture still larger as PNG is a photo: sent as JPEG.
MAX_PNG_BYTES: Final[int] = _LIMITS["png_bytes"]
JPEG_QUALITY: Final[int] = _LIMITS["jpeg_quality"]
FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP")
SUFFIXES = frozenset(f".{end}" for end in contract.FILES["pictures"])
MANY_PICTURES_SIDE: Final[int] = _LIMITS["many_side"]  # so eight fit: about 900 tokens each
SHOWN_SIDE: Final[int] = _LIMITS["shown_side"]  # in the chat: enough for a terminal's width
KEPT_PICTURES: Final[int] = _LIMITS["shown_kept"]
_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg"}


def tokens_of(url: str) -> int:
    """Return about how many tokens of the model's context the picture at `url` takes.

    A PNG `data:` address says its size in its first bytes: one token per `PATCH_PIXELS` square,
    at most `PICTURE_TOKENS`. Any other picture counts as the most one can take.
    """
    head = "data:image/png;base64,"
    if not url.startswith(head):
        return PICTURE_TOKENS
    try:
        start = base64.b64decode(url[len(head) : len(head) + 32], validate=False)
    except ValueError:
        return PICTURE_TOKENS
    if len(start) < 24 or not start.startswith(b"\x89PNG\r\n\x1a\n"):  # ruff: ignore[magic-value-comparison] - IHDR's end
        return PICTURE_TOKENS
    width, height = int.from_bytes(start[16:20]), int.from_bytes(start[20:24])
    patches = -(-width // PATCH_PIXELS) * -(-height // PATCH_PIXELS)
    return min(PICTURE_TOKENS, max(1, patches))


class PictureError(Exception):
    """The picture cannot be sent; the message says why in plain words."""


@dataclass(frozen=True, slots=True)
class Picture:
    """A checked picture, ready for the model: its name, media type, bytes and size."""

    name: str
    mime: str
    data: bytes
    width: int
    height: int

    def data_url(self) -> str:
        """Return the picture as a `data:` address, the way the model server takes it."""
        return f"data:{self.mime};base64,{base64.b64encode(self.data).decode('ascii')}"


def from_url(name: str, url: str) -> Picture:
    """Return the picture that one of Jarvis's own programs prepared, from its `data:` address."""
    head, _, body = url.partition(",")
    data = base64.b64decode(body)
    with Image.open(io.BytesIO(data), formats=FORMATS) as image:
        width, height = image.size
    return Picture(name, head.removeprefix("data:").removesuffix(";base64"), data, width, height)


def _decoded(data: bytes, name: str, max_pixels: int) -> Image.Image:
    """Return the picture's first frame, decoded, after its size was checked.

    Raises:
        PictureError: not a picture in `FORMATS`, too many pixels, or broken.
    """
    too_large = _SAID["too_large"].format(name=name, millions=max_pixels // 1_000_000)
    try:
        image = Image.open(io.BytesIO(data), formats=FORMATS)
    except Image.DecompressionBombError as exc:  # Pillow's own, larger limit, checked at open
        raise PictureError(too_large) from exc
    except (UnidentifiedImageError, ValueError, OSError) as exc:  # OSError: a header cut short
        msg = _SAID["unknown"].format(name=name)
        raise PictureError(msg) from exc
    width, height = image.size
    if width * height > max_pixels:
        raise PictureError(too_large)
    try:
        image.seek(0)
        image.load()
        upright = ImageOps.exif_transpose(image)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        msg = _SAID["broken"].format(name=name)
        raise PictureError(msg) from exc
    return upright


def _encode(image: Image.Image, fmt: str) -> bytes:
    buffer = io.BytesIO()
    if fmt == "JPEG":
        image.convert("RGB").save(buffer, "JPEG", quality=JPEG_QUALITY)
    else:
        image.save(buffer, "PNG")
    return buffer.getvalue()


def prepare(  # ruff: ignore[too-many-parameters] - the limits are keyword-only options
    data: bytes,
    name: str,
    *,
    max_side: int = MAX_SIDE,
    max_pixels: int = MAX_PIXELS,
    max_png_bytes: int = MAX_PNG_BYTES,
    drop_metadata: bool = False,
) -> Picture:
    """Return `data` as a picture for the model: upright, shrunk to `max_side`, re-encoded.

    `drop_metadata` leaves out everything but the pixels, among them the colour profile and
    any comment, which can name the device, software or person that made the picture. Bytes
    that are not a picture Jarvis reads, too large a picture or a broken one raise
    `PictureError`.
    """
    image = _decoded(data, name, max_pixels)
    transparent = image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info
    image = image.convert("RGBA" if transparent else "RGB")
    image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    if drop_metadata:
        image.info.clear()  # Pillow writes what `info` holds (a profile, a comment) when it saves
    encoded, mime = _encode(image, "PNG"), "image/png"
    if len(encoded) > max_png_bytes and not transparent:
        encoded, mime = _encode(image, "JPEG"), "image/jpeg"
    return Picture(name, mime, encoded, image.width, image.height)


class PictureCache:
    """The pictures the chat shows: written once, 0600 in a 0700 folder, the newest few kept.

    Each is named after its content, so a picture shown twice is one file. The chat reads only
    files in this folder.
    """

    def __init__(self, folder: Path, keep: int = KEPT_PICTURES) -> None:
        """Keep at most `keep` pictures in `folder`."""
        super().__init__()
        self.folder = folder
        self._keep = keep

    def keep(self, picture: Picture) -> Path:
        """Write `picture` (if it is not there yet), drop the oldest beyond the limit, return it.

        A folder or file that cannot be written raises `OSError`.
        """
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        digest = hashlib.sha256(picture.data).hexdigest()[:24]
        path = self.folder / f"{digest}{_EXTENSIONS.get(picture.mime, '.png')}"
        if path.is_file():
            os.utime(path)
        else:
            temp = path.with_suffix(".part")
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(picture.data)
            temp.replace(path)
        self._prune()
        return path

    def _prune(self) -> None:
        kept = [
            (entry.stat().st_mtime, Path(entry.path))
            for entry in os.scandir(self.folder)
            if Path(entry.name).suffix in _EXTENSIONS.values() and entry.is_file()
        ]
        for _, old in sorted(kept, reverse=True)[self._keep :]:
            with contextlib.suppress(OSError):
                old.unlink()

    def holds(self, path: Path) -> bool:
        """Return whether `path` is a picture file this cache wrote."""
        return path.parent == self.folder and path.suffix in _EXTENSIONS.values() and path.is_file()
