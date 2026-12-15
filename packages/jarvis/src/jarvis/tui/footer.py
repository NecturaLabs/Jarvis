"""Fit prompt status and indicators to the available terminal columns."""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.utils import get_cwidth

from jarvis.tui.console import usage_color
from jarvis.tui.media import MediaDraft
from jarvis.tui.modes import PermissionMode
from jarvis.tui.sources import Sources
from jarvis.tui.viewport import fit

if TYPE_CHECKING:
    from rich.text import Text

    from jarvis.config import Effort, TimeFormat
    from jarvis.tui.monitor import Resources


_HINT_COLUMNS = 56
_FULL_HINT_COLUMNS = 88


def key_parts(text: str, style: str = "dim") -> list[tuple[str, str]]:
    """Keep shortcut names in the terminal foreground independently of their descriptions."""
    chunks = re.split(r"\b(SHIFT\+TAB|CTRL\+[A-Z0-9]+|ENTER|ESC)\b", text)
    return [("nodim" if i % 2 else style, chunk) for i, chunk in enumerate(chunks) if chunk]


def metric_parts(line: str) -> list[tuple[str, str]]:
    """Color each complete reading by its percentage, leaving labels and padding neutral."""
    parts: list[tuple[str, str]] = []
    start = 0
    pattern = r"\b(?:CTX|CPU|RAM|GPU|VRAM) +(\d+(?:\.\d+)?/\d+ GB \((\d+)%\)|(\d+)%)"
    for match in re.finditer(pattern, line):
        reading, memory_pct, plain_pct = match.groups()
        style = usage_color(int(memory_pct or plain_pct)) or "dim"
        parts.extend((("", line[start : match.start(1)]), (style, reading)))
        start = match.end()
    if start < len(line):
        parts.append(("", line[start:]))
    return parts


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
    time_format: TimeFormat = "12h"
    while_working: str = "steer"
    vision: bool | None = None
    media: MediaDraft = field(default_factory=MediaDraft)
    shell_allowed: bool = False
    ctrl_c_hint: bool = False
    notice: str = ""
    title: str = ""
    update: str = ""
    update_target: str = ""
    resources: Resources = ()
    ci: str = ""
    revision: str = ""
    declarations: int | None = None
    tests: str = ""
    steps: deque[Text] = field(default_factory=lambda: deque(maxlen=64))
    sources: Sources = field(default_factory=Sources)

    def resource_line(self, room: int) -> str:
        """Keep the percentages visible before spending spare columns on capacities."""
        parts: list[str] = []
        expanded: dict[int, str] = {}
        for label, value in self.resources:
            percent = value if isinstance(value, int) else value.percent
            compact = f"{label} {percent:>2}%"
            width = len(compact) + (1 if parts else 0)
            if width > room:
                break
            room -= width
            if not isinstance(value, int):
                expanded[len(parts)] = f"{label} {value.used_gb}/{value.total_gb} GB ({percent}%)"
            parts.append(compact)
        for index, reading in expanded.items():
            extra = len(reading) - len(parts[index])
            if extra <= room:
                parts[index] = reading
                room -= extra
        return ("   " if room >= 2 * (len(parts) - 1) else " ").join(parts)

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
        context = f"CTX {self.context_pct}%" if self.context_pct is not None else ""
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
            left.append(("class:toolbar.dim", name))
            room -= get_cwidth(name) + 3
        if ci:
            style = {"passing": "ok", "failing": "rec", "running": "warn"}.get(self.ci, "dim")
            left.append(("class:toolbar." + style, ci))
        right = []
        for item in (tests, context):
            if item and len(item) + 3 <= room:
                right.append(item)
                room -= len(item) + 1
        if metrics := self.resource_line(room - 1):
            right.append(metrics)
            room -= len(metrics) + 1
        return left, ("   " if room >= 2 * len(right) else " ").join(right)

    def _location(self, room: int) -> str:
        location = fit(self.cwd + (f" ({self.branch})" if self.branch else ""), room)
        if get_cwidth(location) + 2 > room:
            location = fit(self.cwd.rsplit("/", 1)[-1], room)
        return location if get_cwidth(location) + 2 <= room else ""

    def _mode_hint(self, width: int, *, separate: bool) -> str:
        if self.mode is PermissionMode.READ_ONLY:
            return ""
        if separate and width < _FULL_HINT_COLUMNS:
            return " (SHIFT+TAB)"
        return " (SHIFT+TAB to cycle)"

    def toolbar_text(self, width: int = 100, *, separate: bool = False) -> FormattedText:
        """Keep active input and permission indicators visible before optional details."""
        available = max(0, width - 2)
        indicators = self._fit_indicators(available, separate=separate)
        room = available - get_cwidth(" · ".join(t for _, t in indicators))
        if self.notice and room > len(" · …"):
            indicators.append(("class:toolbar.warn", fit(self.notice, room - 3)))
            room -= get_cwidth(indicators[-1][1]) + 3
        hint = self._mode_hint(width, separate=separate)
        if separate:
            if width < _HINT_COLUMNS or room < len(hint) + 21 or self.notice:
                hint = ""
            explanation = " · " + self.mode.description
            room -= len(hint)
            extra, location = self._session_parts(room)
            spare = room - len(explanation)
            if not self.notice and spare > 0 and self._session_parts(spare) == (extra, location):
                hint = explanation + hint
                room = spare
            indicators.extend(extra)
            room -= sum(get_cwidth(value) + 3 for _, value in extra)
        else:
            location = self._location(room)
        show_hint = separate or get_cwidth(location) + len(hint) + 2 <= room
        parts = [("class:toolbar.dim", " ")]
        for index, part in enumerate(indicators):
            if index:
                parts.append(("class:toolbar.dim", " · "))
            parts.extend(key_parts(part[1], part[0]))
            if show_hint and part[1] == self.mode.label:
                parts.extend(key_parts(hint, "class:toolbar.dim"))
                if not separate:
                    room -= len(hint)
        tail = " " * (room - get_cwidth(location)) + location
        if separate:
            parts.extend(metric_parts(tail))
        else:
            parts.append(("", tail))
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
            key = self.ptt_key.replace("c-", "CTRL+").upper()
            parts.append(("class:toolbar.rec", "REC" if compact else f"● REC ({key} stop)"))
        elif self.voice_state != "off":
            parts.append(("class:toolbar.rec", "MIC" if compact else f"● MIC:{self.voice_state}"))
        if self.ctrl_c_hint:
            parts.append(
                (
                    "class:toolbar.warn",
                    "CTRL+C"
                    if compact and (self.ptt_recording or self.voice_state != "off")
                    else "CTRL+C exit"
                    if compact
                    else "Press CTRL+C again to exit",
                )
            )
        style = {
            PermissionMode.READ_ONLY: "class:toolbar.mode",
            PermissionMode.ASK: "class:toolbar.mode",
            PermissionMode.PLAN: "class:toolbar.ok",
            PermissionMode.AUTO_EDIT: "class:toolbar.warn",
            PermissionMode.YOLO: "class:toolbar.rec",
            PermissionMode.YOLOFR: "class:toolbar.rec",
        }[self.mode]
        parts.append(
            (
                style,
                "Auto" if compact and self.mode == PermissionMode.AUTO_EDIT else self.mode.label,
            )
        )
        if self.shell_allowed and self.mode not in {PermissionMode.YOLO, PermissionMode.YOLOFR}:
            parts.append(("class:toolbar.warn", "Shell allowed"))
        if not separate:
            parts.append(("class:toolbar.dim", self.effort))
        if not separate and self.context_pct is not None:
            parts.append(("class:toolbar.dim", f"CTX:{self.context_pct}%"))
        if self.spotify_linked and not separate:
            parts.append(("class:toolbar.ok", "Spotify"))
        return parts
