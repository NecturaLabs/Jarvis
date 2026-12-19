"""Keep inline terminal transitions atomic until the replacement layout has its height."""

from __future__ import annotations

import os
import re
import sys
from bisect import bisect_left, bisect_right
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
    from collections.abc import Callable, Generator
    from typing import TextIO

    from prompt_toolkit.application import Application
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input.vt100 import Vt100Input
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent
    from prompt_toolkit.mouse_events import MouseEvent
    from prompt_toolkit.output import Output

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

    @keys.add("c-end", eager=True)
    def jump(event: KeyPressEvent) -> None:
        if isinstance(output := event.app.output, FrameOutput):
            output.jump_to_bottom()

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


def _letters(line: str) -> int:
    """Count text without styles or indents, reserving one position per blank row."""
    return max(1, len("".join(_STYLE.sub("", line).split())))


def _row_for_text(lines: list[str], start: int, letters: int) -> int:
    if not letters:
        return start
    for row in range(start, len(lines)):
        letters -= _letters(lines[row])
        if letters < 0:
            return row
        if letters == 0:
            return row + 1
    return start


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
    held_top: int | None = None
    handoff: tuple[int, int, int] | None = None
    view_rows = 1
    wrapped: list[str] | None = None
    timing_rows: dict[int, str]
    input_lines: dict[int, bool]
    input_rows: list[tuple[int, bool]]
    render_stream: Callable[[int], list[str]] | None = None
    stream_rows: list[str]
    previous_stream: list[str]
    anchor: tuple[int, int, int] | None = None
    renderers: dict[int, Callable[[int], str]]
    foldable: set[int]
    toggled: set[int]
    headings: dict[int, int]
    starts: list[int]
    page_start = 0
    prompt_lines: set[int]
    prompt_rows: set[int]
    highlights: set[int]
    expanded = False
    total_rows = 0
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
        self.stream_rows = []
        self.previous_stream = []
        self.anchor = None
        self.renderers = {}
        self.foldable = set()
        self.toggled = set()
        self.headings = {}
        self.starts = []
        self.prompt_lines = set()
        self.prompt_rows = set()
        self.highlights = set()
        self.total_rows = 0
        self.expanded = False
        self.timing_rows = {}
        self.input_rows = []
        self.wrapped = []
        self.wrapped_count = 0
        self.offset = 0
        self.held_top = None
        self.handoff = None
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

    def detail_open(self, index: int) -> bool:
        """An individual click overrides the current Ctrl+O setting."""
        return index in self.foldable and self.expanded != (index in self.toggled)

    def toggle_details(self) -> None:
        """Redraw existing operation groups as well as future ones."""
        self.toggled.clear()
        self.expanded = not self.expanded
        self.wrapped = None

    def jump_to_bottom(self) -> None:
        """Resume automatic scrolling even if the entire conversation currently fits."""
        self.scroll(-max(1, self.offset))

    def scroll(self, delta: int) -> None:
        """Move through committed lines and stop at either end."""
        if self.transcript is not None:
            end = max(0, self.total_rows - self.view_rows)
            if delta:
                self.pointer.reset()
            self.offset = min(end, max(0, self.offset + delta))
            if delta:
                self.anchor = None
                self.held_top = None

    def mouse(self, event: MouseEvent) -> None:
        """Handle wheel input in the chat area."""
        if event.event_type in {MouseEventType.SCROLL_UP, MouseEventType.SCROLL_DOWN}:
            self.scroll(3 if event.event_type == MouseEventType.SCROLL_UP else -3)
            return
        row = event.position.y - self.pointer.top
        visible = 0 <= row < self.view_rows and row not in self.highlights
        if (
            event.event_type == MouseEventType.MOUSE_UP
            and self.pointer.start == (event.position.y, event.position.x)
            and self.pointer.end is None
            and visible
            and (index := self.headings.get(self.page_start + row)) is not None
        ):
            self.pointer.reset()
            self.toggled.symmetric_difference_update({index})
            self.wrapped = None
            return
        self.pointer.handle(event)

    def commit_stream(self) -> None:
        """Move the held word from a transient preview to its permanent Markdown block."""
        if not self.previous_stream or self.transcript is None or self.handoff is not None:
            return
        if not self.offset and self.held_top is None:
            return
        top = self.held_top if self.held_top is not None else self.page_start
        pin = int(0 in self.highlights and top not in self.prompt_rows)
        row = top + pin - len(self.wrapped or [])
        if row < 0:
            return
        if self.anchor and self.anchor[0] == -1:
            _, letters, pin = self.anchor
        else:
            letters = sum(map(_letters, self.previous_stream[:row]))
        self.handoff = len(self.transcript), letters, pin

    def show_history(self, rows: int) -> None:
        """Cache physical rows until a resize and parse ANSI only for the visible page."""
        if self.transcript is None:
            return
        top = self.held_top
        if top is None:
            top = self.total_rows - self.offset - self.view_rows
        width = max(1, self.get_size().columns)
        if self.render_stream:
            self.stream_rows = self.render_stream(width)
            if self.transcript and self.transcript[-1].strip():
                self.stream_rows.insert(0, "\n")
        block = bisect_right(self.starts, top) - 1
        within = top - self.starts[block] if block >= 0 else top
        if self.handoff is not None:
            self._wrap(width, self.transcript)
            self.anchor, self.handoff = self.handoff, None
            index, letters, pin = self.anchor
            top = _row_for_text(self.wrapped or [], self.starts[index], letters) - pin
        elif (
            (self.offset or self.held_top is not None)
            and self.wrap_width != width
            and self.wrapped is not None
        ):
            top = self._reflow(width, top, block, self.transcript)
        else:
            self._wrap(width, self.transcript)
            if block >= 0:
                top = self.starts[block] + within
        self.previous_stream = self.stream_rows
        self._page(rows, top)

    def _reflow(self, width: int, top: int, block: int, transcript: list[str]) -> int:
        """Keep the first visible words, even when a paragraph spans many screenfuls."""
        old = self.wrapped or []
        pin = int(0 in self.highlights and top not in self.prompt_rows)
        streaming = top + pin >= len(old)
        # Keep the original text offset. Recounting from the nearest wrapped
        # row on every resize loses a few words on each round trip.
        key = -1 if streaming else block
        if self.anchor is None or self.anchor[0] != key:
            source = (
                self.previous_stream[: top + pin - len(old)]
                if streaming
                else old[self.starts[block] : top + pin]
            )
            self.anchor = key, sum(map(_letters, source)), pin
        _, letters, pin = self.anchor
        self._wrap(width, transcript)
        current = self.wrapped or []
        if streaming:
            return len(current) + _row_for_text(self.stream_rows, 0, letters) - pin
        return _row_for_text(current, self.starts[block], letters) - pin

    def replace_group(self) -> None:
        """Invalidate only the last group when another related result arrives."""
        if not self.transcript:
            return
        self.transcript.pop()
        if self.wrapped is not None and self.wrapped_count > len(self.transcript):
            del self.wrapped[self.starts.pop() :]
            self.wrapped_count -= 1

    def _wrap(self, width: int, transcript: list[str]) -> None:
        if self.wrap_width != width or self.wrapped is None:
            self.wrap_width = width
            self.wrapped = []
            self.wrapped_count = 0
            self.input_rows = []
            self.prompt_rows = set()
            self.headings = {}
            self.starts = []
        for index in range(self.wrapped_count, len(transcript)):
            line = transcript[index]
            if index in self.input_lines:
                self.input_rows.append((len(self.wrapped), self.input_lines[index]))
            first = len(self.wrapped)
            self.starts.append(first)
            if index in self.foldable:
                self.headings[first] = index
            if render := self.renderers.get(index):
                line = render(width)
            for part in line.splitlines(keepends=True):
                self.wrapped.extend(_wrap_line(part, width))
            if index in self.prompt_lines:
                self.prompt_rows.update(range(first, len(self.wrapped)))
        self.wrapped_count = len(transcript)

    def _page(self, rows: int, top: int) -> None:
        if self.wrapped is None:
            return
        total = len(self.wrapped) + len(self.stream_rows)
        if self.offset or self.held_top is not None:
            # Hold the first visible row while a stream grows or becomes a committed turn.
            self.held_top = top if total <= rows else None
            self.offset = max(1, total - max(1, rows) - top)
        self.total_rows = total
        self.view_rows = max(1, rows)
        self.scroll(0)
        end = total - self.offset
        start = max(0, end - self.view_rows)
        self.page_start = start
        page = self.wrapped[start:end]
        if end > len(self.wrapped):
            page.extend(
                self.stream_rows[max(0, start - len(self.wrapped)) : end - len(self.wrapped)]
            )
        self.highlights = {row - start for row in range(start, end) if row in self.prompt_rows}
        # Only submitted prompts can pin. Output that looks like a prompt is still data.
        if self.offset and len(page) > 1 and self.input_rows:
            before = bisect_left(self.input_rows, (start, False))
            if before and (
                before == len(self.input_rows) or self.input_rows[before][0] > start + 1
            ):
                row, question = self.input_rows[before - 1]
                if question:
                    page[0] = self.wrapped[row]
                    self.highlights.add(0)
        self.opening = "".join(page)

    def release_opening(self) -> str:
        """Transfer the first screen into scrollback without a width-dependent rule."""
        if self.transcript is not None:
            width = max(1, self.get_size().columns)
            # Preserve the submitted question as one logical input in native history.
            self.opening = "".join(
                self.renderers[i](max(width, get_cwidth(line)) if i in self.input_lines else width)
                if i in self.renderers
                else line
                for i, line in enumerate(self.transcript)
            )
            self.transcript = None
            self.status = None
        text = self.opening
        self.opening = None
        return "\n" + text if text else ""

    @override
    def get_rows_below_cursor_position(self) -> int:
        # Chat owns the visible rows from the top. Waiting for a cursor report
        # on every activity handoff makes prompt_toolkit discard wheel events.
        if self.status:
            return self.get_size().rows
        return super().get_rows_below_cursor_position()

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


class _WindowsFrames(FrameOutput):
    """Let prompt_toolkit enable VT processing and reserve the Windows right margin."""

    def __init__(self, stream: TextIO, native: Output) -> None:
        super().__init__(stream, native.get_size, enable_cpr=False)
        self.native = native

    @override
    def get_size(self) -> Size:
        return self.native.get_size()

    @override
    def write_raw(self, data: str) -> None:
        self.native.write_raw(data)

    @override
    def write(self, data: str) -> None:
        self.native.write(data)

    @override
    def erase_down(self) -> None:
        self.native.erase_down()

    @override
    def flush(self) -> None:
        self.native.flush()


@contextmanager
def terminal(stream: TextIO) -> Generator[FrameOutput | None]:
    """Retain the input mode between prompts so arrow sequences never echo as text."""
    if not sys.stdin.isatty() or not stream.isatty() or os.environ.get("TERM") == "dumb":
        yield None
        return
    if sys.platform == "win32":
        native = get_app_session().output
        if not hasattr(native, "vt100_output"):
            yield None
            return
        output = _WindowsFrames(stream, native)
    else:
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
            output.write_raw(output.release_opening())
            output.flush()
