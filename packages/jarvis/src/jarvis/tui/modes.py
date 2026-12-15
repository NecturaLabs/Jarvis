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
            PermissionMode.READ_ONLY: "Read files only",
            PermissionMode.ASK: "Asks before edits and most commands",
            PermissionMode.AUTO_EDIT: "Edits files, asks before most commands",
            PermissionMode.PLAN: "Proposes steps, no edits or commands",
            PermissionMode.YOLO: "No local prompts, skips repeats",
            PermissionMode.YOLOFR: "No local prompts, allows repeats",
        }[self]

    @property
    def help_text(self) -> str:
        """Show what happens when an action needs permission."""
        return {
            PermissionMode.READ_ONLY: "Inspect files without editing them or running commands.",
            PermissionMode.ASK: "Approve edits and most commands. Simple reads run automatically.",
            PermissionMode.AUTO_EDIT: (
                "Jarvis edits files and runs simple file commands in approved folders. "
                "Other commands ask first unless already approved for this session."
            ),
            PermissionMode.PLAN: "Research and suggest steps. Switch modes to make changes.",
            PermissionMode.YOLO: (
                "Run local edits and commands without asking. Skip duplicates and check where "
                "instructions came from."
            ),
            PermissionMode.YOLOFR: (
                "Run local actions without asking, even repeats and instructions from websites. "
                "Remote permissions stay the same."
            ),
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
