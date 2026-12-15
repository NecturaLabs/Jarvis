"""Summarize this turn's confirmed writes using only the snapshots returned by the editor."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from rich.text import Text

from jarvis.redact import redact
from jarvis.tui.console import sanitize_terminal
from jarvis.tui.diff import render_unified_diff

if TYPE_CHECKING:
    from jarvis.agent import CallShown

_MAX_CHARS = 2 * 1024 * 1024


@dataclass(slots=True)
class _File:
    original: str = field(default="", repr=False)
    latest: str = field(default="", repr=False)
    since: int | None = None
    unavailable: str = ""
    refused: int = 0
    failed: int = 0

    def describe(self, exits: list[int]) -> str:
        parts: list[str] = []
        if self.since is not None:
            parts.append(
                self.unavailable
                or render_unified_diff("", self.original, self.latest, max_lines=0).summary
            )
            codes = exits[self.since :]
            if codes:
                label = "check exit" if len(codes) == 1 else "check exits"
                parts.append(f"{label} " + ", ".join(map(str, codes)))
            else:
                parts.append("no later check")
        if self.refused:
            parts.append(f"denied x{self.refused}")
        if self.failed:
            parts.append(f"unsuccessful x{self.failed}")
        return " · ".join(parts)


@dataclass(slots=True)
class Changes:
    """List check exits after each last edit. A check's coverage is unknown."""

    files: dict[str, _File] = field(default_factory=dict[str, _File], repr=False)
    exits: list[int] = field(default_factory=list[int])
    retained: int = 0

    def record(self, call: CallShown) -> None:
        """Count only completed edits. External changes break the chain of revisions."""
        if call.op == "run_command" and call.check_exit is not None:
            self.exits.append(call.check_exit)
        path = call.args.get("path")
        if call.op != "write_file" or not isinstance(path, str) or not path:
            return
        item = self.files.setdefault(path, _File())
        if not call.ok:
            if call.reason in {"denied", "edit_denied"}:
                item.refused += 1
            else:
                item.failed += 1
            return
        if call.change is None:
            item.unavailable = "written, counts unavailable"
        elif not item.unavailable:
            before, after = call.change
            if item.since is not None and item.latest != before:
                item.unavailable = "intervening change"
            else:
                original = before if item.since is None else item.original
                size = (
                    self.retained
                    - len(item.original)
                    - len(item.latest)
                    + len(original)
                    + len(after)
                )
                if size > _MAX_CHARS:
                    item.unavailable = "written, counts unavailable"
                else:
                    item.original, item.latest = original, after
                    self.retained = size
        item.since = len(self.exits)

    def summary(self) -> Text:
        """Return one row per attempted file. Only redacted labels reach the terminal."""
        out = Text("File changes", style="jarvis.tool")
        for path, item in self.files.items():
            label = " ".join(sanitize_terminal(redact(path)).split())
            out.append(f"\n{label} · {item.describe(self.exits)}", style="jarvis.muted")
        return out
