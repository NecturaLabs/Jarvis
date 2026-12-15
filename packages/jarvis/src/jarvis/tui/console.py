"""Terminal console helpers with DEC 2026 synchronized output and ANSI theme inheritance."""

from __future__ import annotations

import contextlib
import os
import queue
import re
import sys
from functools import cached_property, lru_cache
from typing import TYPE_CHECKING, Final, TextIO

from rich.console import Console, RenderableType
from rich.text import Text
from rich.theme import Theme

from jarvis.tui.frames import PROMPT_ROWS, SYNC_BEGIN, SYNC_END, FrameOutput, windows_terminal

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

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


_ASCII_CONTROLS = str.maketrans(
    "", "", "".join(chr(i) for i in (*range(32), 127) if chr(i) not in "\n\t")
)


def sanitize_terminal(text: str) -> str:
    """Strip escape sequences and non-printable control characters from untrusted text."""
    if text.isprintable():
        return text
    stripped = _ANSI_ESCAPE.sub("", text) if "\x1b" in text else text
    if stripped.isascii():
        return stripped.translate(_ASCII_CONTROLS)
    return "".join(ch for ch in stripped if ch in "\n\t" or ch.isprintable())


def no_color_enabled() -> bool:
    """Whether `NO_COLOR` or `TERM=dumb` disables ANSI styling."""
    return bool(os.environ.get("NO_COLOR")) or os.environ.get("TERM", "").lower() == "dumb"


_WARN_PERCENT = 80
_FULL_PERCENT = 100


def usage_color(percent: float) -> str:
    """Match the thresholds of the Web usage meters."""
    if no_color_enabled() or percent < _WARN_PERCENT:
        return ""
    return "ansired" if percent >= _FULL_PERCENT else "ansiyellow"


class TuiConsole:
    """Inline Rich console that writes directly to native scrollback (never alt-screen)."""

    def __init__(self, *, file: TextIO | None = None, force_terminal: bool | None = None) -> None:
        """Create an inline console writing to `file` (default `sys.stdout`)."""
        self._warnings: queue.SimpleQueue[str] = queue.SimpleQueue()
        self.frames: FrameOutput | None = None
        self._file = sys.stdout if file is None else file
        # Rich treats FORCE_COLOR as a terminal even for pipes. Cursor movement and
        # styled output both require a real terminal or an explicit test override.
        interactive = self._file.isatty() if force_terminal is None else force_terminal
        plain = no_color_enabled() or not interactive
        self.rich = Console(
            file=self._file,
            theme=TUI_THEME,
            highlight=False,
            no_color=plain,
            color_system=None if plain else "standard",
            force_terminal=interactive,
        )

    @cached_property
    def _link_console(self) -> Console:
        return Console(
            file=self._file,
            theme=TUI_THEME,
            highlight=False,
            no_color=True,
            color_system="standard",
            force_terminal=True,
        )

    @property
    def transcript(self) -> Console:
        """Keep hyperlink metadata while rendering plain interactive output."""
        if self.frames and self.is_tty and self.rich.color_system is None:
            return self._link_console
        return self.rich

    def start_screen(self, rows: int) -> None:
        """Scroll the shell into history while retaining its native scrollback."""
        if self.is_tty:
            with self.sync_frame():
                start = "\n" * max(0, rows - 1) + "\x1b[H"
                if self.frames:
                    self.frames.write_raw(start)
                    self.frames.flush()
                else:
                    self._file.write(start)
                    self._file.flush()

    @property
    def stream(self) -> TextIO:
        """The output stream shared with interactive terminal layouts."""
        return self._file

    @property
    def is_tty(self) -> bool:
        """Whether the output stream is an interactive terminal."""
        return bool(self.rich.is_terminal)

    @property
    def content_width(self) -> int:
        """Use the editor's right margin for tool output and conversation turns."""
        if self.frames:
            return self.frames.get_size().columns
        if not self.is_tty or not windows_terminal():
            return self.rich.width
        # Rich already leaves the last cell free on legacy Windows consoles.
        return max(1, self.rich.width - int(not self.rich.legacy_windows))

    @contextlib.contextmanager
    def sync_frame(self) -> Generator[None]:
        """Bracket terminal output with DEC 2026 synchronized update sequences when on a TTY."""
        use_sync = (
            self.is_tty
            and sys.platform != "win32"
            and not no_color_enabled()
            and not (self.frames and self.frames.pending)
        )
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
            if not self.frames:
                self.rich.print(*renderables, width=self.content_width)
                return
            with self.transcript.capture() as capture:
                self.transcript.print(*renderables, width=self.content_width)
            self.commit(capture.get())

    @cached_property
    def _blocks(self) -> Console:
        # Rich clamps print(width=...) to its own terminal measurement. Use the
        # viewport's measurement for logical blocks, including on the resize frame.
        return Console(
            file=self._file,
            theme=TUI_THEME,
            highlight=False,
            force_terminal=self.is_tty,
            no_color=self.transcript.no_color,
            color_system="standard" if self.transcript.color_system else None,
        )

    def responsive(
        self,
        body: Callable[[], RenderableType],
        *,
        replace_last: bool = False,
        foldable: bool = False,
        from_stream: bool = False,
    ) -> None:
        """Keep a logical block so a resize can lay it out again at the new width."""
        frames = self.frames
        if not frames or frames.transcript is None:
            self.print(body())
            return

        if from_stream:
            frames.commit_stream()

        @lru_cache(maxsize=1)
        def render(width: int, *, _expanded: bool) -> str:
            self._blocks.width = width
            with self._blocks.capture() as capture:
                self._blocks.print(body())
            text = capture.get()
            if self.rich.color_system is None:
                text = re.sub(r"\x1b\[[0-9;:]*m", "", text)
            return text

        if replace_last:
            frames.replace_group()
        index = len(frames.transcript)
        if foldable:
            frames.foldable.add(index)
        frames.renderers[index] = lambda width: render(width, _expanded=frames.detail_open(index))
        frames.transcript.append(frames.renderers[index](self.content_width))

    def commit(self, text: str) -> None:
        """Account for hard line endings independently of terminal reflow."""
        frames = self.frames
        if frames and frames.transcript is not None:
            if self.is_tty and self.rich.color_system is None:
                text = re.sub(r"\x1b\[[0-9;:]*m", "", text)
            lines = text.splitlines(keepends=True)
            frames.transcript.extend(lines)
            return
        if frames and frames.opening is not None:
            # Keep the rule responsive until it scrolls past the top of the screen.
            opening = frames.opening + text
            if opening.count("\n") + 2 + PROMPT_ROWS <= frames.get_size().rows:
                frames.opening = opening
                return
            text = frames.release_opening() + text
        self._file.write(text)
        self._file.flush()
        if self.frames:
            self.frames.history_rows += text.count("\n")

    def warn(self, message: str) -> None:
        """Queue a gateway notice without writing over a live editor or approval."""
        self._warnings.put(message)

    def flush_warnings(self) -> None:
        """Publish notices on the terminal thread when a live turn has yielded."""
        while not self._warnings.empty():
            self.print(
                Text("· " + sanitize_terminal(self._warnings.get_nowait()), style="jarvis.warn")
            )

    def rule(self, title: str = "") -> None:
        """Draw a subtle horizontal divider rule."""
        with self.sync_frame():
            self.rich.rule(title, style="jarvis.rule")
