"""Keep pasted media local to the editable draft until submission."""

from __future__ import annotations

import asyncio
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from prompt_toolkit.filters import Condition

from jarvis import pictures
from jarvis.client import gate, project

if TYPE_CHECKING:
    from collections.abc import Callable

    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

    from jarvis.tui.footer import StatusInfo

_VIDEO = frozenset({".mp4", ".mov", ".m4v", ".webm", ".mkv"})
_LIMIT = 12 * 1024 * 1024
_MAX_IMAGES = 6


@dataclass(frozen=True, slots=True)
class Attachment:
    """Local bytes represented by one editable marker."""

    label: str
    data: bytes = field(repr=False)
    video: bool = False

    @property
    def count(self) -> int:
        """Count image inputs against the per-message limit."""
        return gate.VIDEO_FRAMES if self.video else 1


def owner_words(text: str, images: tuple[pictures.Picture, ...]) -> str:
    """Keep generated marker labels and frame counts out of command permissions."""
    for image in images:
        name, frame, _ = image.name.partition(" frame #")
        label = f"[{name} · {gate.VIDEO_FRAMES} frames]" if frame else f"[{name}]"
        text = text.replace(label, " ")
    return text.strip()


def _prepare(items: list[Attachment]) -> tuple[pictures.Picture, ...]:
    prepared = []
    for item in items:
        frames = gate.video_frames(item.data) if item.video else [item.data]
        for index, frame in enumerate(frames, 1):
            name = item.label[1:-1].partition(" · ")[0]
            if item.video:
                name += f" frame #{index}"
            image = pictures.prepare(frame, name, drop_metadata=True)
            prepared.append(image)
            if sum(len(pic.data) for pic in prepared) > _LIMIT:
                raise ValueError("Images exceed 12 MiB. Remove an attachment.")
    return tuple(prepared)


def _read(path: Path) -> bytes:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    root = Path(path.anchor)
    with project.parent(root, path.relative_to(root)) as parent:
        if parent is None:
            if any(p.is_junction() or p.is_symlink() for p in (*reversed(path.parents), path)):
                raise ValueError("The attachment path changed. Paste the original file.")
            fd = os.open(path, flags)
        else:
            fd = os.open(path.name, flags, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Choose a regular file.")
        return source.read(gate.CLIP_LIMIT + 1)


@dataclass
class MediaDraft:
    """A marker is useful only while its original bytes belong to this draft."""

    items: list[Attachment] = field(default_factory=list)
    submitted: tuple[pictures.Picture, ...] = field(default=(), repr=False)
    loading: bool = False
    serial: int = 0

    def selected(self, text: str) -> list[Attachment]:
        """Use only intact labels, in the order visible in the prompt."""
        return sorted(
            (item for item in self.items if item.label in text),
            key=lambda item: text.index(item.label),
        )

    def discard_removed(self, buf: Buffer) -> None:
        """Discard bytes as soon as their last intact marker leaves the editor."""
        if self.items:
            self.items = self.selected(buf.text)

    def _add(self, buf: Buffer, data: bytes, *, video: bool) -> None:
        self.items = self.selected(buf.text)
        self.serial += 1
        label = (
            f"[Video #{self.serial} · {gate.VIDEO_FRAMES} frames]"
            if video
            else f"[Image #{self.serial}]"
        )
        item = Attachment(label, data, video)
        if sum(m.count for m in self.items) + item.count > _MAX_IMAGES:
            raise ValueError("Up to six images or frames per message.")
        if not video and len(data) > pictures.MAX_FILE_BYTES:
            raise ValueError("Image exceeds 20 MiB.")
        if sum(len(m.data) for m in self.items) + len(data) > gate.CLIP_LIMIT:
            raise ValueError("Attachments exceed 64 MiB.")
        self.items.append(item)
        buf.insert_text(label)

    def paste(
        self,
        buf: Buffer,
        status: StatusInfo,
        text: str | None,
        collapse: Callable[[str], str] = str,
    ) -> None:
        """Read binary clipboard formats on Ctrl+V and single files on terminal paste."""
        try:
            self._insert(buf, text, collapse)
        except OSError:
            status.notice = "Could not read the clipboard or file."
        except ValueError as exc:
            status.notice = str(exc) if type(exc) is ValueError else "Unsupported clipboard data."

    def _insert(self, buf: Buffer, text: str | None, collapse: Callable[[str], str]) -> None:
        if text is None:
            mime, data = gate.clipboard()
            if mime.startswith(("image/", "video/")):
                self._add(buf, data, video=mime.startswith("video/"))
                return
            text = data.decode().replace("\r\n", "\n").replace("\r", "\n")
        path = pictures.pasted_path(text, Path.home(), suffixes=pictures.SUFFIXES | _VIDEO)
        if path:
            self._add(buf, _read(path), video=path.suffix.lower() in _VIDEO)
        elif text:
            buf.insert_text(collapse(text))

    def bind_backspace(self, keys: KeyBindings) -> None:
        """Remove an attachment marker as one editable unit in either editor."""

        @keys.add("backspace", filter=Condition(lambda: bool(self.items)))
        def remove(event: KeyPressEvent) -> None:
            buf = event.current_buffer
            for item in self.items:
                if buf.document.text_before_cursor.endswith(item.label):
                    buf.delete_before_cursor(len(item.label))
                    return
            buf.delete_before_cursor()

    def submit(
        self, event: KeyPressEvent, status: StatusInfo, expand: Callable[[str], str]
    ) -> bool:
        """Validate off the UI thread. Editing or clearing cancels a pending send."""
        buf = event.current_buffer
        draft = buf.text
        selected = self.selected(draft)
        if not selected:
            return False
        if status.vision is False:
            status.notice = "This model cannot read images. Choose another model."
        elif expand(draft).lstrip().startswith(("/", "!")):
            status.notice = "Remove attachments before running a command."
        elif not self.loading:
            self.loading = True
            status.notice = "Preparing attachments…"
            event.app.create_background_task(self._send(buf, draft, selected, status))
        return True

    async def _send(
        self, buf: Buffer, draft: str, items: list[Attachment], status: StatusInfo
    ) -> None:
        try:
            prepared = await asyncio.to_thread(_prepare, items)
            if buf.text == draft and self.selected(draft) == items:
                self.submitted = prepared
                status.notice = ""
                buf.validate_and_handle()
        except (pictures.PictureError, ValueError, OSError) as exc:
            if buf.text == draft:
                status.notice = (
                    str(exc) if not isinstance(exc, OSError) else "Could not prepare attachments."
                )
        finally:
            self.loading = False
