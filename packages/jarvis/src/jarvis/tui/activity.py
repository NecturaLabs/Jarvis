"""Transient activity and draft rows in the normal terminal buffer."""

from __future__ import annotations

from typing import TYPE_CHECKING

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, Dimension, HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import create_output
from rich.cells import chop_cells

from jarvis.tui.console import no_color_enabled, sanitize_terminal
from jarvis.tui.viewport import fit

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

    from prompt_toolkit.key_binding.key_processor import KeyPressEvent


type Frame = tuple[str, str, str, str]
_RULE_ROWS = 4


class Activity:
    """Give preview text the remaining rows after reserving the controls."""

    def __init__(self, frame: Callable[[], Frame], key: Callable[[str], None]) -> None:
        """Read snapshots and pass keystrokes to the running turn."""
        self.frame = frame
        self.key = key

    def _preview(self) -> str:
        preview, _, _, _ = self.frame()
        size = get_app().output.get_size()
        available = min(6, size.rows - _RULE_ROWS)
        if not preview or available <= 0:
            return ""
        text = "● " + sanitize_terminal(preview).expandtabs(2)
        lines = [
            part for line in text.splitlines() for part in chop_cells(line, max(1, size.columns))
        ]
        return "\n".join(lines[-available:])

    def _status(self) -> FormattedText:
        width = get_app().output.get_size().columns
        _, phase, details, _ = self.frame()
        short = " · Esc"
        full = f" ({details} · Esc to interrupt)"
        suffix = full if len(phase + full) <= width else short
        return FormattedText(
            [
                ("bold", fit(phase, width - len(suffix))),
                ("dim", fit(suffix, width)),
            ]
        )

    def _draft(self) -> str:
        width = get_app().output.get_size().columns
        draft = self.frame()[3]
        return fit("\u276f " + draft, width)

    def _layout(self) -> Layout:
        def rows() -> int:
            return get_app().output.get_size().rows

        def rule() -> ConditionalContainer:
            style = "" if no_color_enabled() else "ansimagenta"
            return ConditionalContainer(
                Window(height=1, char="─", style=style), Condition(lambda: rows() >= _RULE_ROWS)
            )

        preview = Window(
            FormattedTextControl(self._preview),
            wrap_lines=False,
            height=Dimension(min=0, max=6),
            dont_extend_height=True,
            always_hide_cursor=True,
        )
        draft = Window(
            FormattedTextControl(self._draft), height=1, wrap_lines=False, always_hide_cursor=True
        )
        return Layout(
            HSplit(
                [
                    preview,
                    Window(height=Dimension(preferred=0)),
                    Window(FormattedTextControl(self._status), height=1, wrap_lines=False),
                    rule(),
                    ConditionalContainer(draft, Condition(lambda: rows() > 1)),
                    rule(),
                ]
            ),
            focused_element=preview,
        )

    def display(self, output: TextIO, ready: Callable[[], bool]) -> None:
        """Yield the terminal when an approval, completed call or final answer is ready."""
        keys = KeyBindings()

        @keys.add("escape", eager=True)
        @keys.add("c-c")
        @keys.add("c-o")
        @keys.add("backspace")
        @keys.add(Keys.Any)
        def pressed(event: KeyPressEvent) -> None:
            for char in event.data:
                self.key(char)

        def check(app: Application[None]) -> None:
            if not app.is_done and ready():
                app.exit()

        app = Application[None](
            layout=self._layout(),
            output=create_output(stdout=output),
            key_bindings=keys,
            erase_when_done=True,
            refresh_interval=0.08,
            after_render=check,
        )
        app.run()
