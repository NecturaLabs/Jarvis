"""Selection and links in the visible terminal grid."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from prompt_toolkit.application import get_app
from prompt_toolkit.layout.screen import Char
from prompt_toolkit.mouse_events import MouseButton, MouseEventType
from prompt_toolkit.utils import get_cwidth

from jarvis.client import gate

if TYPE_CHECKING:
    from prompt_toolkit.layout.screen import Screen
    from prompt_toolkit.mouse_events import MouseEvent

type Cell = tuple[int, int]  # row, column
_LINK = re.compile(r"\x1b\]8;[^;\x1b]*;([^\x1b]*)\x1b\\")
_SGR = re.compile(r"\x1b\[[0-9;:]*m")
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
NOTICE_SECONDS = 3


def addresses(text: str) -> list[tuple[int, str]]:
    """Find plain links before the terminal wraps them."""
    return [(m.start(), _trim(m.group())) for m in _URL.finditer(text)]


def _trim(url: str) -> str:
    pairs = {")": "(", "]": "[", "}": "{"}
    excess = {end: url.count(end) - url.count(start) for end, start in pairs.items()}
    url = url.rstrip(".,:;!?")
    while excess.get(url[-1], 0) > 0:
        excess[url[-1]] -= 1
        url = url[:-1].rstrip(".,:;!?")
    return url


@lru_cache(maxsize=1)
def _links(text: str) -> dict[Cell, str]:
    """Preserve Rich's hyperlink destinations independently of their visible labels."""
    found: dict[Cell, str] = {}
    for y, row in enumerate(text.splitlines()):
        line = _SGR.sub("", row)
        x = start = 0
        active = ""
        for mark in _LINK.finditer(line):
            end = x + get_cwidth(line[start : mark.start()])
            if active:
                for column in range(x, end):
                    found[y, column] = active
            active = mark[1]
            x, start = end, mark.end()
        if active:
            for column in range(x, x + get_cwidth(line[start:])):
                found[y, column] = active
        if "://" in line:
            plain = _LINK.sub("", line)
            for index, url in addresses(plain):
                left = get_cwidth(plain[:index])
                for column in range(left, left + get_cwidth(url)):
                    found.setdefault((y, column), url)
    return found


@dataclass
class Pointer:
    """Track one drag or click. Nothing enters the permanent transcript."""

    start: Cell | None = None
    end: Cell | None = None
    screen: Screen | None = None
    width: int = 0
    top: int = 0
    history: str = ""
    message: str = ""
    until: float = 0
    scheduled: tuple[int, float] | None = None

    def reset(self) -> None:
        """Discard a drag when its coordinates no longer refer to the same page."""
        self.start = self.end = None

    def notice(self) -> str:
        """Only show the latest clipboard outcome for three seconds."""
        remaining = self.until - time.monotonic()
        if remaining <= 0 or not self.message:
            return ""
        app = get_app()
        if app.loop and self.scheduled != (id(app.loop), self.until):
            app.loop.call_later(remaining, app.invalidate)
            self.scheduled = id(app.loop), self.until
        return self.message

    def _say(self, message: str) -> None:
        self.message = message
        self.until = time.monotonic() + NOTICE_SECONDS
        get_app().invalidate()

    def draw(self, screen: Screen, width: int, top: int, history: str) -> None:
        """Paint the selected cells on this render, leaving ANSI and stored text intact."""
        if self.width != width or self.top != top or self.history != history:
            self.reset()
        self.screen, self.width, self.top, self.history = screen, width, top, history
        if self.start and self.end:
            self._selected(highlight=True)

    def _selected(self, *, highlight: bool = False) -> str:
        if not self.start or not self.end or not self.screen:
            return ""
        (first, left), (last, right) = sorted((self.start, self.end))
        lines: list[str] = []
        for y in range(first, last + 1):
            cells = self.screen.data_buffer[y]
            start = left if y == first else 0
            stop = right + 1 if y == last else self.width
            if start and not cells[start].char:
                start -= 1
            row = []
            for x in range(start, stop):
                cell = cells[x]
                row.append(cell.char)
                if highlight:
                    cells[x] = Char(cell.char, cell.style + " reverse")
            lines.append("".join(row).rstrip())
        return "\n".join(lines)

    def handle(self, event: MouseEvent) -> None:
        """Click to open a web link. A drag over a link selects its label instead."""
        point = (event.position.y, event.position.x)
        if event.event_type == MouseEventType.MOUSE_DOWN:
            self.reset()
            self.message = ""
            if event.button == MouseButton.LEFT:
                self.start = point
        elif self.start and event.event_type == MouseEventType.MOUSE_MOVE:
            if event.button == MouseButton.LEFT:
                self.end = point
        elif self.start and event.event_type == MouseEventType.MOUSE_UP:
            self._finish(point, event.button)

    def _finish(self, point: Cell, button: MouseButton) -> None:
        start, moved = self.start, self.end is not None
        self.end = point
        text = self._selected()
        self.reset()
        if button not in {MouseButton.LEFT, MouseButton.UNKNOWN}:
            return
        if point == start and not moved:
            link = _links(self.history).get((point[0] - self.top, point[1]))
            if link and not gate.open_web_link(link):
                self._say("Could not open link")
        elif text.strip():
            if gate.copy_selection(text):
                self._say(f"Copied {len(text)} chars to clipboard")
            else:
                self._say("Clipboard unavailable · Shift+drag to select")
