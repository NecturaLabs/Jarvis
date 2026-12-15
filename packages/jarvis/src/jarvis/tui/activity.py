"""Transient activity and draft rows in the normal terminal buffer."""

from __future__ import annotations

from typing import TYPE_CHECKING

from prompt_toolkit.application import Application, get_app, get_app_session
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, Dimension, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.processors import BeforeInput
from prompt_toolkit.output import create_output
from prompt_toolkit.utils import get_cwidth

from jarvis.tui.console import no_color_enabled, sanitize_terminal
from jarvis.tui.footer import key_parts, metric_parts
from jarvis.tui.frames import FrameOutput, bind_history, configure_escape
from jarvis.tui.transcript import local_clock, preview_lines
from jarvis.tui.viewport import (
    RULE_HEIGHT,
    InlineRows,
    choice_height,
    fit,
    input_style,
    prompt_rule,
    prompt_top,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

    from jarvis.tui.followups import FollowUps
    from jarvis.tui.footer import StatusInfo


type Frame = tuple[str, str, str, str]


def _shared_history() -> bool:
    output = get_app().output
    return isinstance(output, FrameOutput) and output.status is not None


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
        self.clock = local_clock(status.time_format if status else "12h")
        self.buffer = buffer
        self.followups = followups
        self.rendered: tuple[str, int] = ("", 0)
        self.lines: list[str] = []
        self._app: Application[None] | None = None

    def invalidate(self) -> None:
        """Wake the terminal thread for a discrete change between animation frames.

        Raises:
            RuntimeError: The redraw failed while the terminal loop was still available.
        """
        if app := self._app:
            # prompt_toolkit reads its loop again after scheduling the first callback.
            # The terminal can retire the loop between these two worker-thread calls.
            try:
                app.invalidate()
            except RuntimeError:
                loop = app.loop
                if loop is not None and not loop.is_closed():
                    raise

    def _stream(self, width: int) -> list[str]:
        """Share the full live response with the same viewport as committed history."""
        preview, phase, details, _ = self.frame()
        if preview:
            if self.rendered != (preview, width):
                self.lines = preview_lines(preview, width, self.clock)
                self.rendered = preview, width
            rows = [line + "\n" for line in self.lines]
            if rows and not no_color_enabled() and rows[0].startswith("● "):
                rows[0] = "\x1b[36m●\x1b[0m" + rows[0][1:]
        else:
            label = fit(phase + "  " + details, width)
            rows = [(label if no_color_enabled() else f"\x1b[2m{label}\x1b[0m") + "\n"]
        return rows

    def _preview(self) -> FormattedText:
        preview, phase, details, _ = self.frame()
        size = get_app().output.get_size()
        available = choice_height(size.rows)
        output = get_app().output
        if isinstance(output, FrameOutput) and output.offset:
            return FormattedText()
        if available <= 0:
            return FormattedText()
        if not preview:
            gap = "\n" if self.status and self.status.steps and available > 1 else ""
            return FormattedText([("dim", gap + fit(phase + "  " + details, size.columns))])
        if self.rendered != (preview, size.columns):
            self.lines = preview_lines(preview, size.columns, self.clock)
            self.rendered = preview, size.columns
        text = "\n".join(self.lines[-available:])
        gap = "\n" if self.status and self.status.steps and len(self.lines) < available else ""
        if len(self.lines) <= available and text.startswith("● "):
            return FormattedText(
                [("" if no_color_enabled() else "ansicyan", gap + "● "), ("", text[2:])]
            )
        return FormattedText([("", gap + text)])

    def _status(self) -> FormattedText:
        width = get_app().output.get_size().columns
        preview, _, details, _ = self.frame()
        context = ""
        if self.status and self.status.context_pct is not None:
            context = f"CTX {self.status.context_pct}%"
        if len(context) + 5 > width:
            context = ""
        reserved = len(context) + 2 if context else 0
        full = "ESC to interrupt"
        hint_text = full if width >= len(full) + reserved else "ESC"
        spare = width - get_cwidth(hint_text) - 1
        meta = ""
        if preview and not (self.buffer and self.buffer.text):
            for part in details.split(" · "):
                if not part or len(meta) + len(part) + 3 > spare - reserved:
                    break
                meta += " · " + part
        parts = FormattedText([*key_parts(fit(hint_text, width)), ("dim", meta)])
        spare -= len(meta)
        if self.followups and self.buffer is not None:
            hint = self.followups.label(self.buffer.text, spare - reserved - 2)
            if hint:
                pad = spare - get_cwidth(hint) - reserved
                parts.extend(key_parts(" " * pad + hint))
                if context:
                    parts.extend(metric_parts("  " + context))
                return parts
        if tail := self._metrics(spare, context):
            parts.extend(metric_parts(" " * (spare - get_cwidth(tail)) + tail))
        return parts

    def _metrics(self, spare: int, context: str) -> str:
        if not self.status:
            return context
        ci = f"CI {self.status.ci}" if self.status.ci else ""
        if len(ci) + len(context) + 5 > spare:
            ci = ""
        head = "   ".join(value for value in (ci, context) if value)
        room = spare - len(head) - (5 if head else 2)
        return "   ".join(filter(None, (head, self.status.resource_line(room))))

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
            height=Dimension(min=0),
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
                    ConditionalContainer(preview, Condition(lambda: not _shared_history())),
                    Window(height=Dimension(preferred=0)),
                    ConditionalContainer(
                        prompt_top(self.status), Condition(lambda: rows() >= RULE_HEIGHT)
                    ),
                    ConditionalContainer(draft, Condition(lambda: rows() > 1)),
                    ConditionalContainer(prompt_rule(), Condition(lambda: rows() >= RULE_HEIGHT)),
                    Window(FormattedTextControl(self._status), height=1, wrap_lines=False),
                ],
                pinned=True,
            ),
            focused_element=draft if self.buffer is not None else preview,
        )

    def _paste(self, event: KeyPressEvent) -> None:
        if self.buffer is not None:
            text = sanitize_terminal(event.data.replace("\r\n", "\n").replace("\r", "\n"))
            if status := self.status:
                status.media.paste(
                    self.buffer,
                    status,
                    None if event.key_sequence[-1].key == Keys.ControlV else text,
                    lambda value: status.media.pastes.collapse(sanitize_terminal(value)),
                )
            else:
                self.buffer.insert_text(text)
            return
        key = event.key_sequence[-1].key
        if key == Keys.BracketedPaste or not isinstance(key, Keys):
            for char in event.data:
                if char.isprintable():
                    self.key(char)

    def display(self, output: TextIO, ready: Callable[[], bool]) -> None:
        """Yield the terminal when an approval, completed call or final answer is ready."""
        keys = KeyBindings()
        bind_history(keys)
        if self.status and self.buffer is not None:
            self.status.media.bind_backspace(keys)
        if self.followups and self.buffer is not None:
            self.followups.bind(keys, self.buffer, lambda: self.key("\x1b"))

        @keys.add("escape", eager=True)
        @keys.add("c-c")
        @keys.add("c-o")
        @keys.add("backspace", filter=Condition(lambda: self.buffer is None))
        def pressed(event: KeyPressEvent) -> None:
            controls = {Keys.Escape: "\x1b", Keys.ControlC: "\x03", Keys.ControlO: "\x0f"}
            key = event.key_sequence[-1].key
            # Alt+arrow is reported as Escape followed by the arrow. Only
            # the actual Escape key should interrupt the active turn.
            if key != Keys.Escape or event.data == "\x1b" or event.data.startswith("\x1b[27"):
                self.key(controls.get(key, event.data))

        @keys.add(
            "c-v", filter=Condition(lambda: self.buffer is not None and self.status is not None)
        )
        @keys.add(Keys.BracketedPaste)
        @keys.add(Keys.Any, filter=Condition(lambda: self.buffer is None))
        def typed(event: KeyPressEvent) -> None:
            self._paste(event)

        def check(app: Application[None]) -> None:
            if not app.is_done and ready():
                app.exit()

        shared = get_app_session().output
        app = Application[None](
            layout=self._layout(),
            output=shared if isinstance(shared, FrameOutput) else create_output(stdout=output),
            key_bindings=keys,
            mouse_support=isinstance(shared, FrameOutput),
            style=input_style(),
            erase_when_done=True,
            refresh_interval=0.08,
            after_render=check,
        )
        configure_escape(app)
        self._app = app
        if self.status and self.buffer is not None:
            self.status.media.resume_selection(self.buffer)
        self._run(app)
        if self.status and self.buffer is not None and self.buffer.selection_state:
            self.status.media.selection = self.buffer.document

    def _run(self, app: Application[None]) -> None:
        shared = app.output
        extended = isinstance(shared, FrameOutput) and self.followups is not None
        try:
            if extended:
                shared.write_raw("\x1b[>1u")
                shared.flush()
            if isinstance(shared, FrameOutput) and shared.status:
                shared.render_stream = self._stream
            app.run()
        finally:
            if isinstance(shared, FrameOutput) and shared.status:
                shared.render_stream = None
                shared.stream_rows = []
            if extended:
                shared.write_raw("\x1b[<u")
                shared.flush()
            self._app = None
