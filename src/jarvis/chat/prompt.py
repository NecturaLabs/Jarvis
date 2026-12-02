"""The chat window's input: attached pictures and pastes, the command menu and the input history."""

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from rich.cells import cell_len
from rich.text import Text
from textual.widgets import OptionList, Static

from jarvis.agent import MAX_TRUSTED_PASTE, PICTURES_OFF
from jarvis.chat import commands
from jarvis.chat.clipboard import ClipboardError
from jarvis.chat.requests import ChatRequests
from jarvis.chat.widgets import PointerList, PromptArea
from jarvis.pictures import PictureError, newest, pasted_path, prepare, read_file

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.chat.clipboard import Clip
    from jarvis.pictures import Picture

log = logging.getLogger(__name__)


PASTED_NAME = "pasted picture"  # what a picture from the clipboard is called


class ChatPrompt(ChatRequests):
    """Handles what is typed and pasted before it is sent: pictures, pastes, menu, history."""

    def on_text_area_changed(self, event: PromptArea.Changed) -> None:
        """Open the command menu for a slash, and the shortcuts for a lone question mark."""
        if event.text_area.id != "input":
            return
        value = event.text_area.text
        if not value:
            self._pastes = []
        if self._attached:
            self._show_pictures()
        self._menu(value)

    def _menu(self, value: str) -> None:
        menu = self.query_one("#menu", PointerList)
        found = commands.suggest(value, self._services.model_choices)
        shown = bool(found) and [s.value.strip() for s in found] != [value.strip().lower()]
        if shown:
            menu.show(
                [(s.label, s.about) for s in found],
                ("bright_black", "bright_black"),
                widths=(max(cell_len(every.label) for every in commands.suggest("/")),),
                marks=[s.marked for s in found],
            )
        if menu.display != shown:
            menu.display = shown
            self._tick()
        self.call_after_refresh(self._follow_down)  # the transcript gave the menu its rows

    def _menu_choice(self) -> str | None:
        menu = self.query_one("#menu", OptionList)
        if not menu.display or menu.highlighted is None:
            return None
        found = commands.suggest(self._input().text, self._services.model_choices)
        return found[menu.highlighted].value if menu.highlighted < len(found) else None

    def action_complete(self) -> None:
        """Tab: take the command highlighted in the menu."""
        choice = self._menu_choice()
        if choice is not None:
            self._input().set_text(choice)
            self._menu(choice)

    def on_prompt_area_leave(self, event: PromptArea.Leave) -> None:
        """↑ or ↓ past the input's edge: move in the menu, else through earlier requests."""
        menu = self.query_one("#menu", OptionList)
        if menu.display:
            if event.up:
                menu.action_cursor_up()
            else:
                menu.action_cursor_down()
            return
        if event.up:
            self._older()
        else:
            self._newer()

    def _entries(self) -> list[str]:
        return self._history.entries if self._history is not None else []

    def _older(self) -> None:
        entries = self._entries()
        if self._recall >= len(entries):
            return
        prompt = self._input()
        if self._recall == 0:
            self._draft = prompt.text
            self._draft_pastes = self._pastes
        self._recall += 1
        self._recalled(entries[-self._recall], -self._recall)
        prompt.move_cursor((0, len(prompt.document.lines[0])))

    def _newer(self) -> None:
        if self._recall == 0:
            return
        self._recall -= 1
        if self._recall:
            self._recalled(self._entries()[-self._recall], -self._recall)
            return
        self._pastes = self._draft_pastes
        self._input().set_text(self._draft)

    def _recalled(self, text: str, index: int) -> None:
        """Put an earlier request back in the input, with what was pasted into it then."""
        self._pastes = list(self._history.pasted(index)) if self._history is not None else []
        self._input().set_text(text)

    def _sent_pastes(self, text: str) -> list[str]:
        """Return what was pasted into `text`, once per paste, and forget it.

        When the pastes together are long and one of them was changed in the box after it went
        in, the whole request counts as pasted.
        """
        pieces = [piece for paste in self._pastes if (piece := paste.strip())]
        self._pastes = []
        kept = [piece for piece in pieces if piece in text]
        total = sum(len(piece) for piece in pieces)
        if len(kept) < len(pieces) and total > MAX_TRUSTED_PASTE and len(text) > MAX_TRUSTED_PASTE:
            return [text]
        return kept

    def _sent_pictures(self, text: str) -> list[Picture]:
        """Return the attached pictures whose tag is still in `text`, and let go of them all."""
        pictures = [p for n, p in sorted(self._attached.items()) if self._tag(n) in text]
        self._attached = {}
        self._show_pictures()
        return pictures

    def _show_pictures(self) -> None:
        """List the attached pictures under the input; one whose tag was deleted is dropped."""
        text = self._input().text
        self._attached = {n: p for n, p in self._attached.items() if self._tag(n) in text}
        shown = self.query_one("#pictures", Static)
        lines = Text()
        for number, picture in sorted(self._attached.items()):
            if lines:
                lines.append("\n")
            lines.append(f"{self._tag(number)} ", style="cyan")
            lines.append(f"{picture.name} · {picture.width}x{picture.height}")
        if lines:
            lines.append("\ndelete a tag to leave its picture out", style="dim")
        shown.update(lines)
        shown.display = bool(self._attached)

    def _attach_picture(self, picture: Picture) -> None:
        self._picture_number += 1
        self._attached[self._picture_number] = picture
        self._input().insert_text(f"{self._tag(self._picture_number)} ")
        self._show_pictures()

    def _load_picture(self, load: Callable[[], Picture]) -> None:
        """Read and check a picture off the window's thread, then attach it."""
        if not self._services.pictures:
            self._note(PICTURES_OFF, "warn")
            return

        def run() -> None:
            try:
                picture = load()
            except PictureError as exc:
                self._from_worker(self._note, str(exc), "warn")
            except Exception:  # a picture never ends the window
                log.exception("a picture could not be read")
                self._from_worker(self._note, "That picture couldn't be read.", "warn")
            else:
                self._from_worker(self._attach_picture, picture)

        self.run_worker(run, thread=True, group="picture")

    def action_paste(self) -> None:
        """Ctrl+V: attach a copied picture, or put copied text in, as Claude Code does."""
        paste = self._services.paste
        if paste is None:
            self._note("Pasting from the clipboard isn't set up here.", "warn")
            return

        def run() -> None:
            try:
                clip = paste()
            except ClipboardError as exc:
                self._from_worker(self._note, str(exc), "warn")
            else:
                self._from_worker(self._pasted_clip, clip)

        self.run_worker(run, thread=True, group="paste", exclusive=True)

    def _pasted_clip(self, clip: Clip) -> None:
        if not clip:
            self._note("Nothing is copied.", "warn")
        elif clip.image:
            data = clip.image
            self._load_picture(lambda: prepare(data, PASTED_NAME))
        else:
            self._pasted_text(clip.text)

    def on_prompt_area_pasted(self, event: PromptArea.Pasted) -> None:
        """The terminal's paste: a dropped picture file is attached, anything else typed in."""
        self._pasted_text(event.text)

    def _pasted_text(self, text: str) -> None:
        path = pasted_path(text, self._services.home) if self._services.pictures else None
        if path is None:
            self._input().insert_text(text)
            self._pastes.append(text)
            return
        self._load_picture(lambda: read_file(path))

    def _image_command(self, argument: str) -> None:
        """`/image [path]`: attach that picture file, or the newest screenshot."""
        if argument:
            value = argument.strip("'\"")
            home = self._services.home
            path = home / value[2:] if value.startswith("~/") else Path(value)
            self._load_picture(lambda: read_file(path))
            return
        folders = self._services.screenshots
        shot = newest(folders)
        if shot is None:
            where = ", ".join(str(folder) for folder in folders) or "no screenshot folder"
            self._note(f"No screenshot in {where}; name a file: /image ~/Pictures/shot.png", "warn")
            return
        self._load_picture(lambda: read_file(shot))
