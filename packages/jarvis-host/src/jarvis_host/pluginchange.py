"""Describe one plugin repository change in the CLI and audit log."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

from jarvis import contract

_SAID: Final[dict[str, str]] = contract.PLUGINS["said"]
# Changed file names one audit event lists (it says how many there were).
MAX_AUDITED_FILES: Final[int] = contract.PLUGINS["limits"]["audited_files"]


@dataclass(frozen=True, slots=True)
class Change:
    """What one download or update did to one repository."""

    name: str
    action: Literal["downloaded", "updated", "current", "held", "failed"]
    before: str = ""
    after: str = ""
    error: str = ""
    files: tuple[str, ...] = ()  # updated: every file that changed between the two commits
    skill_files: tuple[str, ...] = ()  # updated: those of them the loader reads as skills
    new_sources: tuple[str, ...] = ()  # updated: plugin repositories its marketplace now names
    until: float = 0.0  # held: when the next commit may be used (seconds since the epoch)
    repeat: bool = False  # held: the same commit and time as the last run said

    def line(self) -> str:
        """Return the line `jarvisctl plugins update` prints for it."""
        match self.action:
            case "downloaded":
                return _SAID["downloaded"].format(name=self.name, after=self.after[:12])
            case "updated":
                sources = ", ".join(self.new_sources)
                return _SAID["updated"].format(
                    name=self.name,
                    before=self.before[:12],
                    after=self.after[:12],
                    names=_SAID["names"].format(sources=sources) if sources else "",
                )
            case "current":
                return _SAID["current"].format(name=self.name, after=self.after[:12])
            case "held":
                return _SAID["held"].format(
                    name=self.name,
                    what=_SAID["held_new" if self.before else "held_first"],
                    after=self.after[:12],
                    until=_when(self.until),
                )
            case "failed":
                return _SAID["failed"].format(name=self.name, why=self.error)

    def audit(self) -> dict[str, object]:
        """Return the fields of the audit event that records it."""
        fields: dict[str, object] = {
            "name": self.name,
            "result": self.action,
            "before": self.before,
            "after": self.after,
            "error": self.error,
        }
        if self.action == "updated":
            fields |= {
                "files": list(self.files[:MAX_AUDITED_FILES]),
                "files_total": len(self.files),
                "skill_files": list(self.skill_files[:MAX_AUDITED_FILES]),
                "new_sources": list(self.new_sources[:MAX_AUDITED_FILES]),
            }
        if self.action == "held":
            fields["until"] = _when(self.until)
        return fields


def _when(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M UTC")
