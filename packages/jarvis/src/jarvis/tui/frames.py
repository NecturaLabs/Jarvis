"""Keep inline terminal transitions atomic until the replacement layout has its height."""

from __future__ import annotations

import os
import re
import sys
from bisect import bisect_left
from contextlib import contextmanager
from typing import TYPE_CHECKING, cast, override

from prompt_toolkit.application import create_app_session, get_app_or_none, get_app_session
from prompt_toolkit.input.vt100_parser import Vt100Parser
from prompt_toolkit.keys import Keys
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.utils import get_cwidth

from jarvis.client.timestamps import format_timing
from jarvis.tui.pointer import Pointer

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import TextIO

    from prompt_toolkit.application import Application
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input.vt100 import Vt100Input
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent
    from prompt_toolkit.mouse_events import MouseEvent

    from jarvis.config import TimeFormat
    from jarvis.tui.footer import StatusInfo


PROMPT_ROWS = 4
SYNC_BEGIN = "\x1b[?2026h"
SYNC_END = "\x1b[?2026l"


_KEY_REPORT = re.compile(r"\x1b\[([0-9]{1,7})(?:;([0-9]{1,3}))?([uABCDHF~])")
_LOCK_FLAGS = 64 | 128
_CTRL_MODIFIER = 5
_LOCKS = (0, 64, 128, 192)
SEND_NOW = {"\x1b[27;5;13~", *(f"\x1b[13;{mask + 5}u" for mask in _LOCKS)}
NEWLINE = {
    "\x1b[27;2;13~",
    "\x1b[27;3;13~",
    *(f"\x1b[13;{mask + mod}u" for mask in _LOCKS for mod in (2, 3)),
}


def windows_terminal() -> bool:
    """Recognize Windows and Windows Terminal under WSL, except inside Kitty."""
    return os.environ.get("TERM") != "xterm-kitty" and (
        sys.platform == "win32" or bool(os.environ.get("WT_SESSION"))
    )


def _kitty_key(code: int, modifier: int) -> Keys:
    if modifier == _CTRL_MODIFIER and ord("a") <= code <= ord("z"):
        return Keys(f"c-{chr(code)}")
    return {
        (27, 1): Keys.Escape,
        (27, 2): Keys.Escape,
        (9, 1): Keys.ControlI,
        (9, 2): Keys.BackTab,
        (127, 1): Keys.ControlH,
        (127, 5): Keys.ControlW,
        (13, 1): Keys.ControlM,
    }.get((code, modifier), Keys.Ignore)


class _TerminalParser(Vt100Parser):
    """Decode Kitty reports as one event, leaving bracketed paste to prompt_toolkit."""

    @override
    def _get_match(self, prefix: str) -> Keys | tuple[Keys, ...] | None:
        if prefix in SEND_NOW or prefix in NEWLINE:
            return Keys.Ignore  # Only the two chat editors opt into modified Enter.
        if not (match := _KEY_REPORT.fullmatch(prefix)):
            return super()._get_match(prefix)
        code, raw, suffix = match.groups()
        # Kitty adds one to the bit mask. Caps and Num Lock don't change a shortcut.
        mod = ((int(raw or "1") - 1) & ~_LOCK_FLAGS) + 1
        if suffix == "u":
            return _kitty_key(int(code), mod)
        if raw is None:
            return super()._get_match(prefix)
        base = (code if suffix == "~" else "") if mod == 1 else f"{code};{mod}"
        return super()._get_match(f"\x1b[{base}{suffix}") or Keys.Ignore


def configure_escape[T](app: Application[T]) -> None:
    """Allow split VT sequences, keeping the longer input timeout over SSH."""
    source = app.input
    # Share one parser across editor handoffs, including a partially received report.
    if hasattr(source, "vt100_parser") and type(source.vt100_parser) is Vt100Parser:
        terminal_input = cast("Vt100Input", source)
        terminal_input.vt100_parser = _TerminalParser(terminal_input.vt100_parser.feed_key_callback)
    if not os.environ.get("SSH_TTY"):
        app.ttimeoutlen = 0.075


