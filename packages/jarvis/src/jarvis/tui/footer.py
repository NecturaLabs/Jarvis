"""Fit prompt status and indicators to the available terminal columns."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.utils import get_cwidth

from jarvis.tui.console import sanitize_terminal
from jarvis.tui.modes import PermissionMode

if TYPE_CHECKING:
    from jarvis.config import Effort


@dataclass(slots=True)
class StatusInfo:
    """Live values shown in the composer's single-line bottom toolbar."""

    cwd: str
    branch: str = ""
    model: str = "remote"
    effort: Effort = "low"
    context_pct: int | None = None
    mode: PermissionMode = PermissionMode.ASK
    spotify_linked: bool | None = None
    voice_state: str = "off"
    ptt_recording: bool = False
    ptt_key: str = "c-g"
    ctrl_c_hint: bool = False

    def session_line(self, width: int) -> FormattedText:
        """Align model and context opposite the project on roomy terminals."""
        model = sanitize_terminal(self.model).upper()
        context = "—" if self.context_pct is None else f"{self.context_pct}%"
        right = f"{model} {self.effort.upper()}   CTX {context}"
        if get_cwidth(right) >= width - 2:
            right = f"{self.effort.upper()}   CTX {context}"
        left = self._location(width - get_cwidth(right) - 2)
        space = max(0, width - get_cwidth(right) - get_cwidth(left) - 2)
        return FormattedText([("class:toolbar.dim", " " + left + " " * space + right)])

    def _location(self, room: int) -> str:
        location = sanitize_terminal(self.cwd + (f" ({self.branch})" if self.branch else ""))
        if get_cwidth(location) + 2 > room:
            location = sanitize_terminal(self.cwd.rsplit("/", 1)[-1])
        return location if get_cwidth(location) + 2 <= room else ""

    def toolbar_text(self, width: int = 100, *, separate: bool = False) -> FormattedText:
        """Keep active input and permission indicators visible before optional details."""
        indicators = self._indicators(separate=separate)
        available = max(0, width - 2)
        indicators = [(style, text) for style, text in indicators if text]
        while len(indicators) > 1 and get_cwidth(" · ".join(t for _, t in indicators)) > available:
            indicators.pop()
        if get_cwidth(indicators[0][1]) > available:
            indicators[0] = (indicators[0][0], indicators[0][1][:available])
        room = available - get_cwidth(" · ".join(t for _, t in indicators))
        location = "" if separate else self._location(room)
        hint = " (Shift+Tab to cycle)"
        show_hint = get_cwidth(location) + len(hint) + 2 <= room
        parts = [("class:toolbar.dim", " ")]
        for index, part in enumerate(indicators):
            if index:
                parts.append(("class:toolbar.dim", " · "))
            parts.append(part)
            if show_hint and part[1] == self.mode.label:
                parts.append(("class:toolbar.dim", hint))
                room -= len(hint)
        parts.append(("class:toolbar.dim", " " * (room - get_cwidth(location)) + location))
        return FormattedText(parts)

    def _indicators(self, *, separate: bool) -> list[tuple[str, str]]:
        parts: list[tuple[str, str]] = []
        if self.ctrl_c_hint:
            parts.append(("class:toolbar.warn", "Press Ctrl+C again to exit"))
        if self.ptt_recording:
            parts.append(("class:toolbar.rec", f"● REC ({self.ptt_key} stop)"))
        elif self.voice_state != "off":
            parts.append(("class:toolbar.rec", f"● MIC:{self.voice_state}"))
        style = {
            PermissionMode.ASK: "class:toolbar.mode",
            PermissionMode.AUTO_EDIT: "class:toolbar.warn",
            PermissionMode.YOLO: "class:toolbar.rec",
        }[self.mode]
        parts.append((style, self.mode.label))
        if not separate:
            parts.append(("class:toolbar.dim", self.effort))
        if not separate and self.context_pct is not None:
            parts.append(("class:toolbar.dim", f"ctx:{self.context_pct}%"))
        if self.spotify_linked:
            parts.append(("class:toolbar.ok", "Spotify"))
        return parts
