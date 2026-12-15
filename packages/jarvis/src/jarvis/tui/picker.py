"""Inline transient arrow-key picker for folder trust, shell approvals, `/effort`, and `/resume`."""

from __future__ import annotations

import sys
import threading
from collections.abc import Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.input import create_input
from prompt_toolkit.input.typeahead import clear_typeahead
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import create_output
from prompt_toolkit.utils import get_cwidth
from rich.text import Text

from jarvis.tui.console import TuiConsole, no_color_enabled, sanitize_terminal
from jarvis.tui.frames import configure_escape
from jarvis.tui.panels import Row, shortcuts
from jarvis.tui.panels import lines as panel_lines
from jarvis.tui.viewport import choice_height, choice_layout, fit, input_style

if TYPE_CHECKING:
    from collections.abc import Callable

    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

    from jarvis.tui.footer import StatusInfo


_RESERVED_ROWS = 2
_SESSION_COLUMNS = 54
_SESSION_WIDTH = 81
_TIME_WIDTH = 20
_NAME_PREFIX = 3
_COLUMN_GAP = 2


@dataclass(frozen=True, slots=True)
class Choice:
    """One selectable item in an inline picker."""

    value: str
    label: str
    hint: str = ""
    hotkey: str = ""
    last_active: str = ""


def _session_row(item: Choice, width: int, context_width: int, *, selected: bool) -> list[Row]:
    style = "ansicyan bold" if selected else "nodim"
    prefix = " \u276f " if selected else "   "
    if width < _SESSION_COLUMNS:
        space = width - len(prefix) - len(item.hint) - 1
        name = fit(item.label, space)
        pad = " " * max(1, space - get_cwidth(name) + 1)
        return [
            [(style, prefix + name), ("dim", pad + item.hint)],
            [("dim", "   " + item.last_active)],
        ]
    name_room = width - _NAME_PREFIX - _COLUMN_GAP - _TIME_WIDTH - context_width
    title = fit(item.label, name_room)
    return [
        [
            (style, prefix + title),
            (
                "dim",
                " " * (name_room - get_cwidth(title) + _COLUMN_GAP)
                + item.last_active.ljust(_TIME_WIDTH),
            ),
            ("nodim" if selected else "dim", item.hint.rjust(context_width)),
        ]
    ]


