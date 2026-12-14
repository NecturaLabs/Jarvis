"""Format terminal tool calls, results and file changes without running operations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from rich.text import Text

from jarvis.tui.console import sanitize_terminal
from jarvis.tui.diff import render_unified_diff

if TYPE_CHECKING:
    from jarvis.agent import CallShown

_COMPACT_LINES: Final = 4
_COMPACT_CHARS: Final = 240


def tool_badge(call: CallShown) -> tuple[str, str]:
    """Return `(short_title, compact_arg_summary)` for one tool call."""
    args = call.args
    op = call.op
    fields = {
        "read_file": ("Read", "path", ""),
        "write_file": ("Write", "path", ""),
        "list_files": ("List", "path", "."),
        "list_dir": ("List", "path", "."),
        "search_files": ("Search", "query", ""),
        "run_command": ("Bash", "command", ""),
        "web_read": ("Web", "url", ""),
        "web_search": ("Search", "query", ""),
        "calculate": ("Calculate", "expression", ""),
    }
    if op in fields:
        title, field_name, default = fields[op]
        return title, str(args.get(field_name, default))
    if op.startswith("spotify_"):
        return "Spotify", f"{op.removeprefix('spotify_')} {args.get('query', '')}".strip()
    if op.startswith("artifact_"):
        return "Artifact", f"{op.removeprefix('artifact_')} {args.get('path', '')}".strip()
    if op.startswith("workspace_"):
        return "Workspace", f"{op.removeprefix('workspace_')} {args.get('path', '')}".strip()
    summary = ", ".join(f"{k}={v}" for k, v in list(args.items())[:2])
    return op, summary


def activity_label(call: CallShown) -> str:
    """Name the current action without echoing arguments into the status line."""
    if call.op == "web_search":
        return "Searching the web"
    title, _ = tool_badge(call)
    return {
        "Read": "Reading file",
        "List": "Listing files",
        "Write": "Writing file",
        "Search": "Searching files",
        "Bash": "Running command",
        "Web": "Reading page",
    }.get(title, f"Using {title}")


SUMMARY_WIDTH = 80


def format_tool_block(
    call: CallShown,
    *,
    expanded: bool = False,
    diff_before: str | None = None,
    diff_after: str | None = None,
) -> Text:
    """Format one completed tool call for permanent terminal scrollback."""
    title, summary = tool_badge(call)
    dot_style = "jarvis.ok" if call.ok else "jarvis.err"
    out = Text()
    out.append("● ", style=dot_style)
    out.append(sanitize_terminal(title), style="jarvis.tool")
    if summary:
        short = summary if len(summary) <= SUMMARY_WIDTH else summary[: SUMMARY_WIDTH - 3] + "…"
        out.append(f"({sanitize_terminal(short)})", style="jarvis.muted")
    if call.seconds is not None:
        out.append(f"  {call.seconds:.1f}s", style="jarvis.muted")

    if call.op == "write_file" and diff_before is not None and diff_after is not None:
        out.append("\n")
        out.append_text(
            render_unified_diff(
                str(call.args.get("path", "file")),
                diff_before,
                diff_after,
                max_lines=120 if expanded else 30,
            )
        )
        return out

    body = sanitize_terminal((call.text or "").strip())
    if not body:
        return out
    lines = body.splitlines()
    if not expanded and call.ok and call.op == "read_file":
        count = len(lines)
        out.append(f"\n  └ Read {count} {'line' if count == 1 else 'lines'}", style="jarvis.muted")
    else:
        limit = 80 if expanded else _COMPACT_LINES
        for index, line in enumerate(lines[:limit]):
            prefix = "  └ " if index == 0 else "    "
            clean = line if expanded or len(line) <= _COMPACT_CHARS else line[:120] + "…"
            out.append(f"\n{prefix}{clean}", style="jarvis.muted")
        if len(lines) > limit:
            out.append(f"\n    … +{len(lines) - limit} lines", style="jarvis.muted")
    return out
