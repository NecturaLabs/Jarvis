"""Allocate inline prompt rows from the terminal's current size on every redraw."""

from __future__ import annotations

from typing import TYPE_CHECKING

from prompt_toolkit.filters import Always, Condition, is_done
from prompt_toolkit.formatted_text import ANSI, FormattedText
from prompt_toolkit.layout import ConditionalContainer, Dimension, FloatContainer, HSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu
from prompt_toolkit.utils import get_cwidth
from rich.text import Text

from jarvis import __version__
from jarvis.tui.console import sanitize_terminal

if TYPE_CHECKING:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.buffer import CompletionState
    from rich.table import Table

    from jarvis.tui.console import TuiConsole
    from jarvis.tui.footer import StatusInfo


_WIDE_COLUMNS = 62
_RULE_ROWS = 4
_HEADER_ROWS = 12
_FOOTER_ROWS = 2
_META_SPACE = 10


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
    column = max(14, min(48, width // 4))
    for index, item in enumerate(state.completions[start : start + rows], start):
        active = current == index
        if result:
            result.append(("", "\n"))
        prefix = " \u276f " if active else "   "
        label = fit(item.display_text, width - len(prefix))
        space = column - get_cwidth(label) - len(prefix)
        style = "class:selected" if active else "class:toolbar.dim"
        result.append((style, prefix + label))
        if space > 0 and width >= column + _META_SPACE and item.display_meta_text:
            result.append((style, " " * space + fit(item.display_meta_text, width - column)))
    return result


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
        self._reply: Table | None = None
        self._rendered = ""
        self._rendered_width = 0

    def show_reply(self, reply: Table) -> None:
        """Keep a short answer in the resizable region until the next prompt is submitted."""
        self._reply = reply
        self._rendered_width = 0
        self._answer()
        if self._rendered.count("\n") + _RULE_ROWS >= self._rows():
            self.commit_reply()
        else:
            self.session.app.erase_when_done = True

    def _answer(self) -> ANSI:
        width = self._width()
        if self._reply is not None and width != self._rendered_width:
            with self.console.rich.capture() as capture:
                self.console.rich.print(self._reply, width=width)
            self._rendered = capture.get().rstrip("\n")
            self._rendered_width = width
        return ANSI(self._rendered)

    def commit_reply(self, raw: str = "") -> None:
        """Commit the full answer and unexpanded draft to native scrollback exactly once."""
        if self._reply is not None:
            self.session.app.erase_when_done = False
            self.console.print(self._reply)
            self._reply = None
            self._rendered = ""
            if raw:
                self.console.print(Text("\u276f " + sanitize_terminal(raw), style="jarvis.user"))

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
        rules = visible & Condition(lambda: self._rows() >= _RULE_ROWS)
        layout.container = HSplit(
            [
                ConditionalContainer(
                    Window(FormattedTextControl(self._header), height=3, wrap_lines=False),
                    Condition(lambda: self.welcome and self._rows() >= _HEADER_ROWS),
                ),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self._answer),
                        dont_extend_height=True,
                        wrap_lines=False,
                    ),
                    Condition(lambda: self._reply is not None),
                ),
                ConditionalContainer(Window(height=Dimension(preferred=0)), visible),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self._matches), height=self._count, wrap_lines=False
                    ),
                    visible & Condition(lambda: self._count() > 0),
                ),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(lambda: self.status.session_line(self._width())),
                        height=1,
                        wrap_lines=False,
                    ),
                    visible & Condition(self._wide),
                ),
                ConditionalContainer(Window(char="─", height=1, style="class:rule"), rules),
                layout.container,
                ConditionalContainer(Window(char="─", height=1, style="class:rule"), rules),
                ConditionalContainer(
                    Window(FormattedTextControl(self._footer), height=1, wrap_lines=False),
                    visible & Condition(lambda: self._rows() >= _FOOTER_ROWS),
                ),
            ]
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
        room = self._rows() - _RULE_ROWS - wrapped + 1
        return max(0, min(5, room, len(state.completions)))

    def _matches(self) -> FormattedText:
        return suggestions(self.session.default_buffer.complete_state, self._width(), self._count())

    def _wide(self) -> bool:
        return self._rows() >= _HEADER_ROWS and self._width() >= _WIDE_COLUMNS

    def _footer(self) -> FormattedText:
        return self.status.toolbar_text(self._width(), separate=self._wide())

    def _header(self) -> FormattedText:
        width = self._width()
        detail = f"{self.status.model} with {self.status.effort} effort"
        return FormattedText(
            [
                ("class:brand", fit(" ◉  Jarvis", width)),
                ("class:toolbar.dim", fit(f" v{__version__}  ·  /help", width - 10)),
                ("class:toolbar.dim", "\n" + fit("    " + detail, width)),
                ("class:toolbar.dim", "\n" + fit("    " + self.status.cwd, width)),
            ]
        )
