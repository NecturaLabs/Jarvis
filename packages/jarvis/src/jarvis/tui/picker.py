"""Inline transient arrow-key picker for folder trust, shell approvals, `/effort`, and `/resume`."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.input import create_input
from prompt_toolkit.input.typeahead import clear_typeahead
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import create_output
from rich.text import Text

from jarvis.tui.console import TuiConsole, no_color_enabled, sanitize_terminal
from jarvis.tui.viewport import InlineRows, fit

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from prompt_toolkit.key_binding.key_processor import KeyPressEvent


_RESERVED_ROWS = 2


@dataclass(frozen=True, slots=True)
class Choice:
    """One selectable item in an inline picker."""

    value: str
    label: str
    hint: str = ""
    hotkey: str = ""


@dataclass
class Menu:
    """Window a picker around its selection without cutting off an approval request."""

    title: str
    subtitle: str
    choices: Sequence[Choice]
    index: int
    console: TuiConsole
    offset: int = 0

    @property
    def approval(self) -> bool:
        """Authorization menus default to the negative choice."""
        return any(c.value in {"n", "no"} for c in self.choices) and any(
            c.hotkey for c in self.choices
        )

    def _heading(self, width: int) -> list[str]:
        lines = [sanitize_terminal(self.title)]
        if self.subtitle:
            lines.extend(sanitize_terminal(self.subtitle).splitlines())
        return [
            part.plain
            for line in lines
            for part in Text(line).wrap(
                self.console.rich, max(1, width - 2), no_wrap=False, overflow="fold"
            )
        ]

    def render(self, width: int, height: int) -> FormattedText:
        """Keep the choice and footer on screen, with paging for long commands."""
        lines = self._heading(width)
        hint = "↑/↓ move · Enter select · Esc cancel"
        room = max(0, height - _RESERVED_ROWS)
        parts = FormattedText()
        self.offset = min(self.offset, max(0, len(lines) - room))
        if len(lines) > room:
            hint = "PgUp/PgDn · Esc cancel"
        for line in lines[self.offset : self.offset + room]:
            parts.append(("bold" if not parts else "", fit("  " + line, width) + "\n"))
        count = max(1, height - len(parts) - 1)
        first = max(0, self.index - count + 1)
        for idx, choice in enumerate(self.choices[first : first + count], first):
            active = idx == self.index
            prefix = " \u276f " if active else "   "
            key = f"[{choice.hotkey}] " if choice.hotkey else ""
            label = prefix + key + choice.label
            if choice.hint:
                label += "  " + choice.hint
            style = "bold" if no_color_enabled() else "ansicyan bold"
            parts.append((style if active else "", fit(label, width)))
            if height <= 1:
                return parts
            parts.append(("", "\n"))
        if count < len(self.choices) and self.approval and width >= len("PgUp/PgDn y/a/n ↑↓ Enter"):
            keys = "/".join(choice.hotkey for choice in self.choices)
            hint = f"PgUp/PgDn {keys} ↑↓ Enter" if len(lines) > room else f"{keys} ↑↓ Enter Esc"
        if width < len(hint):
            hint = "PgUp/PgDn Esc" if len(lines) > room else "↑↓ Enter Esc"
        parts.append(("dim", fit(hint, width)))
        return parts

    def view(self) -> FormattedText:
        """Read the terminal size for this redraw only."""
        size = get_app().output.get_size()
        return self.render(size.columns, size.rows)

    def _reviewed(self, event: KeyPressEvent) -> bool:
        size = event.app.output.get_size()
        return size.rows > _RESERVED_ROWS and self.offset + size.rows - _RESERVED_ROWS >= len(
            self._heading(size.columns)
        )

    def bindings(self) -> KeyBindings:
        """Handle movement, paging and explicit approval shortcuts."""
        keys = KeyBindings()
        hotkeys = {c.hotkey.lower(): c.value for c in self.choices if c.hotkey}

        @keys.add("up")
        @keys.add("k")
        @keys.add("down")
        @keys.add("j")
        def move(event: KeyPressEvent) -> None:
            step = -1 if event.key_sequence[-1].key in {Keys.Up, "k"} else 1
            self.index = (self.index + step) % len(self.choices)

        @keys.add("pageup")
        @keys.add("pagedown")
        def page(event: KeyPressEvent) -> None:
            step = max(1, event.app.output.get_size().rows - 2)
            if event.key_sequence[-1].key == Keys.PageUp:
                step *= -1
            self.offset = max(0, self.offset + step)

        @keys.add("escape")
        @keys.add("c-c")
        @keys.add("c-d")
        def cancel(event: KeyPressEvent) -> None:
            event.app.exit()

        @keys.add("enter")
        @keys.add("c-j")
        @keys.add(Keys.Any)
        def choose(event: KeyPressEvent) -> None:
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
            if value and value not in {"n", "no"} and not self._reviewed(event):
                return
            if value:
                event.app.exit(result=value)

        return keys


def pick_one(  # ruff: ignore[too-many-parameters] - shared dialog settings and injectable terminal
    title: str,
    choices: Sequence[Choice],
    *,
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
    if not choices:
        return None
    con = console or TuiConsole()
    index = max(0, min(default, len(choices) - 1))

    if prompt_fn is not None or not (con.is_tty and sys.stdin.isatty()):
        return _pick_non_tty(title, subtitle, choices, index, con=con, prompt_fn=prompt_fn or input)

    menu = Menu(title, subtitle, choices, index, con)
    chosen = _pick_terminal(menu)
    if summarize or chosen is None:
        _commit_summary(con, title, choices, chosen)
    return chosen


def _pick_terminal(menu: Menu) -> str | None:
    window = Window(FormattedTextControl(menu.view), always_hide_cursor=True, wrap_lines=False)
    app = Application[str | None](
        layout=Layout(InlineRows([window])),
        input=create_input(),
        output=menu.console.frames or create_output(stdout=menu.console.stream),
        key_bindings=menu.bindings(),
        erase_when_done=True,
    )
    if menu.approval:
        # Surplus keys from Enter on the editor cannot authorize the next action.
        clear_typeahead(app.input)
    try:
        return app.run()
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
        con.print(Text(f"  {idx}. {tag}{sanitize_terminal(choice.label)}"))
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
