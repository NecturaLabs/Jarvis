"""Syntax-colored unified diff renderer for file edits in the inline TUI."""

from __future__ import annotations

import difflib
from typing import Final

from rich.text import Text

from jarvis.tui.console import sanitize_terminal

DEFAULT_MAX_DIFF_LINES: Final = 60


def render_unified_diff(
    rel_path: str,
    before: str,
    after: str,
    *,
    max_lines: int = DEFAULT_MAX_DIFF_LINES,
) -> Text:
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
    out = Text()
    if not raw_lines:
        out.append("  (no line changes)", style="jarvis.muted")
        return out

    shown = raw_lines[:max_lines]
    for index, line in enumerate(shown):
        if index:
            out.append("\n")
        clean = sanitize_terminal(line)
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
