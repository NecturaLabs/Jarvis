"""Describe one plugin repository change in the CLI and audit log."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

MAX_AUDITED_FILES = 100  # changed file names one audit event lists (it says how many there were)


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
                return f"{self.name}: downloaded {self.after[:12]}"
            case "updated":
                more = f" and now names {', '.join(self.new_sources)}" if self.new_sources else ""
                return f"{self.name}: {self.before[:12]} → {self.after[:12]}{more}"
            case "current":
                return f"{self.name}: up to date at {self.after[:12]}"
            case "held":
                what = "new commit" if self.before else "first download of"
                return (
                    f"{self.name}: {what} {self.after[:12]} is held until "
                    f"{_when(self.until)}; "
                    f"`jarvisctl plugins review {self.name}` shows what changed"
                )
            case "failed":
                return f"{self.name}: failed ({self.error})"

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
