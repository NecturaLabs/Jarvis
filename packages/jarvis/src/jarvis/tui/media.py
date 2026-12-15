"""Keep pasted media local to the editable draft until submission."""

from __future__ import annotations

import asyncio
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, override

from prompt_toolkit.filters import Condition, has_selection

from jarvis import pictures
from jarvis.client import gate, project

if TYPE_CHECKING:
    from collections.abc import Callable

    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.document import Document
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

    from jarvis.tui.footer import StatusInfo

_VIDEO = frozenset({".mp4", ".mov", ".m4v", ".webm", ".mkv"})
_LIMIT = 12 * 1024 * 1024
_MAX_IMAGES = 6
_PASTE_LINES = 5
_PASTE_CHARS = 500
PASTE_TOKEN = re.compile(r"\[Pasted text #\d+ \+\d+ lines?\]")


@dataclass(frozen=True, slots=True)
class PastedMessage:
    """One submitted message owns its text even if another mentions its label."""

    display: str
    body: str = field(repr=False)
    markers: dict[str, str] = field(default_factory=dict, repr=False)

    @override
    def __str__(self) -> str:
        """Show only the compact version in the terminal."""
        return self.display


@dataclass
class PasteStore:
    """Keep collapsed text in memory across live and idle editor handoffs."""

    items: dict[str, str] = field(default_factory=dict, repr=False)
    serial: int = 0
    _previous: str = field(default="", repr=False)
    _removed: dict[str, tuple[str, str]] = field(default_factory=dict, repr=False)

    def editing(self, text: str) -> None:
        """Undo and history restore the original immutable draft object.

        An equal string typed later must never recover a removed paste.
        """
        for label in list(self.items):
            if label not in text:
                self._removed[label] = (self._previous, self.items.pop(label))
        for label, (draft, body) in list(self._removed.items()):
            if text is draft:
                self.items[label] = body
                del self._removed[label]
        self._previous = text if self.items else ""

    @staticmethod
    def large(text: str) -> bool:
        """Whether to display a single marker in place of a paste."""
        return len(text) > _PASTE_CHARS or len(text.splitlines()) > _PASTE_LINES

    def collapse(self, text: str) -> str:
        """Create one marker for a large block, leaving short pastes inline."""
        if not self.large(text):
            return text
        self.serial += 1
        count = len(text.splitlines())
        marker = f"[Pasted text #{self.serial} +{count} {'line' if count == 1 else 'lines'}]"
        self.items[marker] = text
        return marker

    def expand(self, text: str) -> str:
        """Resolve only intact markers, once. A pasted block can itself mention a marker."""
        if not self.items:
            return text
        return PASTE_TOKEN.sub(lambda match: self.items.get(match[0], match[0]), text)

    def submit(self, text: str) -> str | PastedMessage:
        """Freeze only the markers present in this submission."""
        expanded = self.expand(text)
        message = PastedMessage(text, expanded, self.items.copy()) if expanded != text else text
        self.clear()
        return message

    def recall(self, text: str | PastedMessage) -> str:
        """Reinstate the draft with its surrounding words editable."""
        if isinstance(text, PastedMessage) and text.markers:
            self.items.update(text.markers)
            return text.display
        return self.collapse(self.deliver(text))

    @staticmethod
    def deliver(text: str | PastedMessage) -> str:
        """Read the original submission without interpreting marker-shaped content."""
        return text.body if isinstance(text, PastedMessage) else text

    def clear(self) -> None:
        """Forget submitted text without reusing old marker numbers."""
        self.items.clear()
        self._removed.clear()
        self._previous = ""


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

    pastes: PasteStore = field(default_factory=PasteStore)
    items: list[Attachment] = field(default_factory=list)
    submitted: tuple[pictures.Picture, ...] = field(default=(), repr=False)
    loading: bool = False
    selection: Document | None = field(default=None, repr=False)
    serial: int = 0

    def resume_selection(self, buf: Buffer) -> None:
        """Transfer only the same draft's active selection to a new editor."""
        saved, self.selection = self.selection, None
        if saved and saved.text == buf.text:
            buf.cursor_position = saved.cursor_position
            buf.selection_state = saved.selection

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
        self.pastes.editing(buf.text)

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
        if buf.selection_state:
            buf.cut_selection()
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
            if buf.selection_state:
                buf.cut_selection()
            buf.insert_text(collapse(text))

    def bind_backspace(self, keys: KeyBindings) -> None:
        """Remove an attachment marker as one editable unit in either editor."""

        @keys.add(
            "backspace",
            filter=~has_selection & Condition(lambda: bool(self.items or self.pastes.items)),
        )
        def remove(event: KeyPressEvent) -> None:
            buf = event.current_buffer
            for label in (*self.pastes.items, *(item.label for item in self.items)):
                if buf.document.text_before_cursor.endswith(label):
                    buf.delete_before_cursor(len(label))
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