def bind_history(keys: KeyBindings) -> None:
    """Page the conversation without changing the draft."""

    @keys.add("pageup")
    @keys.add("pagedown")
    def page(event: KeyPressEvent) -> None:
        output = event.app.output
        if isinstance(output, FrameOutput):
            step = max(1, output.view_rows - 1)
            output.scroll(step if event.key_sequence[-1].key == Keys.PageUp else -step)


_STYLE = re.compile(r"(\x1b\[[0-9;:]*m|\x1b\]8;[^\x1b]*\x1b\\)")


def _wrap_line(line: str, width: int) -> Generator[str]:
    """Split rendered text by terminal cells, keeping SGR styles across page boundaries."""
    if len(line) <= width and line.isascii():
        yield line
        return
    row: list[str] = []
    styles: list[str] = []
    link = ""
    used = 0
    for part in _STYLE.split(line.removesuffix("\n")):
        if part.startswith("\x1b"):
            if part.endswith("m"):
                if part in {"\x1b[0m", "\x1b[m"}:
                    styles.clear()
                else:
                    styles.append(part)
            else:
                link = part if not part.startswith("\x1b]8;;\x1b") else ""
            row.append(part)
            continue
        start = 0
        for index, char in enumerate(part):
            cells = get_cwidth(char)
            if used and used + cells > width:
                yield "".join(row) + part[start:index] + ("\x1b[0m" if styles else "") + "\n"
                row = [link, *styles]
                used, start = 0, index
            used += cells
        row.append(part[start:])
    yield "".join(row) + "\n"


