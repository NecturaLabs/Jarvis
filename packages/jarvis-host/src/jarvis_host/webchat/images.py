"""Validated image uploads for web profiles, held outside every sandbox until their message.

A picture is decoded and re-encoded (`jarvis.pictures.prepare`, metadata dropped) when it is
uploaded, then waits in the site's `uploads/<profile>/` folder, which no profile's sandbox
mounts. Sending it takes it out of there: its bytes go to the turn, and the only copy that lasts
is the one the turn's transcript keeps (`transcripts/pictures/`). One not sent within a day is
deleted at the next upload or send of any profile, or when the service starts (`sweep`).
"""

import contextlib
import io
import os
import re
import stat
import time
from typing import TYPE_CHECKING, Final
from uuid import UUID

from PIL import Image

from jarvis import contract
from jarvis.files import write_atomic_bytes
from jarvis.pictures import Picture

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

_LIMITS: Final[dict[str, int]] = contract.LIMITS["picture"]  # `host-rs/web` keeps to them too
MAX_IMAGE_BYTES: int = _LIMITS["bytes"]  # upload cap per picture
MAX_IMAGES_PER_TURN: int = _LIMITS["per_message"]
PENDING_AGE_S: int = _LIMITS["waiting_seconds"]
_IMAGE_ID = re.compile(r"[0-9a-f]{32}")
_EXT_BY_MIME = {"image/png": ".png", "image/jpeg": ".jpg"}
_MIME_BY_EXT = {ext: mime for mime, ext in _EXT_BY_MIME.items()}


_GONE: str = contract.TEXTS["message"]["picture_gone"]


class ImageUploadError(Exception):
    """The image upload could not be validated, stored, or attached to a turn.

    `reattach` says the pictures named for a turn are gone, so the page asks for them again.
    """

    def __init__(self, message: str, *, reattach: bool = False) -> None:
        """Keep the plain-words `message` and whether the pictures must be attached again."""
        super().__init__(message)
        self.reattach = reattach


def image_id(value: object) -> str:
    """Accept only canonical image IDs issued by this service.

    Raises:
        TypeError: the image ID is not text.
        ValueError: the image ID is not a canonical identifier.
    """
    if not isinstance(value, str):
        raise TypeError
    if UUID(value).hex != value:
        raise ValueError
    return value


def uploads_folder(root: Path) -> Path:
    """Return where a profile's uploads wait: beside `profiles/`, outside the profile's mount.

    `root` is the profile's folder, `<state>/profiles/<profile>`.
    """
    return root.parent.parent / "uploads" / root.name


def take_pictures(root: Path, ids: Sequence[str], *, job: Path | None = None) -> list[Picture]:
    """Remove the named pending pictures and return them for one turn.

    Raises:
        ImageUploadError: an image ID is invalid, missing or expired, or there are too many;
            `reattach` is set when a picture is gone.
    """
    if not ids:
        return []
    keys = _dedupe_ids(ids)
    sweep(root.parent.parent)
    pending = uploads_folder(root)
    retained = job.with_suffix(".pictures") if job else None
    if retained is not None:
        _private(retained)
    found = [_source(pending, retained, key) for key in keys]
    taken: list[Picture] = []
    for path in found:
        data = _read_private(path)
        if retained and path.parent != retained:
            write_atomic_bytes(retained / path.name, data, 0o600)
        if path.parent != retained:
            with contextlib.suppress(OSError):
                path.unlink()
        try:
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
        except (OSError, ValueError) as exc:
            msg = "An attached image could not be read. Attach it again."
            raise ImageUploadError(msg, reattach=True) from exc
        taken.append(Picture("image", _MIME_BY_EXT[path.suffix], data, width, height))
    return taken


def _source(pending: Path, retained: Path | None, key: str) -> Path:
    if retained:
        with contextlib.suppress(ImageUploadError):
            return _locate(retained, key)
    return _locate(pending, key)


def _dedupe_ids(ids: Sequence[str]) -> list[str]:
    unique: list[str] = []
    for raw_id in ids:
        if not _IMAGE_ID.fullmatch(raw_id):
            msg = contract.TEXTS["message"]["picture"]
            raise ImageUploadError(msg)
        if raw_id not in unique:
            unique.append(raw_id)
    if len(unique) > MAX_IMAGES_PER_TURN:
        msg = f"Attach at most {MAX_IMAGES_PER_TURN} images per message."
        raise ImageUploadError(msg)
    return unique


def _locate(pending: Path, key: str) -> Path:
    for ext in _MIME_BY_EXT:
        candidate = pending / f"{key}{ext}"
        if not candidate.is_symlink() and candidate.is_file():
            return candidate
    msg = _GONE
    raise ImageUploadError(msg, reattach=True)


def _read_private(path: Path) -> bytes:
    """Read a pending picture without following links.

    Raises:
        ImageUploadError: it is gone, not a regular file, or larger than any upload can be.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        msg = _GONE
        raise ImageUploadError(msg, reattach=True) from exc
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_IMAGE_BYTES:
            msg = "An attached image could not be read. Attach it again."
            raise ImageUploadError(msg, reattach=True)
        return file.read(MAX_IMAGE_BYTES + 1)


def _private(folder: Path) -> None:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)


def sweep(state: Path) -> None:
    """Delete every profile's uploads that waited longer than `PENDING_AGE_S`, and empty folders.

    `state` is the site's state folder, which holds `uploads/`.
    """
    uploads = state / "uploads"
    try:
        folders = [item for item in uploads.iterdir() if item.is_dir() and not item.is_symlink()]
    except OSError:
        return
    cutoff = time.time() - PENDING_AGE_S
    for folder in folders:
        for modified, _, item in _waiting(folder):
            if modified < cutoff:
                with contextlib.suppress(OSError):
                    item.unlink()
        with contextlib.suppress(OSError):
            folder.rmdir()  # only when nothing is left in it


def _waiting(pending: Path) -> list[tuple[float, int, Path]]:
    """Return the pictures waiting in `pending` as (modified, size, path); skip anything else."""
    found: list[tuple[float, int, Path]] = []
    try:
        items = list(pending.iterdir())
    except OSError:
        return found
    for item in items:
        if item.suffix not in _MIME_BY_EXT:
            continue
        try:
            info = item.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            found.append((info.st_mtime, info.st_size, item))
    return found
