"""Transient activity and draft rows in the normal terminal buffer."""

from __future__ import annotations

from typing import TYPE_CHECKING

from prompt_toolkit.application import Application, get_app, get_app_session
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, Dimension, Layout, Window
from prompt_toolkit.layout.containers import VerticalAlign
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.processors import BeforeInput
from prompt_toolkit.output import create_output
from prompt_toolkit.utils import get_cwidth

from jarvis.tui.console import no_color_enabled, sanitize_terminal
from jarvis.tui.frames import FrameOutput
from jarvis.tui.transcript import preview_lines
from jarvis.tui.viewport import PROMPT_ROWS, InlineRows, fit, prompt_rule, prompt_top

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

    from jarvis.tui.followups import FollowUps
    from jarvis.tui.footer import StatusInfo


type Frame = tuple[str, str, str, str]


class Activity:
    """Give preview text the remaining rows after reserving the controls."""

    def __init__(
        self,
        frame: Callable[[], Frame],
        key: Callable[[str], None],
        *,
        status: StatusInfo | None = None,
        buffer: Buffer | None = None,
        followups: FollowUps | None = None,
    ) -> None:
        """Read snapshots and pass keystrokes to the running turn."""
        self.frame = frame
        self.key = key
        self.status = status
        self.buffer = buffer
        self.followups = followups
        self.rendered: tuple[str, int] = ("", 0)
        self.lines: list[str] = []

    def _preview(self) -> FormattedText:
        preview, _, _, _ = self.frame()
        size = get_app().output.get_size()
        available = min(9, size.rows - PROMPT_ROWS)
        if not preview or available <= 0:
            return FormattedText()
        if self.rendered != (preview, size.columns):
            self.lines = preview_lines(preview, size.columns)
            self.rendered = preview, size.columns
        style = "bold" if no_color_enabled() else "bold ansicyan"
        lines = self.lines[-available:]
        if available > 1:
            lines = lines[-(available - 1) :]
            return FormattedText(
                [(style, "● Jarvis"), ("", "".join("\n  " + line for line in lines))]
            )
        return FormattedText([("", "  " + lines[-1])]) if lines else FormattedText()

    def _status(self) -> FormattedText:
        width = get_app().output.get_size().columns
        _, phase, details, _ = self.frame()
        short = " · Esc"
        full = f" ({details} · Esc to interrupt)"
        suffix = full if get_cwidth(phase + full) <= width else short
        title = fit(phase, width - len(suffix))
        parts = FormattedText([("bold", title), ("dim", fit(suffix, width))])
        spare = width - get_cwidth(title + suffix) - 1
        if self.followups and self.buffer is not None:
            hint = self.followups.label(self.buffer.text, spare - 2)
            if hint:
                parts.append(("bold", " " * (spare - get_cwidth(hint)) + hint))
                return parts
        if self.status:
            ci = f"CI {self.status.ci}" if self.status.ci else ""
            if len(ci) + 2 > spare:
                ci = ""
            metrics = self.status.resource_line(spare - len(ci) - 6)
            tail = "   ".join(value for value in (ci, metrics) if value)
            if tail:
                parts.append(("", " " * (spare - get_cwidth(tail)) + tail))
        return parts

    def _draft(self) -> FormattedText:
        width = get_app().output.get_size().columns
        draft = self.frame()[3]
        if get_cwidth(draft) > width - 2:
            draft = "…" + fit(draft[::-1], width - 2).removesuffix("…")[::-1]
        style = "bold" if no_color_enabled() else "ansimagenta bold"
        return FormattedText([(style, fit("\u276f ", width)), ("", fit(draft, width - 2))])

    def _layout(self) -> Layout:
        def rows() -> int:
            return get_app().output.get_size().rows

        preview = Window(
            FormattedTextControl(self._preview),
            wrap_lines=False,
            height=Dimension(min=0, max=9),
            dont_extend_height=True,
            always_hide_cursor=True,
        )
        draft = Window(
            FormattedTextControl(self._draft), height=1, wrap_lines=False, always_hide_cursor=True
        )
        if self.buffer is not None:
            style = "bold" if no_color_enabled() else "ansimagenta bold"
            draft = Window(
                BufferControl(self.buffer, input_processors=[BeforeInput("\u276f ", style=style)]),
                height=1,
                wrap_lines=False,
            )
        return Layout(
            InlineRows(
                [
                    preview,
                    ConditionalContainer(
                        prompt_top(self.status), Condition(lambda: rows() >= PROMPT_ROWS)
                    ),
                    ConditionalContainer(draft, Condition(lambda: rows() > 1)),
                    ConditionalContainer(prompt_rule(), Condition(lambda: rows() >= PROMPT_ROWS)),
                    Window(FormattedTextControl(self._status), height=1, wrap_lines=False),
                ],
                align=VerticalAlign.BOTTOM,
            ),
            focused_element=draft if self.buffer is not None else preview,
        )

    def display(self, output: TextIO, ready: Callable[[], bool]) -> None:
        """Yield the terminal when an approval, completed call or final answer is ready."""
        keys = KeyBindings()
        if self.followups and self.buffer is not None:
            self.followups.bind(keys, self.buffer)

        @keys.add("escape", eager=True)
        @keys.add("c-c")
        @keys.add("c-o")
        @keys.add("backspace", filter=Condition(lambda: self.buffer is None))
        def pressed(event: KeyPressEvent) -> None:
            self.key(event.data)

        @keys.add(Keys.BracketedPaste)
        @keys.add(Keys.Any, filter=Condition(lambda: self.buffer is None))
        def typed(event: KeyPressEvent) -> None:
            if self.buffer is not None:
                self.buffer.insert_text(
                    sanitize_terminal(event.data.replace("\r\n", "\n").replace("\r", "\n"))
                )
                return
            key = event.key_sequence[-1].key
            if key == Keys.BracketedPaste or not isinstance(key, Keys):
                for char in event.data:
                    if char.isprintable():
                        self.key(char)

        def check(app: Application[None]) -> None:
            if not app.is_done and ready():
                app.exit()

        shared = get_app_session().output
        app = Application[None](
            layout=self._layout(),
            output=shared if isinstance(shared, FrameOutput) else create_output(stdout=output),
            key_bindings=keys,
            erase_when_done=True,
            refresh_interval=0.08,
            after_render=check,
        )
        app.run()
