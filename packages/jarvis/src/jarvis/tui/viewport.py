"""Allocate inline prompt rows from the terminal's current size on every redraw."""

from __future__ import annotations

import os
import re
from dataclasses import replace
from functools import lru_cache
from itertools import groupby
from operator import itemgetter
from typing import TYPE_CHECKING, override

from prompt_toolkit.application import get_app, get_app_session
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Always, Condition, is_done
from prompt_toolkit.formatted_text import ANSI, FormattedText, to_formatted_text
from prompt_toolkit.layout import (
    ConditionalContainer,
    Dimension,
    FloatContainer,
    HSplit,
    Layout,
    Window,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu
from prompt_toolkit.layout.screen import Char, WritePosition
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth
from rich.text import Text

from jarvis import __version__
from jarvis.client import build_info
from jarvis.tui.console import no_color_enabled, sanitize_terminal
from jarvis.tui.frames import PROMPT_ROWS, FrameOutput, windows_terminal
from jarvis.tui.transcript import Turn, print_prompt

if TYPE_CHECKING:
    from collections.abc import Sequence

    from prompt_toolkit import PromptSession
    from prompt_toolkit.buffer import CompletionState
    from prompt_toolkit.layout.containers import AnyContainer
    from prompt_toolkit.layout.mouse_handlers import MouseHandlers
    from prompt_toolkit.layout.screen import Screen
    from rich.console import RenderableType

    from jarvis.tui.console import TuiConsole
    from jarvis.tui.footer import StatusInfo


_MARK_COLUMNS = 38
_MENU_GAP_ROWS = 10
TITLE_CELLS = 40
_HEADER_ROWS = 12
_BANNER_HEIGHT = 4
_FOOTER_ROWS = 2
RULE_HEIGHT = PROMPT_ROWS + 2
_META_SPACE = 10


_INPUT_STYLE = Style.from_dict(
    {
        "bottom-toolbar": "noreverse",
        "toolbar.dim": "dim",
        "toolbar.rec": "ansired bold",
        "toolbar.warn": "ansiyellow",
        "toolbar.ok": "ansigreen",
        "toolbar.mode": "dim",
        "prompt": "ansimagenta bold",
        "suggestion": "ansicyan bold noreverse",
        "mark": "ansicyan",
        "question": "bg:ansiblack ansiwhite",
        "selected": "bg:#5f5f87 #ffffff nodim noreverse",
    }
)


_INDEXED_STYLE = Style([*_INPUT_STYLE.style_rules, ("question", "bg:#1c1c1c")])
_TRUE_COLOR_STYLE = Style(
    [
        *_INPUT_STYLE.style_rules,
        ("question", "bg:#1e1e2e"),
        ("selected", "bg:#383354 #eeeaff nodim noreverse"),
    ]
)


def parse_shell_escape(text: str) -> str | None:
    """Return the command when `text` starts with `!` (inline shell escape), else None."""
    stripped = text.strip()
    if stripped.startswith("!") and len(stripped) > 1:
        return stripped[1:].strip()
    return None


def input_style() -> Style:
    """Share the same footer palette across the editor and command panels."""
    if no_color_enabled():
        return Style.from_dict({"bottom-toolbar": "noreverse"})
    depth = get_app_session().output.get_default_color_depth()
    if depth == ColorDepth.TRUE_COLOR:
        return _TRUE_COLOR_STYLE
    if depth == ColorDepth.DEPTH_8_BIT:
        return _INDEXED_STYLE
    return _INPUT_STYLE


def _version_line(target: str, width: int | None) -> str:
    if not target:
        if build_info.BUILD_NUMBER:
            return f"Version: b{build_info.BUILD_NUMBER} ({build_info.BUILD_DATE})"
        return "Version: development"
    current = f"b{build_info.BUILD_NUMBER}" if build_info.BUILD_NUMBER else __version__
    change = f"({current} > {target})"
    for line in (
        f"Version: new version available, restart to update {change}",
        f"Version: restart to update {change}",
        "Version: restart to update",
    ):
        if width is None or len(line) <= width:
            return line
    return "Version: restart CLI"


def banner_lines(status: StatusInfo, width: int | None = None) -> tuple[str, str, str]:
    """Show the installed build until a verified download is ready to install."""
    model = status.model.strip() or "Jarvis"
    return (
        _version_line(status.update_target, width),
        f"Model: {model} ({status.effort.capitalize()} Effort)",
        f"Working Directory: {status.cwd}",
    )


def title_rule(title: str, width: int) -> FormattedText:
    """Leave a visible rule at either side of a single, right-aligned name."""
    name = fit(title, min(TITLE_CELLS, max(0, width - 12)))
    color = "" if no_color_enabled() else "ansimagenta dim"
    if not name:
        return FormattedText([(color, "─" * max(0, width))])
    return FormattedText(
        [
            (color, "─" * (width - get_cwidth(name) - 4)),
            ("ansimagenta" if color else "", " " + name + " "),
            (color, "──"),
        ]
    )


def prompt_top(status: StatusInfo | None) -> HSplit:
    """Keep the session name in the same place throughout a turn."""

    def notice() -> FormattedText:
        output = get_app().output
        if not isinstance(output, FrameOutput) or not output.status:
            return FormattedText()
        width = output.get_size().columns
        if output.offset:
            label = " Jump to bottom (Ctrl+End) ↓ "
            if width < get_cwidth(label):
                label = " Ctrl+End ↓ "
            text = fit(label, width)
            style = "" if no_color_enabled() else "class:question bold"
            return FormattedText([("", " " * ((width - get_cwidth(text)) // 2)), (style, text)])
        text = fit(output.pointer.notice(), width - 2)
        if not text:
            return FormattedText()
        return FormattedText([("class:suggestion", " " * (width - get_cwidth(text) - 2) + text)])

    def label() -> FormattedText:
        output = get_app().output
        title = status.title if status else ""
        if isinstance(output, FrameOutput) and output.offset:
            title = output.pointer.notice() or title
        return title_rule(title, output.get_size().columns)

    return HSplit(
        [
            ConditionalContainer(
                Window(FormattedTextControl(notice), height=1, wrap_lines=False),
                Condition(lambda: _gap(get_app().output.get_size().rows)),
            ),
            Window(
                FormattedTextControl(label), height=1, wrap_lines=False, always_hide_cursor=True
            ),
        ]
    )


def _gap(rows: int) -> bool:
    output = get_app().output
    if not isinstance(output, FrameOutput) or not output.status:
        return False
    return rows >= RULE_HEIGHT


def _banner_rule(*, panel: bool = False) -> FormattedText:
    output = get_app().output
    if panel and isinstance(output, FrameOutput):
        return FormattedText()
    width = output.get_size().columns
    style = "" if no_color_enabled() else "ansimagenta dim"
    # Position the divider at the bottom of its cell without spending a blank row.
    rule = "▁" if _has_banner() else "─"
    return FormattedText([(style, rule * width)])


def _banner(status: StatusInfo, width: int) -> FormattedText:
    version, detail, directory = banner_lines(status, width)
    ready = bool(status.update_target)
    mark = ("  ▄███▄  ", " ▐█ ▄ █▌ ", "  ▀█▀█▀  ")
    if width < _MARK_COLUMNS or (ready and len(version) + get_cwidth(mark[0]) > width):
        mark = ("", "", "")
    room = width - get_cwidth(mark[0])
    notice = status.update
    if notice and len(version) + 2 + len(notice) > room:
        version = version.partition(" (")[0]
    warning = "" if no_color_enabled() else "ansiyellow"
    parts = FormattedText()
    for index, line in enumerate((version, detail, directory)):
        label, _, value = line.partition(":")
        parts.append(("class:mark", ("\n" if index else "") + mark[index]))
        parts.append(("nodim", fit(label + ":", room)))
        style = warning if not index and ready else "class:toolbar.dim"
        parts.append((style, fit(value, room - len(label) - 1)))
        if not index and notice:
            parts.append((warning, fit("  " + notice, room - get_cwidth(version))))
    return parts


def _live_banner() -> FormattedText:
    output = get_app().output
    if isinstance(output, FrameOutput) and output.status:
        return _banner(output.status, output.get_size().columns)
    return FormattedText()


def _has_banner() -> bool:
    output = get_app().output
    layout = get_app().layout.container
    minimum = _HEADER_ROWS
    if isinstance(layout, InlineRows) and layout.approval:
        # Keep space for two action rows, three decisions and the paging hint.
        minimum = _BANNER_HEIGHT + PROMPT_ROWS + 1 + 6
    return (
        isinstance(output, FrameOutput)
        and output.status is not None
        and output.get_size().rows >= minimum
    )


def _banner_rows() -> int:
    return _BANNER_HEIGHT if _has_banner() else 0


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
        style = "class:suggestion" if active else "class:toolbar.dim"
        result.append((style, prefix + label))
        if space > 0 and width >= column + _META_SPACE and item.display_meta_text:
            meta = item.display_meta_text
            room = width - column - 1
            if get_cwidth(meta) > room:
                meta = meta.split(" (")[0]
            desc = fit(meta, room)
            result.append(("class:toolbar.dim", " " * space + desc))
    return result


def _opening_content(text: str) -> FormattedText:
    # Keep OSC 8 links in native history only. ANSI produces one fragment per
    # character, each of which the editor would split and measure on every key.
    plain = re.sub(r"\x1b\]8;[^\x1b]*\x1b\\", "", text.removesuffix("\n"))
    fragments = to_formatted_text(ANSI(plain))
    return FormattedText(
        (style, "".join(part[1] for part in run))
        for style, run in groupby(fragments, key=itemgetter(0))
    )


class InlineRows(HSplit):
    """Reserve just the live controls. Unused rows otherwise enter scrollback on resize."""

    def __init__(
        self,
        children: Sequence[AnyContainer],
        *,
        pinned: bool = False,
        panel: bool = False,
        approval: bool = False,
    ) -> None:
        """Pinned layouts place flexible space between the transcript and controls."""
        super().__init__(children)
        self.pinned = pinned
        self.approval = approval
        content = lru_cache(maxsize=1)(_opening_content)

        def opening() -> FormattedText:
            output = get_app().output
            result = FormattedText()
            if isinstance(output, FrameOutput) and output.opening:
                if (
                    output.wrapped is None
                    or output.total_rows < output.view_rows
                    or output.history_gap
                ):
                    result.append(("", "\n"))
                result.extend(content(output.opening))
            result.append(("[SetCursorPosition]", ""))
            return result

        self.opening = HSplit(
            [
                ConditionalContainer(
                    Window(
                        FormattedTextControl(_live_banner),
                        height=3,
                        wrap_lines=False,
                        always_hide_cursor=True,
                    ),
                    Condition(_has_banner),
                ),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(lambda: _banner_rule(panel=panel)),
                        height=1,
                        wrap_lines=False,
                        always_hide_cursor=True,
                    ),
                    Condition(lambda: get_app().output.get_size().rows >= RULE_HEIGHT),
                ),
                Window(
                    FormattedTextControl(opening),
                    wrap_lines=True,
                    always_hide_cursor=True,
                    height=Dimension(min=0),
                    dont_extend_height=True,
                ),
            ]
        )

    def _height(self, pos: WritePosition) -> int:
        height = pos.height
        output = get_app().output
        if (
            self.pinned
            and isinstance(output, FrameOutput)
            and output.status
            and not get_app().is_done
        ):
            height = output.get_size().rows
        elif not self.pinned:
            height = min(height, self.preferred_height(pos.width, height).preferred)
        elif isinstance(output, FrameOutput) and output.term == "xterm-kitty":
            if get_app().renderer.waiting_for_cpr:
                return 0
            # With CPR the renderer reserves the space under the transcript.
            # Refill that space after a shrink/grow or a temporary panel.
            if get_app().renderer.height_is_known:
                needed = self.preferred_height(pos.width, height).preferred
                if output.opening and not get_app().is_done:
                    # On shrink, keep the newest turn ahead of the native banner.
                    needed = min(output.get_size().rows, needed + output.opening.count("\n") + 2)
                height = output.recover(height, needed)
        return height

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
        height = self._height(pos)
        if not height:
            return
        offset = 0
        output = get_app().output
        if isinstance(output, FrameOutput) and output.opening is not None and not get_app().is_done:
            room = height - self.preferred_height(pos.width, height).preferred
            room = max(_banner_rows(), room)
            if room > 0:
                available = room - (_banner_rows() or int(height >= RULE_HEIGHT))
                output.history_gap = _has_banner() and available > PROMPT_ROWS
                output.show_history(available - int(output.history_gap))
                offset = min(room, self.opening.preferred_height(pos.width, room).preferred)
                self.opening.write_to_screen(
                    screen,
                    mouse_handlers,
                    WritePosition(pos.xpos, pos.ypos, pos.width, offset),
                    parent_style,
                    erase_bg,
                    z_index,
                )
        area = WritePosition(pos.xpos, pos.ypos + offset, pos.width, height - offset)
        super().write_to_screen(screen, mouse_handlers, area, parent_style, erase_bg, z_index)
        if isinstance(output, FrameOutput) and output.status:
            gap = (
                output.wrapped is None or output.total_rows < output.view_rows or output.history_gap
            )
            top = pos.ypos + (_banner_rows() or int(height >= RULE_HEIGHT)) + int(gap)
            if offset and not no_color_enabled():
                for index in output.highlights:
                    if top + index < area.ypos:
                        row = screen.data_buffer[top + index]
                        for column in range(pos.width):
                            cell = row[column]
                            row[column] = Char(cell.char, "class:question " + cell.style)
            output.pointer.draw(
                screen, pos.width, top, output.opening if offset and output.opening else ""
            )
            output.pointer.bind(screen, mouse_handlers, height, output.mouse)
        if os.environ.get("TERM") == "xterm-kitty":
            _anchor_prompt(screen, pos)


def _anchor_prompt(screen: Screen, pos: WritePosition) -> None:
    # Kitty clears a marked prompt before reflowing native history on resize.
    row = screen.data_buffer[pos.ypos]
    if row[pos.xpos].char == " ":
        row[pos.xpos] = Char(" ", "class:prompt-start")
    screen.zero_width_escapes[pos.ypos][pos.xpos] += "\x1b]133;A\x1b\\"
    # Kitty retains rows through the hardware cursor on shrink. Leave that
    # cursor at the prompt boundary and draw the caret in the editor cell.
    for window, cursor in screen.cursor_positions.items():
        if cursor.y > pos.ypos:
            if screen.show_cursor and not get_app().current_buffer.selection_state:
                cells = screen.data_buffer[cursor.y]
                cell = cells[cursor.x]
                cells[cursor.x] = Char(cell.char, cell.style + " reverse")
            screen.show_cursor = False
            screen.set_cursor_position(window, Point(x=pos.xpos, y=pos.ypos))


def _show_rules(rows: int, *, approval: bool) -> bool:
    # An approval needs space for the action, the decision and the review keys.
    minimum = PROMPT_ROWS + 3 if approval else RULE_HEIGHT
    return rows >= minimum


def choice_height(rows: int, *, approval: bool = False) -> int:
    """Keep at least one selectable row in short terminals."""
    if _show_rules(rows, approval=approval):
        return rows - PROMPT_ROWS - int(_gap(rows)) - _banner_rows()
    return max(1, rows - _FOOTER_ROWS)


def choice_layout(
    panel: Window, status: StatusInfo | None, *, approval: bool = False, settings: bool = False
) -> Layout:
    """Keep choices above the prompt once a chat session exists."""
    if status is None:
        return Layout(InlineRows([panel]))

    def rows() -> int:
        return get_app().output.get_size().rows

    def footer() -> FormattedText:
        return status.session_line(get_app().output.get_size().columns)

    def prompt() -> FormattedText:
        style = "bold" if no_color_enabled() else "ansimagenta bold"
        return FormattedText([(style, "\u276f ")])

    rules = Condition(lambda: _show_rules(rows(), approval=approval))
    panel.dont_extend_height = Always()
    return Layout(
        InlineRows(
            [
                Window(height=Dimension(preferred=0)),
                panel,
                ConditionalContainer(prompt_top(status), rules),
                ConditionalContainer(
                    Window(FormattedTextControl(prompt), height=1, wrap_lines=False),
                    Condition(lambda: rows() > 1),
                ),
                ConditionalContainer(prompt_rule(), rules),
                ConditionalContainer(
                    Window(FormattedTextControl(footer), height=1, wrap_lines=False),
                    Condition(lambda: rows() > _FOOTER_ROWS),
                ),
            ],
            pinned=True,
            panel=settings,
            approval=approval,
        ),
        focused_element=panel,
    )


class PromptViewport:
    """Keep prompt-toolkit's editor and history while positioning the surrounding rows."""

    def __init__(
        self, session: PromptSession[str], status: StatusInfo, console: TuiConsole
    ) -> None:
        """Bind layout callbacks to one live editor."""
        self.session = session
        self.status = status
        self.welcome = True
        self.banner_rule = False
        self.console = console
        self.session.app.erase_when_done = True

    def show_reply(self, reply: RenderableType) -> None:
        """Commit once. Kitty reflows full-width padding into otherwise empty rows."""
        frames = self.console.frames
        if not frames and self.console.is_tty and windows_terminal():
            # Rich batches long native Windows writes and handles non-VT consoles.
            self.console.rich.print(reply, width=self._width())
            self.console.rich.print()
            return
        if frames and frames.transcript is not None and isinstance(reply, Turn):
            body = replace(reply, timing="")
            self.console.responsive(lambda: body, from_stream=True)
            if timing := reply.timing:
                self.console.commit("\n")
                frames.timing_rows[len(frames.transcript)] = timing
                with self.console.transcript.capture() as footer:
                    self.console.transcript.print(Text("  " + timing, style="dim"), soft_wrap=True)
                self.console.commit(footer.get())
            self.console.commit("\n")
            return
        with self.console.transcript.capture() as capture:
            self.console.transcript.print(reply, width=self._width())
        with self.console.sync_frame():
            lines = [line.rstrip(" ") for line in capture.get().splitlines()]
            self.console.commit("\n".join(lines) + "\n\n")

    def commit_input(self, raw: str) -> None:
        """Print the full submitted draft once, without suggestions, chrome or expanded pastes."""
        if raw.strip():
            question = not raw.lstrip().startswith("/") and parse_shell_escape(raw) is None
            print_prompt(self.console, raw, question=question)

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
        rules = visible & Condition(lambda: self._rows() >= RULE_HEIGHT)
        layout.container = InlineRows(
            [
                ConditionalContainer(
                    prompt_rule(),
                    visible & Condition(lambda: self.banner_rule and self._rows() >= _HEADER_ROWS),
                ),
                Window(height=Dimension(preferred=0)),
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
            pinned=True,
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
        room = choice_height(self._rows()) - wrapped + 1 - int(self._menu_gap())
        return max(0, min(5, room, len(state.completions)))

    def _menu_gap(self) -> bool:
        return self._rows() >= _MENU_GAP_ROWS and not _gap(self._rows())

    def _menu_height(self) -> int:
        count = self._count()
        return count + int(count > 0 and self._menu_gap())

    def _matches(self) -> FormattedText:
        return suggestions(self.session.default_buffer.complete_state, self._width(), self._count())

    def _footer(self) -> FormattedText:
        return self.status.session_line(self._width())

    def print_welcome(self) -> None:
        """Render the banner with the live chat, with a plain terminal fallback."""
        if self.welcome:
            self.welcome = False
            if self.console.frames:
                self.console.frames.start_chat(self.status)
            elif self._rows() >= _HEADER_ROWS:
                heading = _banner(self.status, self._width())
                self.banner_rule = not windows_terminal()
                heading.append(("", "\n"))
                if not self.banner_rule:
                    color = "" if no_color_enabled() else "ansimagenta dim"
                    heading.append((color, "─" * max(1, self._width() - 1) + "\n"))
                self.session.app.print_text(heading)
