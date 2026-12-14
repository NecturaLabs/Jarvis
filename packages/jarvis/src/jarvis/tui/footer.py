"""Fit prompt status and indicators to the available terminal columns."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.utils import get_cwidth

from jarvis.tui.modes import PermissionMode
from jarvis.tui.viewport import fit

if TYPE_CHECKING:
    from rich.text import Text

    from jarvis.config import Effort


_HINT_COLUMNS = 56
_FULL_HINT_COLUMNS = 88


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
    shell_allowed: bool = False
    ctrl_c_hint: bool = False
    notice: str = ""
    title: str = ""
    resources: tuple[tuple[str, int], ...] = ()
    ci: str = ""
    revision: str = ""
    declarations: int | None = None
    tests: str = ""
    steps: deque[Text] = field(default_factory=lambda: deque(maxlen=64))

    def resource_line(self, room: int) -> str:
        """Fit complete counter labels, never a partial reading."""
        parts = [f"{label} {value:>2}%" for label, value in self.resources]
        while parts and len("   ".join(parts)) > room:
            parts.pop()
        return "   ".join(parts)

    def project_details(self) -> list[tuple[str, str]]:
        """Expose full values in Status even when the editor has no room for them."""
        rows = []
        if self.branch:
            rows.append(("Branch", self.branch))
        if self.spotify_linked is not None:
            rows.append(("Spotify", "Connected" if self.spotify_linked else "Disconnected"))
        if self.resources:
            rows.append(("System", self.resource_line(100)))
        if self.ci:
            rows.append(("CI", f"{self.ci} ({self.revision})"))
        if self.declarations:
            rows.append(("Test definitions", f"{self.declarations:,}"))
        if self.tests:
            rows.append(("Last local run", self.tests))
        return rows

    def session_line(self, width: int) -> FormattedText:
        """Reserve the left of the footer for permissions and project status."""
        return self.toolbar_text(width, separate=True)

    def _session_parts(self, room: int) -> tuple[list[tuple[str, str]], str]:
        ci = f"CI {self.ci}" if self.ci else ""
        context = f"ctx {self.context_pct}%" if self.context_pct is not None else ""
        tests = f"Local {self.tests}" if self.tests else ""
        if not tests and self.declarations:
            tests = f"~{self.declarations:,} tests"
        if room < len(ci) + 12:
            ci = ""
        room -= len(ci) + 3 if ci else 0
        label = self.cwd if self.branch and not self.title else ""
        if self.branch and not self.title:
            remaining = room - get_cwidth(label) - len(" ()") - 3
            if remaining > 1:
                label += f" ({fit(self.branch, min(remaining, 20))})"
        left: list[tuple[str, str]] = []
        if label and room > len(" · …"):
            name = fit(label, min(room - 3, 48))
            left.append(("", name))
            room -= get_cwidth(name) + 3
        if ci:
            style = {"passing": "ok", "failing": "rec", "running": "warn"}.get(self.ci, "dim")
            left.append(("class:toolbar." + style, ci))
        right = []
        for item in (tests, context):
            if item and len(item) + 3 <= room:
                right.append(item)
                room -= len(item) + 3
        if metrics := self.resource_line(room - 3):
            right.append(metrics)
        return left, "   ".join(right)

    def _location(self, room: int) -> str:
        location = fit(self.cwd + (f" ({self.branch})" if self.branch else ""), room)
        if get_cwidth(location) + 2 > room:
            location = fit(self.cwd.rsplit("/", 1)[-1], room)
        return location if get_cwidth(location) + 2 <= room else ""

    def toolbar_text(self, width: int = 100, *, separate: bool = False) -> FormattedText:
        """Keep active input and permission indicators visible before optional details."""
        available = max(0, width - 2)
        indicators = self._fit_indicators(available, separate=separate)
        room = available - get_cwidth(" · ".join(t for _, t in indicators))
        if self.notice and room > len(" · …"):
            indicators.append(("class:toolbar.warn", fit(self.notice, room - 3)))
            room -= get_cwidth(indicators[-1][1]) + 3
        hint = " (Shift+Tab to cycle)"
        if separate:
            hint = " (Shift+Tab)" if width < _FULL_HINT_COLUMNS else hint
            if width < _HINT_COLUMNS or room < len(hint) + 21 or self.notice:
                hint = ""
            room -= len(hint)
            extra, location = self._session_parts(room)
            indicators.extend(extra)
            room -= sum(get_cwidth(value) + 3 for _, value in extra)
        else:
            location = self._location(room)
        show_hint = separate or get_cwidth(location) + len(hint) + 2 <= room
        parts = [("class:toolbar.dim", " ")]
        for index, part in enumerate(indicators):
            if index:
                parts.append(("class:toolbar.dim", " · "))
            parts.append(part)
            if show_hint and part[1] == self.mode.label:
                parts.append(("class:toolbar.dim", hint))
                if not separate:
                    room -= len(hint)
        parts.append(("class:toolbar.dim", " " * (room - get_cwidth(location)) + location))
        return FormattedText(parts)

    def _fit_indicators(self, available: int, *, separate: bool) -> list[tuple[str, str]]:
        indicators = self._indicators(separate=separate)
        if self.ctrl_c_hint or self.ptt_recording or self.voice_state != "off":
            core = next(i for i, (_, text) in enumerate(indicators) if text == self.mode.label)
            if get_cwidth(" · ".join(t for _, t in indicators[: core + 1])) > available:
                indicators = self._indicators(separate=separate, compact=True)
        indicators = [(style, text) for style, text in indicators if text]
        while len(indicators) > 1 and get_cwidth(" · ".join(t for _, t in indicators)) > available:
            indicators.pop()
        if get_cwidth(indicators[0][1]) > available:
            indicators[0] = (indicators[0][0], fit(indicators[0][1], available))
        return indicators

    def _indicators(self, *, separate: bool, compact: bool = False) -> list[tuple[str, str]]:
        parts: list[tuple[str, str]] = []
        if self.ptt_recording:
            key = self.ptt_key.replace("c-", "Ctrl+").replace("Ctrl+g", "Ctrl+G")
            parts.append(("class:toolbar.rec", "REC" if compact else f"● REC ({key} stop)"))
        elif self.voice_state != "off":
            parts.append(("class:toolbar.rec", "MIC" if compact else f"● MIC:{self.voice_state}"))
        if self.ctrl_c_hint:
            parts.append(
                (
                    "class:toolbar.warn",
                    "Ctrl+C"
                    if compact and (self.ptt_recording or self.voice_state != "off")
                    else "Ctrl+C exit"
                    if compact
                    else "Press Ctrl+C again to exit",
                )
            )
        style = {
            PermissionMode.ASK: "class:toolbar.mode",
            PermissionMode.AUTO_EDIT: "class:toolbar.warn",
            PermissionMode.YOLO: "class:toolbar.rec",
        }[self.mode]
        parts.append(
            (
                style,
                "Auto" if compact and self.mode == PermissionMode.AUTO_EDIT else self.mode.label,
            )
        )
        if self.shell_allowed and self.mode != PermissionMode.YOLO:
            parts.append(("class:toolbar.warn", "Shell allowed"))
        if not separate:
            parts.append(("class:toolbar.dim", self.effort))
        if not separate and self.context_pct is not None:
            parts.append(("class:toolbar.dim", f"ctx:{self.context_pct}%"))
        if self.spotify_linked and not separate:
            parts.append(("class:toolbar.ok", "Spotify"))
        return parts
