"""Inline transient arrow-key picker for folder trust, shell approvals, `/effort`, and `/resume`."""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from prompt_toolkit.input import create_input
from prompt_toolkit.keys import Keys
from rich.live import Live
from rich.text import Text

from jarvis.tui.console import TuiConsole, sanitize_terminal

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from prompt_toolkit.input import Input
    from prompt_toolkit.key_binding import KeyPress


@dataclass(frozen=True, slots=True)
class Choice:
    """One selectable item in an inline picker."""

    value: str
    label: str
    hint: str = ""
    hotkey: str = ""


def _render_menu(title: str, subtitle: str, choices: Sequence[Choice], selected: int) -> Text:
    text = Text()
    text.append(f"  {sanitize_terminal(title)}\n\n", style="bold")
    if subtitle:
        for line in sanitize_terminal(subtitle).splitlines():
            text.append("  │ ", style="jarvis.rule")
            text.append(f"{line}\n")
    for idx, choice in enumerate(choices):
        active = idx == selected
        pointer = "\u276f " if active else "  "
        key_tag = f"[{choice.hotkey}] " if choice.hotkey else ""
        style = "jarvis.accent bold" if active else ""
        text.append("  " + pointer, style="jarvis.accent" if active else "jarvis.muted")
        text.append(f"{key_tag}{sanitize_terminal(choice.label)}", style=style)
        if choice.hint:
            text.append(f"  {sanitize_terminal(choice.hint)}", style="jarvis.muted")
        text.append("\n")
    text.append("\n  ↑/↓ move · Enter select · Esc cancel", style="jarvis.muted")
    return text


def _read_keys(inp: Input) -> list[KeyPress] | None:
    if keys := inp.read_keys():
        return keys
    if inp.closed:
        return None
    time.sleep(0.025)
    return inp.flush_keys()


def pick_one(  # ruff: ignore[too-many-parameters] - shared dialog settings and injectable terminal
    title: str,
    choices: Sequence[Choice],
    *,
    subtitle: str = "",
    default: int = 0,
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

    return _pick_terminal(title, subtitle, choices, index, con)


def _pick_terminal(
    title: str, subtitle: str, choices: Sequence[Choice], index: int, con: TuiConsole
) -> str | None:
    hotkeys = {c.hotkey.lower(): c.value for c in choices if c.hotkey}
    chosen: str | None = None
    inp = create_input()
    with (
        inp.raw_mode(),
        Live(
            _render_menu(title, subtitle, choices, index),
            console=con.rich,
            transient=True,
            auto_refresh=False,
        ) as live,
    ):
        while True:
            live.update(_render_menu(title, subtitle, choices, index), refresh=True)
            if (keys := _read_keys(inp)) is None:
                break
            for key_press in keys:
                key = key_press.key
                if key in {Keys.Up, "k"}:
                    index = (index - 1) % len(choices)
                elif key in {Keys.Down, "j"}:
                    index = (index + 1) % len(choices)
                elif key in {Keys.Enter, Keys.ControlM, Keys.ControlJ}:
                    chosen = choices[index].value
                    break
                elif key in {Keys.Escape, Keys.ControlC, Keys.ControlD}:
                    chosen = None
                    break
                elif key.lower() in hotkeys:
                    chosen = hotkeys[key.lower()]
                    break
            else:
                continue
            break

    _commit_summary(con, title, choices, chosen)
    return chosen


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
    summary.append(f"{sanitize_terminal(title)}: ", style="jarvis.muted")
    summary.append(sanitize_terminal(label), style="jarvis.accent" if chosen else "jarvis.muted")
    con.print(summary)