@dataclass
class Menu:
    """Window a picker around its selection without cutting off an approval request."""

    title: str
    subtitle: str
    choices: Sequence[Choice]
    index: int
    console: TuiConsole
    offset: int = 0
    status: StatusInfo | None = None
    pending: Future[Sequence[Choice]] | None = None

    _wrapped: tuple[int, str, str, list[str]] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @property
    def approval(self) -> bool:
        """Authorization menus default to the negative choice."""
        return any(c.value in {"n", "no"} for c in self.choices) and any(
            c.hotkey for c in self.choices
        )

    def _heading(self, width: int) -> list[str]:
        key = (width, self.title, self.subtitle)
        if self._wrapped and self._wrapped[:3] == key:
            return self._wrapped[3]
        lines = [sanitize_terminal(self.title)]
        if self.subtitle:
            lines.extend(sanitize_terminal(self.subtitle).splitlines())
        wrapped = [
            part.plain
            for line in lines
            for part in Text(line).wrap(
                self.console.rich, max(1, width - 2), no_wrap=False, overflow="fold"
            )
        ]
        self._wrapped = (*key, wrapped)
        return wrapped

    def _review_rows(self, height: int) -> int:
        # Leave two lines for the action even on a very small terminal.
        rows = max(0, height - _RESERVED_ROWS)
        minimum = 2
        return (
            max(minimum, rows - len(self.choices) + 1) if self.approval and rows > minimum else rows
        )

    def render(self, width: int, height: int) -> FormattedText:
        """Keep the choice and footer on screen, with paging for long commands."""
        if self.choices and self.choices[0].last_active:
            return self._sessions(width, height)
        lines = self._heading(width)
        room = self._review_rows(height)
        parts = FormattedText()
        self.offset = min(self.offset, max(0, len(lines) - room))
        for line in lines[self.offset : self.offset + room]:
            parts.append(
                (
                    self._heading_style(first=not parts),
                    fit("  " + line, width) + "\n",
                )
            )
        count = max(1, height - len(parts) - 1)
        first = max(0, self.index - count + 1)
        for idx, choice in enumerate(self.choices[first : first + count], first):
            active = idx == self.index
            prefix = " \u276f " if active else "   "
            key = f"[{choice.hotkey.upper()}] " if choice.hotkey else ""
            label = prefix + key + choice.label
            if choice.hint:
                label += "  " + choice.hint
            style = "bold" if no_color_enabled() else "ansicyan bold"
            row_style = style if active else "dim" if self.status else ""
            shown = fit(label, width)
            if key and shown.startswith(prefix + key):
                parts.extend(
                    [(row_style, prefix), ("nodim", key), (row_style, shown[len(prefix + key) :])]
                )
            else:
                parts.append((row_style, shown))
            if height <= 1:
                return parts
            parts.append(("", "\n"))
        actions = [("↑↓", "move"), ("ENTER", "select"), ("ESC", "cancel")]
        if len(lines) > room:
            actions.insert(0, ("PGUP/PGDN", "review"))
        parts.extend(
            panel_lines([shortcuts(actions, width, "")], width, color=not no_color_enabled())
        )
        return parts

    def _sessions(self, width: int, height: int) -> FormattedText:
        width = min(width, _SESSION_WIDTH)
        stacked = width < _SESSION_COLUMNS
        context_width = max(len(item.hint) for item in self.choices) + _COLUMN_GAP
        rows: list[Row] = []
        if height >= _RESERVED_ROWS + 1 + int(stacked):
            header = "   " + self.title
            if not stacked:
                stop = width - _TIME_WIDTH - context_width
                header = (
                    "   Session".ljust(stop)
                    + "Last active".ljust(_TIME_WIDTH)
                    + "Context".rjust(context_width)
                )
            rows.append([("bold", header)])
        count = max(1, (height - len(rows) - 1) // (2 if stacked else 1))
        first = max(0, self.index - count + 1)
        for i, item in enumerate(self.choices[first : first + count], first):
            rows.extend(_session_row(item, width, context_width, selected=i == self.index))
        if len(rows) + 1 < height:
            rows.append([])
        if len(rows) < height:
            rows.append(
                shortcuts([("↑↓", "move"), ("ENTER", "resume"), ("ESC", "cancel")], width, "")
            )
        return panel_lines(rows[:height], width, color=not no_color_enabled())

    def _heading_style(self, *, first: bool) -> str:
        if self.status and not self.approval:
            return "dim"
        return "bold" if first and not self.offset else ""

    def _height(self, rows: int) -> int:
        return choice_height(rows, approval=self.approval) if self.status else rows

    def view(self) -> FormattedText:
        """Read the terminal size for this redraw only."""
        size = get_app().output.get_size()
        if self.pending is not None:
            if not self.pending.done():
                return FormattedText([("dim", "  Loading models…")])
            self.choices = self.pending.result()
            self.pending = None
            self.index = next((i for i, choice in enumerate(self.choices) if choice.hint), 0)
        height = self._height(size.rows)
        return self.render(size.columns, height)

    def _reviewed(self, event: KeyPressEvent) -> bool:
        size = event.app.output.get_size()
        room = self._review_rows(self._height(size.rows))
        return room > 0 and self.offset + room >= len(self._heading(size.columns))

    def _navigation(self, keys: KeyBindings) -> None:
        @keys.add("up")
        @keys.add("k")
        @keys.add("down")
        @keys.add("j")
        def move(event: KeyPressEvent) -> None:
            if not self.choices:
                return
            step = -1 if event.key_sequence[-1].key in {Keys.Up, "k"} else 1
            self.index = (self.index + step) % len(self.choices)

        @keys.add("pageup")
        @keys.add("pagedown")
        def page(event: KeyPressEvent) -> None:
            step = max(1, self._review_rows(self._height(event.app.output.get_size().rows)))
            if event.key_sequence[-1].key == Keys.PageUp:
                step *= -1
            self.offset = max(0, self.offset + step)

        if self.status:

            @keys.add("left")
            def back(event: KeyPressEvent) -> None:
                event.app.exit()

        @keys.add("escape")
        @keys.add("c-c")
        @keys.add("c-d")
        def cancel(event: KeyPressEvent) -> None:
            event.app.exit()

    def bindings(self) -> KeyBindings:
        """Handle movement, paging and explicit approval shortcuts."""
        keys = KeyBindings()
        hotkeys = {c.hotkey.lower(): c.value for c in self.choices if c.hotkey}

        self._navigation(keys)

        @keys.add("enter")
        @keys.add("c-j")
        @keys.add(Keys.Any)
        def choose(event: KeyPressEvent) -> None:
            if not self.choices:
                return
            key = event.key_sequence[-1].key
            value = (
                self.choices[self.index].value
                if key in {Keys.Enter, Keys.ControlJ}
                else hotkeys.get(key.lower())
            )
            if (
                self.approval
                and value in {"y", "a", "yes"}
                and key not in {Keys.Enter, Keys.ControlJ}
            ):
                self.index = next(i for i, c in enumerate(self.choices) if c.value == value)
                return
            if value is None and self.approval:
                self.index = next(i for i, c in enumerate(self.choices) if c.value in {"no", "n"})
            if self.approval and value and value not in {"n", "no"} and not self._reviewed(event):
                return
            if value:
                event.app.exit(result=value)

        return keys


def pick_one(  # ruff: ignore[too-many-parameters] - shared dialog settings and injectable terminal
    title: str,
    choices: Sequence[Choice] | Callable[[], Sequence[Choice]],
    *,
    status: StatusInfo | None = None,
    subtitle: str = "",
    default: int = 0,
    summarize: bool = True,
    console: TuiConsole | None = None,
    prompt_fn: Callable[[str], str] | None = None,
) -> str | None:
    """Render an inline transient menu and return the chosen `Choice.value`, or `None` on cancel.

    Uses raw arrow-key navigation when attached to a TTY, collapsing to one muted summary line on
    exit. Falls back to numbered line input in non-TTY or test environments.
    """
    con = console or TuiConsole()
    interactive = prompt_fn is None and con.is_tty and sys.stdin.isatty()
    if not isinstance(choices, Sequence):
        if interactive:
            return _pick_terminal(Menu(title, subtitle, [], 0, con, status=status), choices)
        choices = choices()
        default = next((i for i, choice in enumerate(choices) if choice.hint), 0)
    if not choices:
        return None
    index = max(0, min(default, len(choices) - 1))
    if not interactive:
        return _pick_non_tty(title, subtitle, choices, index, con=con, prompt_fn=prompt_fn or input)

    menu = Menu(title, subtitle, choices, index, con, status=status)
    chosen = _pick_terminal(menu)
    if summarize or chosen is None:
        _commit_summary(con, title, choices, chosen)
    return chosen


def _pick_terminal(menu: Menu, load: Callable[[], Sequence[Choice]] | None = None) -> str | None:
    def start() -> None:
        if load is None:
            return
        pending = menu.pending = Future[Sequence[Choice]]()

        def fetch() -> None:
            pending.set_result(load())
            app.invalidate()

        threading.Thread(target=fetch, name="jarvis-models", daemon=True).start()

    def check(current: Application[str | None]) -> None:
        if not current.is_done and menu.pending is None and not menu.choices:
            current.exit()

    window = Window(FormattedTextControl(menu.view), always_hide_cursor=True, wrap_lines=False)
    app = Application[str | None](
        layout=choice_layout(window, menu.status, approval=menu.approval),
        mouse_support=bool(menu.status and menu.console.frames),
        style=input_style() if menu.status else None,
        after_render=check,
        input=create_input(),
        output=menu.console.frames or create_output(stdout=menu.console.stream),
        key_bindings=menu.bindings(),
        erase_when_done=True,
    )
    configure_escape(app)
    if menu.approval:
        # Surplus keys from Enter on the editor cannot authorize the next action.
        clear_typeahead(app.input)
    try:
        return app.run(pre_run=start)
    except EOFError, KeyboardInterrupt:
        return None


def _pick_non_tty(  # ruff: ignore[too-many-parameters] - same dialog settings as the TTY renderer
    title: str,
    subtitle: str,
    choices: Sequence[Choice],
    default: int,
    *,
    con: TuiConsole,
    prompt_fn: Callable[[str], str],
) -> str | None:
    con.print(Text(sanitize_terminal(title), style="bold"))
    if subtitle:
        con.print(Text(sanitize_terminal(subtitle), style="jarvis.muted"))
    hotkeys = {c.hotkey.lower(): c.value for c in choices if c.hotkey}
    for idx, choice in enumerate(choices, 1):
        tag = f"({choice.hotkey}) " if choice.hotkey else ""
        detail = f"  {choice.last_active}  {choice.hint}" if choice.last_active else ""
        con.print(Text(f"  {idx}. {tag}{sanitize_terminal(choice.label + detail)}"))
    try:
        raw = prompt_fn(f"Choice [1-{len(choices)}, default {default + 1}]: ").strip().lower()
    except EOFError, KeyboardInterrupt:
        return None
    if not raw:
        return choices[default].value
    if raw in hotkeys:
        return hotkeys[raw]
    if raw.isdigit():
        num = int(raw)
        if 1 <= num <= len(choices):
            return choices[num - 1].value
    for choice in choices:
        if raw == choice.value.lower():
            return choice.value
    return None


def _commit_summary(
    con: TuiConsole, title: str, choices: Sequence[Choice], chosen: str | None
) -> None:
    label = next((c.label for c in choices if c.value == chosen), "cancelled")
    summary = Text()
    summary.append("· ", style="jarvis.muted")
    summary.append(sanitize_terminal(title).removesuffix("?") + " · ", style="jarvis.muted")
    summary.append(sanitize_terminal(label), style="jarvis.accent" if chosen else "jarvis.muted")
    con.print(summary)
