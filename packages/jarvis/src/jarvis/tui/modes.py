"""Permission modes cycled with `Shift+Tab` in the `jarvis` inline TUI (ADR 0062)."""

from __future__ import annotations

from enum import StrEnum


class PermissionMode(StrEnum):
    """How file edits and shell commands are approved during an interactive TUI session."""

    READ_ONLY = "read_only"
    ASK = "ask"
    AUTO_EDIT = "auto_edit"
    PLAN = "plan"
    YOLO = "yolo"
    YOLOFR = "yolofr"

    @property
    def label(self) -> str:
        """Short human label shown in the status bar."""
        if self is PermissionMode.READ_ONLY:
            return "Read-only"
        if self is PermissionMode.ASK:
            return "Ask"
        if self is PermissionMode.AUTO_EDIT:
            return "Auto-accept edits"
        if self is PermissionMode.PLAN:
            return "Plan"
        return "YOLOFR" if self is PermissionMode.YOLOFR else "YOLO"

    @property
    def description(self) -> str:
        """Explain the current permissions beside the mode in the footer."""
        return {
            PermissionMode.READ_ONLY: "Inspect only",
            PermissionMode.ASK: "Review changes",
            PermissionMode.AUTO_EDIT: "Review most commands",
            PermissionMode.PLAN: "Research without changes",
            PermissionMode.YOLO: "Skip local prompts",
            PermissionMode.YOLOFR: "No local prompts or repeat limits",
        }[self]

    @property
    def style(self) -> str:
        """Rich theme style name for this mode."""
        if self in {PermissionMode.ASK, PermissionMode.READ_ONLY, PermissionMode.PLAN}:
            return "jarvis.badge.ask"
        if self is PermissionMode.AUTO_EDIT:
            return "jarvis.badge.edit"
        return "jarvis.badge.yolo"


_ORDER: tuple[PermissionMode, ...] = (
    PermissionMode.ASK,
    PermissionMode.AUTO_EDIT,
    PermissionMode.PLAN,
    PermissionMode.YOLO,
    PermissionMode.YOLOFR,
)


def next_mode(current: PermissionMode) -> PermissionMode:
    """Cycle `Ask` -> `Auto-accept edits` -> `Plan` -> `YOLO` -> `YOLOFR` -> `Ask`."""
    if current is PermissionMode.READ_ONLY:
        return current
    idx = _ORDER.index(current)
    return _ORDER[(idx + 1) % len(_ORDER)]
