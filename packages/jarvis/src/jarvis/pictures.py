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
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageOps, UnidentifiedImageError

from jarvis.posixutil import O_NOFOLLOW

if TYPE_CHECKING:
    from collections.abc import Iterable

# What Strata's picture reader makes of one picture, at most: Jarvis writes it into the profile it
# serves (`services._vision`). Measured 2026-12-09 (#160, tools/picture_bench.py): 300 and 768
# missed 14-pixel text in a screenshot; 4,096, with the picture at `MAX_SIDE`, read every case
# (a 2560x1440 screenshot is 3,602 tokens, about 8 s on the card's reader).
PICTURE_TOKENS = 4096
PATCH_PIXELS = 32  # one image token covers a square this many pixels wide (16-pixel patches, 2x2)
MAX_SIDE = 2560  # pixels on the longest side: a 1440p screenshot at its own size
MAX_PIXELS = 40_000_000  # refused before decoding: a small file can claim a huge picture
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_PNG_BYTES = 3 * 1024 * 1024  # a picture still larger as PNG is a photo: sent as JPEG
JPEG_QUALITY = 85
FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP")
SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
FORMATS_SAID = "PNG, JPEG, WebP, GIF or BMP"
SHOWN_SIDE = 1024  # a picture shown in the chat: enough for a terminal's width
KEPT_PICTURES = 50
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


def _decoded(data: bytes, name: str, max_pixels: int) -> Image.Image:
    """Return the picture's first frame, decoded, after its size was checked.

    Raises:
        PictureError: not a picture in `FORMATS`, too many pixels, or broken.
    """
    too_large = f"{name} is too large to read (over {max_pixels // 1_000_000} million pixels)"
    try:
        image = Image.open(io.BytesIO(data), formats=FORMATS)
    except Image.DecompressionBombError as exc:  # Pillow's own, larger limit, checked at open
        raise PictureError(too_large) from exc
    except (UnidentifiedImageError, ValueError, OSError) as exc:  # OSError: a header cut short
        msg = f"{name} isn't a picture Jarvis reads ({FORMATS_SAID})"
        raise PictureError(msg) from exc
    width, height = image.size
    if width * height > max_pixels:
        raise PictureError(too_large)
    try:
        image.seek(0)
        image.load()
        upright = ImageOps.exif_transpose(image)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        msg = f"{name} is broken or cut short"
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


def read_file(path: Path, *, max_bytes: int = MAX_FILE_BYTES) -> Picture:
    """Return the picture in the file at `path`, named after the file.

    Raises:
        PictureError: no such file, not a regular file, over `max_bytes`, or not a picture.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError as exc:
        msg = f"There's no file at {path}"
        raise PictureError(msg) from exc
    except OSError as exc:
        msg = f"{path} can't be read: {exc.strerror or type(exc).__name__}"
        raise PictureError(msg) from exc
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        os.close(fd)
        msg = (
            f"{path} is not a file"
            if not stat.S_ISREG(info.st_mode)
            else f"{path.name} is too big to send (over {max_bytes // (1024 * 1024)} MB)"
        )
        raise PictureError(msg)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        msg = f"{path.name} is too big to send (over {max_bytes // (1024 * 1024)} MB)"
        raise PictureError(msg)
    return prepare(data, path.name)


_QUOTES = ("'", '"')


def pasted_path(text: str, home: Path, *, suffixes: frozenset[str] = SUFFIXES) -> Path | None:
    """Return the picture file that pasted or dropped `text` names, or None when it is text.

    A terminal pastes a dropped file as its path, quoted, with its spaces escaped, or as a
    `file://` address; `~/` means `home`. Only one absolute path to an existing picture file is
    a picture. Other text stays in the editor. Linked paths raise `ValueError`.
    """
    value = text.strip()
    if not value or "\n" in value or "\r" in value:
        return None
    if len(value) > 1 and value[0] in _QUOTES and value[-1] == value[0]:
        value = value[1:-1]
    if value.startswith("file://"):
        parts = urlsplit(value)
        if parts.netloc not in {"", "localhost"}:
            return None
        value = unquote(parts.path)
    else:
        value = value.replace("\\ ", " ")
    if value.startswith("~/"):
        value = str(home / value[2:])
    # Reject UNC shares and device paths before even asking the OS for metadata.
    if value.replace("\\", "/").startswith("//"):
        return None
    path = Path(value)
    if not path.is_absolute() or path.suffix.lower() not in suffixes:
        return None
    _check_local_path(path)
    return path if path.is_file(follow_symlinks=False) else None


def _check_local_path(path: Path) -> None:
    # Check each component before descending through a link to another volume.
    for part in (*reversed(path.parents), path):
        if part.is_symlink() or part.is_junction():
            raise ValueError("Paste the original media file instead of a link.")


def newest(folders: Iterable[Path]) -> Path | None:
    """Return the most recently changed picture file directly in `folders`, or None."""
    found: list[tuple[float, Path]] = []
    for folder in folders:
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            if Path(entry.name).suffix.lower() not in SUFFIXES:
                continue
            try:
                if entry.is_file():
                    found.append((entry.stat().st_mtime, Path(entry.path)))
            except OSError:
                continue
    return max(found)[1] if found else None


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
