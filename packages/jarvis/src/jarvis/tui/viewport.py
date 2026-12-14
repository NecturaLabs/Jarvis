"""Allocate inline prompt rows from the terminal's current size on every redraw."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, override

from prompt_toolkit.application import get_app
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Always, Condition, is_done
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.layout import ConditionalContainer, Dimension, FloatContainer, HSplit, Window
from prompt_toolkit.layout.containers import VerticalAlign
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu
from prompt_toolkit.layout.screen import Char, WritePosition
from prompt_toolkit.utils import get_cwidth

from jarvis import __version__
from jarvis.tui.console import no_color_enabled, sanitize_terminal
from jarvis.tui.frames import FrameOutput
from jarvis.tui.transcript import user_turn

if TYPE_CHECKING:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.buffer import CompletionState
    from prompt_toolkit.layout.mouse_handlers import MouseHandlers
    from prompt_toolkit.layout.screen import Screen
    from rich.table import Table

    from jarvis.tui.console import TuiConsole
    from jarvis.tui.footer import StatusInfo


_MARK_COLUMNS = 32
_MENU_GAP_ROWS = 10
PROMPT_ROWS = 4
TITLE_CELLS = 40
_HEADER_ROWS = 12
_FOOTER_ROWS = 2
_META_SPACE = 10


def title_rule(title: str, width: int) -> FormattedText:
    """Leave a visible rule at either side of a single, right-aligned name."""
    name = fit(title, min(TITLE_CELLS, max(0, width - 12)))
    color = "" if no_color_enabled() else "ansimagenta dim"
    if not name:
        return FormattedText([(color, "─" * max(0, width))])
    return FormattedText(
        [(color, "─" * (width - get_cwidth(name) - 4)), ("", " " + name + " "), (color, "──")]
    )


def prompt_top(status: StatusInfo | None) -> Window:
    """Keep the session name in the same place throughout a turn."""

    def label() -> FormattedText:
        return title_rule(status.title if status else "", get_app().output.get_size().columns)

    return Window(FormattedTextControl(label), height=1, wrap_lines=False, always_hide_cursor=True)


def prompt_rule() -> Window:
    """Keep the same divider between the draft and status across turn transitions."""
    style = "" if no_color_enabled() else "ansimagenta dim"
    return Window(char="─", height=1, style=style)


def fit(text: str, width: int) -> str:
    """Clip a single display line by terminal cells, including wide project names."""
    clean = " ".join(sanitize_terminal(text).splitlines()).expandtabs(2)
    if width <= 0:
        return ""
    if get_cwidth(clean) <= width:
        return clean
    used = 0
    for index, char in enumerate(clean):
        used += get_cwidth(char)
        if used >= width:
            return clean[:index] + "…"
    return clean


def suggestions(state: CompletionState | None, width: int, rows: int) -> FormattedText:
    """Keep the selected match in view above the input, dropping descriptions first."""
    result = FormattedText()
    if not state or not state.completions or rows < 1:
        return result
    current = state.complete_index or 0
    start = max(0, min(current - rows + 1, len(state.completions) - rows))
    column = max(14, min(18, width // 4))
    for index, item in enumerate(state.completions[start : start + rows], start):
        active = current == index
        if result:
            result.append(("", "\n"))
        prefix = " \u276f " if active else "   "
        label = fit(item.display_text, width - len(prefix))
        space = column - get_cwidth(label) - len(prefix)
        style = "class:suggestion" if active else ""
        result.append((style, prefix + label))
        if space > 0 and width >= column + _META_SPACE and item.display_meta_text:
            position = (
                f"  {index + 1}/{len(state.completions)}"
                if active and len(state.completions) > rows
                else ""
            )
            meta = item.display_meta_text
            room = width - column - len(position) - 1
            if get_cwidth(meta) > room:
                meta = meta.split(" (")[0]
            desc = fit(meta, room)
            result.append(("" if active else "class:toolbar.dim", " " * space + desc))
            if position:
                result.append(("dim", " " * max(0, room - get_cwidth(desc)) + position))
    return result


class InlineRows(HSplit):
    """Reserve just the live controls. Unused rows otherwise enter scrollback on resize."""

    @override
    def write_to_screen(
        self,
        screen: Screen,
        mouse_handlers: MouseHandlers,
        write_position: WritePosition,
        parent_style: str,
        erase_bg: bool,
        z_index: int | None,
    ) -> None:
        pos = write_position
        height = pos.height
        if self.align != VerticalAlign.BOTTOM:
            height = min(height, self.preferred_height(pos.width, height).preferred)
        elif isinstance(output := get_app().output, FrameOutput) and output.term == "xterm-kitty":
            if get_app().renderer.waiting_for_cpr:
                return
            # With CPR the renderer reserves the space under the transcript.
            # Refill that space after a shrink/grow or a temporary panel.
            if get_app().renderer.height_is_known:
                needed = self.preferred_height(pos.width, height).preferred
                height = output.recover(height, needed)
        area = WritePosition(pos.xpos, pos.ypos, pos.width, height)
        super().write_to_screen(screen, mouse_handlers, area, parent_style, erase_bg, z_index)
        # Kitty clears a marked prompt before reflowing native history on resize.
        if os.environ.get("TERM") == "xterm-kitty":
            row = screen.data_buffer[pos.ypos]
            if row[pos.xpos].char == " ":
                row[pos.xpos] = Char(" ", "class:prompt-start")
            screen.zero_width_escapes[pos.ypos][pos.xpos] += "\x1b]133;A\x1b\\"
            # Kitty retains rows through the hardware cursor on shrink. Leave that
            # cursor at the prompt boundary and draw the caret in the editor cell.
            for window, cursor in screen.cursor_positions.items():
                if cursor.y > pos.ypos:
                    if screen.show_cursor:
                        cells = screen.data_buffer[cursor.y]
                        cell = cells[cursor.x]
                        cells[cursor.x] = Char(cell.char, cell.style + " reverse")
                        screen.show_cursor = False
                    screen.set_cursor_position(window, Point(x=pos.xpos, y=pos.ypos))


class PromptViewport:
    """Keep prompt-toolkit's editor and history while positioning the surrounding rows."""

    def __init__(
        self, session: PromptSession[str], status: StatusInfo, console: TuiConsole
    ) -> None:
        """Bind layout callbacks to one live editor."""
        self.session = session
        self.status = status
        self.welcome = True
        self.console = console
        self.session.app.erase_when_done = True

    def show_reply(self, reply: Table) -> None:
        """Commit once. Kitty reflows full-width padding into otherwise empty rows."""
        with self.console.rich.capture() as capture:
            self.console.rich.print(reply, width=min(104, self._width()))
        with self.console.sync_frame():
            lines = [line.rstrip(" ") for line in capture.get().splitlines()]
            self.console.commit("\n".join(lines) + "\n\n")

    def commit_input(self, raw: str) -> None:
        """Print the full submitted draft once, without suggestions, chrome or expanded pastes."""
        if raw.strip():
            self.console.print(user_turn(raw))

    def attach(self) -> None:
        """Replace floating completion menus with rows that participate in layout."""
        layout = self.session.app.layout
        for node in layout.walk():
            if isinstance(node, FloatContainer):
                node.floats = [
                    f
                    for f in node.floats
                    if not isinstance(f.content, (CompletionsMenu, MultiColumnCompletionsMenu))
                ]
        editor = layout.current_window
        editor.dont_extend_height = Always()
        editor.height = Dimension(min=1)
        visible = ~is_done
        rules = visible & Condition(lambda: self._rows() >= PROMPT_ROWS)
        layout.container = InlineRows(
            [
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self._matches),
                        height=self._menu_height,
                        wrap_lines=False,
                    ),
                    visible & Condition(lambda: self._count() > 0),
                ),
                ConditionalContainer(prompt_top(self.status), rules),
                layout.container,
                ConditionalContainer(prompt_rule(), rules),
                ConditionalContainer(
                    Window(FormattedTextControl(self._footer), height=1, wrap_lines=False),
                    visible & Condition(lambda: self._rows() >= _FOOTER_ROWS),
                ),
            ],
            align=VerticalAlign.BOTTOM,
        )

    def _rows(self) -> int:
        return self.session.app.output.get_size().rows

    def _width(self) -> int:
        return self.session.app.output.get_size().columns

    def _count(self) -> int:
        state = self.session.default_buffer.complete_state
        if not state:
            return 0
        draft = self.session.default_buffer.document
        columns = max(1, self._width() - 2)
        wrapped = sum(1 + get_cwidth(line) // columns for line in draft.lines)
        room = self._rows() - PROMPT_ROWS - wrapped + 1 - int(self._rows() >= _MENU_GAP_ROWS)
        return max(0, min(5, room, len(state.completions)))

    def _menu_height(self) -> int:
        count = self._count()
        return count + int(count > 0 and self._rows() >= _MENU_GAP_ROWS)

    def _matches(self) -> FormattedText:
        return suggestions(self.session.default_buffer.complete_state, self._width(), self._count())

    def _footer(self) -> FormattedText:
        return self.status.session_line(self._width())

    def placeholder(self) -> FormattedText:
        """Keep the first steps visible without expanding the input on narrow windows."""
        help_text = "Ask Jarvis…"
        width = self._width() - 3
        return FormattedText([("dim", help_text if width >= len(help_text) else "")])

    def print_welcome(self) -> None:
        """Keep the banner in native scrollback, outside the editor's resize and exit paints."""
        if self.welcome:
            self.welcome = False
            if self._rows() >= _HEADER_ROWS:
                heading = self._header()
                heading.append(("", "\n\n"))
                self.session.app.print_text(heading)
                if self.console.frames:
                    self.console.frames.history_rows += 4

    def _header(self) -> FormattedText:
        width = self._width()
        model = self.status.model.strip()
        effort = f"{self.status.effort.capitalize()} effort"
        detail = effort if model.casefold() in {"", "jarvis"} else f"{model} · {effort}"
        mark = ("  ▄███▄  ", " ▐█ ▄ █▌ ", "  ▀█▀█▀  ") if width >= _MARK_COLUMNS else ("", "", "")
        room = width - get_cwidth(mark[0])
        name = fit("Jarvis", room)
        return FormattedText(
            [
                ("class:mark", mark[0]),
                ("class:brand", name),
                ("class:toolbar.dim", fit(f" v{__version__}  ·  /help", room - get_cwidth(name))),
                ("class:mark", "\n" + mark[1]),
                ("class:toolbar.dim", fit(detail, room)),
                ("class:mark", "\n" + mark[2]),
                ("class:toolbar.dim", fit(self.status.cwd, room)),
            ]
        )
