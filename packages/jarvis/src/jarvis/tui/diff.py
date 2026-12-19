"""Syntax-colored unified diff renderer for file edits in the inline TUI."""

from __future__ import annotations

import difflib
from typing import Final

from rich.cells import chop_cells
from rich.text import Text

from jarvis.tui.console import sanitize_terminal

DEFAULT_MAX_DIFF_LINES: Final = 60


class DiffText(Text):
    """Rendered excerpt with counts for the whole file."""

    summary: str = "No line changes"


def render_unified_diff(
    rel_path: str,
    before: str,
    after: str,
    *,
    max_lines: int = DEFAULT_MAX_DIFF_LINES,
    width: int = 100,
) -> DiffText:
    """Return a Rich `Text` unified diff between `before` and `after`, capped at `max_lines`."""
    raw_lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            lineterm="",
            n=2,
        )
    )
    out = DiffText()
    if not raw_lines:
        out.append("  (no line changes)", style="jarvis.muted")
        return out

    added = sum(line.startswith("+") for line in raw_lines[2:])
    removed = sum(line.startswith("-") for line in raw_lines[2:])
    out.summary = f"+{added} -{removed}"
    shown = raw_lines[:max_lines]
    for index, line in enumerate(shown):
        if index:
            out.append("\n")
        clean = "\n    ".join(chop_cells(sanitize_terminal(line).expandtabs(4), max(1, width - 5)))
        if clean.startswith(("+++", "---")):
            out.append(f"  {clean}", style="bold")
        elif clean.startswith("@@"):
            out.append(f"  {clean}", style="jarvis.diff.hunk")
        elif clean.startswith("+"):
            out.append(f"  {clean}", style="jarvis.diff.add")
        elif clean.startswith("-"):
            out.append(f"  {clean}", style="jarvis.diff.del")
        else:
            out.append(f"  {clean}", style="jarvis.muted")

    remaining = len(raw_lines) - len(shown)
    if remaining > 0:
        out.append(f"\n  … +{remaining} more diff lines", style="jarvis.muted")
    return out