class FrameOutput(Vt100_Output):
    """One output for editor, panels, questions and streaming, including resize erases."""

    pointer: Pointer
    pending = False
    drawing = False
    history_rows = 0
    history_gap = False
    opening: str | None = None
    restored = 0
    status: StatusInfo | None = None
    transcript: list[str] | None = None
    offset = 0
    view_rows = 1
    wrapped: list[str] | None = None
    timing_rows: dict[int, str]
    input_lines: dict[int, bool]
    input_rows: list[tuple[int, bool]]
    wrap_width = 0
    wrapped_count = 0

    @override
    def get_size(self) -> Size:
        """Match prompt_toolkit's native Windows right margin in WSL."""
        size = super().get_size()
        if windows_terminal():
            return size._replace(columns=max(1, size.columns - 1))
        return size

    @override
    def get_default_color_depth(self) -> ColorDepth:
        if self.default_color_depth is None and (
            self.term == "xterm-kitty" or os.environ.get("COLORTERM") in {"truecolor", "24bit"}
        ):
            return ColorDepth.TRUE_COLOR
        return super().get_default_color_depth()

    def start_chat(self, status: StatusInfo) -> None:
        """Keep the current conversation in the live viewport until exit."""
        self.pointer = Pointer()
        self.status = status
        self.transcript = []
        self.input_lines = {}
        self.timing_rows = {}
        self.input_rows = []
        self.wrapped = []
        self.wrapped_count = 0
        self.offset = 0
        self.opening = ""

    def update_times(self, mode: TimeFormat) -> None:
        """Reformat only recorded metric rows, never clock-like text in a conversation."""
        if self.transcript is None:
            return
        for index, old in self.timing_rows.items():
            updated = format_timing(old, mode)
            self.transcript[index] = self.transcript[index].replace(old, updated)
            self.timing_rows[index] = updated
        self.wrapped = None

    def scroll(self, delta: int) -> None:
        """Move through committed lines and stop at either end."""
        if self.transcript is not None:
            end = max(0, len(self.wrapped or self.transcript) - self.view_rows)
            if delta:
                self.pointer.reset()
            self.offset = min(end, max(0, self.offset + delta))

    def mouse(self, event: MouseEvent) -> None:
        """Handle wheel input in the chat area."""
        if event.event_type in {MouseEventType.SCROLL_UP, MouseEventType.SCROLL_DOWN}:
            self.scroll(3 if event.event_type == MouseEventType.SCROLL_UP else -3)
        else:
            self.pointer.handle(event)

    def show_history(self, rows: int) -> None:
        """Cache physical rows until a resize and parse ANSI only for the visible page."""
        if self.transcript is None:
            return
        width = max(1, self.get_size().columns)
        if self.wrap_width != width or self.wrapped is None:
            self.wrap_width = width
            self.wrapped = []
            self.wrapped_count = 0
            self.input_rows = []
        for index in range(self.wrapped_count, len(self.transcript)):
            line = self.transcript[index]
            if index in self.input_lines:
                self.input_rows.append((len(self.wrapped), self.input_lines[index]))
            self.wrapped.extend(_wrap_line(line, width))
        self.wrapped_count = len(self.transcript)
        self.view_rows = max(1, rows)
        self.scroll(0)
        end = len(self.wrapped) - self.offset
        start = max(0, end - self.view_rows)
        page = self.wrapped[start:end]
        # Only submitted prompts can pin. Output that looks like a prompt is still data.
        if self.offset and len(page) > 1 and self.input_rows:
            before = bisect_left(self.input_rows, (start, False))
            if before and (
                before == len(self.input_rows) or self.input_rows[before][0] > start + 1
            ):
                row, question = self.input_rows[before - 1]
                if question:
                    page[0] = self.wrapped[row]
        self.opening = "".join(page)

    def release_opening(self) -> str:
        """Transfer the first screen into scrollback without a width-dependent rule."""
        if self.transcript is not None:
            self.opening = "".join(self.transcript)
            self.transcript = None
            self.status = None
        text = self.opening
        self.opening = None
        return "\n" + text if text else ""

    @override
    def ask_for_cpr(self) -> None:
        self.restored = 0
        super().ask_for_cpr()

    def recover(self, available: int, controls: int) -> int:
        """Pull displaced history back above the editor with Kitty's CSI + T.

        Count only committed Jarvis lines. Wrapped lines can take more space but
        never less, so enlarging a window cannot pull the shell command back.
        """
        if self.term != "xterm-kitty":
            return available
        visible = self.get_size().rows - available
        count = max(0, min(self.history_rows - visible, available - controls))
        if count > self.restored:
            delta = count - self.restored
            self.write_raw(f"\x1b[{delta}+T\x1b[{delta}B")
            self.restored = count
        return max(controls, available - self.restored)

    @override
    def erase_down(self) -> None:
        # A resize and an application handoff both flush an erase before repaint.
        if not self.pending:
            self.write_raw(SYNC_BEGIN)
            self.pending = True
        super().erase_down()

    @override
    def hide_cursor(self) -> None:
        self.drawing = True
        super().hide_cursor()

    @override
    def flush(self) -> None:
        if self.pending and self.drawing:
            app = get_app_or_none()
            if app and not app.is_done and not app.renderer.waiting_for_cpr:
                self.finish()
        self.drawing = False
        super().flush()

    def finish(self) -> None:
        """Always leave synchronized output on exit, even if a render failed."""
        if self.pending:
            self.write_raw(SYNC_END)
            self.pending = False
            super().flush()


@contextmanager
def terminal(stream: TextIO) -> Generator[FrameOutput | None]:
    """Retain the input mode between prompts so arrow sequences never echo as text."""
    if (
        not sys.stdin.isatty()
        or not stream.isatty()
        or os.name != "posix"
        or os.environ.get("TERM") == "dumb"
    ):
        yield None
        return
    output = FrameOutput.from_pty(stream, term=os.environ.get("TERM"))
    if not isinstance(output, FrameOutput):
        yield None
        return
    with (
        create_app_session(input=get_app_session().input, output=output) as session,
        session.input.raw_mode(),
    ):
        try:
            yield output
        finally:
            output.finish()
            stream.write(output.release_opening())
            stream.flush()
