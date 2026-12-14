"""Terminal console helpers with DEC 2026 synchronized output and ANSI theme inheritance."""

from __future__ import annotations

import contextlib
import os
import re
import sys
from typing import TYPE_CHECKING, Final, TextIO

from rich.console import Console, RenderableType
from rich.theme import Theme

if TYPE_CHECKING:
    from collections.abc import Generator

SYNC_BEGIN: Final = "\x1b[?2026h"
SYNC_END: Final = "\x1b[?2026l"

_ANSI_ESCAPE: Final = re.compile(
    r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))"
)

# Inherit the user's terminal palette (ANSI 0..15 only; zero hardcoded hex backgrounds).
TUI_THEME: Final = Theme(
    {
        "jarvis.accent": "cyan",
        "jarvis.muted": "dim",
        "jarvis.ok": "green",
        "jarvis.warn": "yellow",
        "jarvis.err": "red",
        "jarvis.tool": "bold",
        "jarvis.user": "bold",
        "jarvis.rule": "dim",
        "jarvis.diff.add": "green",
        "jarvis.diff.del": "red",
        "jarvis.diff.hunk": "cyan",
        "jarvis.badge.ask": "cyan",
        "jarvis.badge.edit": "yellow",
        "jarvis.badge.yolo": "bold red",
    }
)


def sanitize_terminal(text: str) -> str:
    """Strip escape sequences and non-printable control characters from untrusted text."""
    stripped = _ANSI_ESCAPE.sub("", text)
    return "".join(ch for ch in stripped if ch in "\n\t" or ch.isprintable())


def no_color_enabled() -> bool:
    """Whether `NO_COLOR` or `TERM=dumb` disables ANSI styling."""
    return bool(os.environ.get("NO_COLOR")) or os.environ.get("TERM", "").lower() == "dumb"


class TuiConsole:
    """Inline Rich console that writes directly to native scrollback (never alt-screen)."""

    def __init__(self, *, file: TextIO | None = None, force_terminal: bool | None = None) -> None:
        """Create an inline console writing to `file` (default `sys.stdout`)."""
        self._file = sys.stdout if file is None else file
        plain = no_color_enabled()
        self.rich = Console(
            file=self._file,
            theme=TUI_THEME,
            highlight=False,
            no_color=plain,
            color_system=None if plain else "standard",
            force_terminal=force_terminal,
        )

    @property
    def stream(self) -> TextIO:
        """The output stream shared with interactive terminal layouts."""
        return self._file

    @property
    def is_tty(self) -> bool:
        """Whether the output stream is an interactive terminal."""
        return bool(self.rich.is_terminal)

    @contextlib.contextmanager
    def sync_frame(self) -> Generator[None]:
        """Bracket terminal output with DEC 2026 synchronized update sequences when on a TTY."""
        use_sync = self.is_tty and not no_color_enabled()
        if use_sync:
            with contextlib.suppress(OSError):
                self._file.write(SYNC_BEGIN)
        try:
            yield
        finally:
            if use_sync:
                with contextlib.suppress(OSError):
                    self._file.write(SYNC_END)
                    self._file.flush()

    def print(self, *renderables: RenderableType) -> None:
        """Write permanently to native terminal scrollback inside a synchronized frame."""
        with self.sync_frame():
            self.rich.print(*renderables)

    def rule(self, title: str = "") -> None:
        """Draw a subtle horizontal divider rule."""
        with self.sync_frame():
            self.rich.rule(title, style="jarvis.rule")
