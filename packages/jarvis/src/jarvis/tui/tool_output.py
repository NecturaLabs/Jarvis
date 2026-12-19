"""Format terminal tool calls, results and file changes without running operations."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from rich.console import Console
from rich.text import Text

from jarvis import calc
from jarvis.agent.hooks import blocked_action
from jarvis.redact import redact
from jarvis.tui.console import sanitize_terminal
from jarvis.tui.diff import render_unified_diff
from jarvis.tui.viewport import fit

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.agent import CallShown

_RECOVERY_BLOCKS: Final = frozenset(
    {
        "credential_input",
        "unresolved_action",
        "recovery_full",
        "recovery_unavailable",
        "already_recorded",
    }
)
_COMPACT_LINES: Final = 4
_COMPACT_CHARS: Final = 240


def tool_badge(call: CallShown) -> tuple[str, str]:
    """Return `(short_title, compact_arg_summary)` for one tool call."""
    args = call.args
    op = call.op
    mode = args.get("mode", "shell")
    command_title = {"check": "Check", "shell": "Shell"}.get(str(mode), "Command")
    fields = {
        "read_file": ("Read", "path", ""),
        "write_file": ("Write", "path", ""),
        "list_files": ("List", "path", "."),
        "list_dir": ("List", "path", "."),
        "search_files": ("Search", "query", ""),
        "run_command": (command_title, "command", ""),
        "serve_site": ("Serve", "path", ""),
        "create_document": ("Create document", "output", ""),
        "edit_document": ("Edit document", "output", ""),
        "redact_docx": ("Redact Word", "output", ""),
        "redact_xlsx": ("Redact Excel", "output", ""),
        "redact_pdf": ("Redact PDF", "output", ""),
        "preview_open": ("Preview", "path", ""),
        "read_guide": ("Guide", "id", ""),
        "reddit_search": ("Reddit search", "query", ""),
        "reddit_read": ("Reddit read", "post_id", ""),
        "web_read": ("Web read", "url", ""),
        "web_search": ("Web search", "query", ""),
        "calculate": ("Calculate", "expression", ""),
    }
    if op in fields:
        title, field_name, default = fields[op]
        value = str(args.get(field_name, default))
        if field_name == "path":
            value = re.sub(r"(?i)^[a-z]:[\\/]users[\\/][^\\/]+(?=[\\/]|$)", "~", value)
        return title, value
    if op == "use_tools":
        return "Load tools", ", ".join(map(str, args.get("groups", [])))
    if op.startswith("spotify_"):
        return (
            "Spotify",
            f"{op.removeprefix('spotify_').replace('_', ' ')} {args.get('query', '')}".strip(),
        )
    if op.startswith("artifact_"):
        return (
            "Artifact",
            f"{op.removeprefix('artifact_')} {args.get('title') or args.get('path', '')}".strip(),
        )
    if op.startswith("workspace_"):
        return "Workspace", f"{op.removeprefix('workspace_')} {args.get('path', '')}".strip()
    return ("Plan" if op == "todo_write" else op), ""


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
        "Shell": "Running command",
        "Check": "Running check",
        "Reddit search": "Searching Reddit",
        "Reddit read": "Reading Reddit thread",
        "Web read": "Reading page",
    }.get(title, f"Using {title}")


SUMMARY_WIDTH = 80


def format_tool_block(  # ruff: ignore[too-many-parameters] - one result serves the display and step history
    call: CallShown,
    *,
    expanded: bool = False,
    diff_before: str | None = None,
    diff_after: str | None = None,
    width: int = 100,
    windows: bool = False,
    on_detail: Callable[[Text], None] | None = None,
) -> Text:
    """Format one completed tool call for permanent terminal scrollback."""
    body = _body(call)
    diff = None
    if call.ok and call.op == "write_file" and diff_before is not None and diff_after is not None:
        diff = render_unified_diff(
            redact(str(call.args.get("path", "file"))),
            redact(diff_before),
            redact(diff_after),
            max_lines=120,
            width=width,
        )
    if on_detail:
        on_detail(_step_detail(call, diff.plain if diff else body))
    out = _heading(call, expanded=expanded, width=width, windows=windows)

    if diff is not None:
        if expanded:
            out.append("\n")
            out.append_text(diff)
        else:
            out.append("  " + diff.summary, style="jarvis.muted")
        return out

    if not expanded and call.reason in _RECOVERY_BLOCKS | {"shell_check", "repeated"}:
        return out
    if not body or (
        call.ok
        and not expanded
        and (
            call.op in {"use_tools", "run_command", "read_guide", "serve_site"}
            or call.op.startswith("preview_")
        )
    ):
        return out
    out.append_text(_output(call, body, expanded=expanded, width=width, windows=windows))
    return out


def _output(call: CallShown, body: str, *, expanded: bool, width: int, windows: bool) -> Text:
    out = Text()
    if (
        not expanded
        and not call.ok
        and call.op.startswith("preview_")
        and body.startswith("{")
        and '"measurements"' in body
    ):
        body = "Preview unverified. See /steps for observations."
    branch = "  - " if windows else "  └ "
    lines = body.splitlines()
    if not expanded and call.ok and (note := _summary(call, body)):
        out.append("\n" + branch + fit(note, width - 5), style="jarvis.muted")
    else:
        limit = 80 if expanded else _COMPACT_LINES
        for index, line in enumerate(lines[:limit]):
            prefix = branch if index == 0 else "    "
            clean = line if expanded or not call.ok else fit(line, min(_COMPACT_CHARS, width - 5))
            if not call.ok:
                wrapped = Text(clean).wrap(Console(), max(1, width - 5))
                clean = "\n    ".join(row.plain.rstrip() for row in wrapped)
            out.append(f"\n{prefix}{clean}", style="jarvis.muted")
        if len(lines) > limit:
            out.append(f"\n    … +{len(lines) - limit} lines", style="jarvis.muted")
    return out


_POWERSHELL = re.compile(r'(?i)(powershell|pwsh)(?:\.exe)?\s+-NoProfile\s+-Command\s+"([^"]*)"\s*')


def _heading(call: CallShown, *, expanded: bool, width: int, windows: bool) -> Text:
    title, summary = tool_badge(call)
    status = tool_status(call)
    if call.reason == "repeated":
        summary = "duplicate"
    marker = ("OK " if windows else "✓ ") if call.ok else f"{status} · "
    if not windows and status == "Failed":
        marker = "\u00d7 Failed · "
    if windows and title == "Shell":
        if call.ok and (call.text or "").partition("\n")[0] == "exit 0":
            marker = "Exit 0 · "
        if not expanded and (match := _POWERSHELL.fullmatch(redact(summary))):
            title = "PowerShell" if match[1].lower() == "powershell" else "pwsh"
            summary = match[2]
    out = Text()
    out.append(marker, style=_marker_style(call))
    summary = redact(summary)
    out.append(sanitize_terminal(title), style="jarvis.tool")
    elapsed = "" if status in {"Skipped", "Blocked"} else _duration(call.seconds)
    if summary:
        room = max(0, width - out.cell_len - len(elapsed) - 3)
        if room:
            short = (
                sanitize_terminal(summary) if expanded else fit(summary, min(room, SUMMARY_WIDTH))
            )
            out.append(f" ({short})", style="jarvis.muted")
    out.append(elapsed, style="jarvis.muted")

    return out


def tool_status(call: CallShown) -> str:
    """Distinguish an executed failure from a skipped or withheld operation."""
    if call.cancelled:
        return "Cancelled"
    if call.reason in {"repeated", "shell_check"}:
        return "Skipped"
    if call.reason in _RECOVERY_BLOCKS | {
        "outside_target",
        "outside_effect",
        "edit_denied",
        "denied",
        "blocked",
    }:
        return "Blocked"
    return "Done" if call.ok else "Failed"


def _marker_style(call: CallShown) -> str:
    if tool_status(call) in {"Cancelled", "Skipped"}:
        return "jarvis.muted"
    if tool_status(call) == "Blocked":
        return "jarvis.warn"
    return "jarvis.ok" if call.ok else "jarvis.err"


def _body(call: CallShown) -> str:
    if call.reason == "repeated":
        return "This call already has a result."
    if call.reason == "shell_check":
        return "A shell interpreter cannot run as a direct check."
    if call.reason in {"outside_target", "outside_effect"}:
        return blocked_action(call.reason, call.source)
    if call.reason == "edit_denied":
        return "An edit was denied. Commands and checks are blocked for this request."
    raw = (call.text or "").strip()
    if call.cancelled:
        raw = raw.removeprefix("Command cancelled. ")
    if call.op == "calculate" and calc.UNSOURCED in raw:
        return "The numbers could not be verified against the conversation or tool results."
    return sanitize_terminal(redact(raw))


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return ""
    return "  <0.1s" if round(seconds, 1) == 0 else f"  {seconds:.1f}s"


def _summary(call: CallShown, body: str) -> str:
    if call.op in {"read_file", "workspace_read", "artifact_read"}:
        count = len(body.splitlines())
        return f"Read {count} {'line' if count == 1 else 'lines'}"
    if call.op in {"web_search", "reddit_search"}:
        count = len(re.findall(r"(?m)^ *[0-9]+[.)] +", body))
        if count:
            return f"{count} result" + ("s" if count != 1 else "")
        return body.splitlines()[0]
    if call.op in {"web_read", "reddit_read"}:
        return body.splitlines()[0].removeprefix("Page ").rstrip(":")
    if call.op in {"list_files", "list_dir", "search_files"}:
        count = 0 if body == "No entries." else len(body.splitlines())
        noun = "match" if call.op == "search_files" else "entry"
        return f"{count} {noun if count == 1 else 'matches' if noun == 'match' else 'entries'}"
    return ""


def _step_detail(call: CallShown, content: str) -> Text:
    """Retain bounded, redacted details in memory for /steps, never raw objects."""
    title, summary = tool_badge(call)
    status = tool_status(call)
    # A validated command can occupy 4,000 characters. Keep the tail inspectable.
    cap = 4096 if call.op == "run_command" else 180
    line = sanitize_terminal(redact(title) + " " + redact(summary))[:cap]
    detail = Text(f"{status} · {line}", style="jarvis.tool")
    limit = 8192
    for n, row in enumerate(content[:limit].splitlines(), 1):
        detail.append(f"\n{n:>3}  ", style="jarvis.muted")
        detail.append(row, style="not bold")
    if len(content) > limit:
        detail.append(f"\n… {len(content) - limit:,} more characters", style="jarvis.muted")
    return detail


_LOCAL_ACTIONS = {
    "list_files": ("listed", "directory", "directories"),
    "search_files": ("searched for", "pattern", "patterns"),
    "read_file": ("read", "file", "files"),
    "run_command": ("ran", "shell command", "shell commands"),
}
_RESEARCH = {"web_read", "web_search"}
_WEB_ACTIONS = {
    "reddit_read": ("read", "thread", "threads"),
    "reddit_search": ("ran", "Reddit search", "Reddit searches"),
}


class ToolGroup:
    """A contiguous run of related calls between assistant messages."""

    def __init__(self, op: str, thought: int = 0) -> None:
        """Start a new burst with the first completed tool."""
        self.first_op = op
        self.kind = "local" if op in _LOCAL_ACTIONS else op
        if op in _RESEARCH:
            self.kind = "research"
        self.thought = thought if self.kind == "local" else 0
        self.counts: dict[str, int] = {}
        self.outcomes: dict[str, int] = {}
        self.details: list[Text] = []
        self.single = Text()

    def accepts(self, op: str) -> bool:
        """Keep writes and unrelated tools separate from investigation and web groups."""
        if self.kind == "research":
            return op in _RESEARCH
        return (self.kind == "local" and op in _LOCAL_ACTIONS) or (
            op in _WEB_ACTIONS and self.kind == op
        )

    def add(self, call: CallShown, compact: Text, detail: Text) -> None:
        """Retain the same bounded, redacted data as the steps panel."""
        self.details.append(detail)
        self.single = compact
        label = tool_status(call).lower()
        if self.kind != "research" or label in {"done", "failed"}:
            self.counts[call.op] = self.counts.get(call.op, 0) + 1
        if not call.ok or label != "done":
            self.outcomes[label] = self.outcomes.get(label, 0) + 1

    def render(self, *, expanded: bool) -> Text:
        """Report attempts and failures without hiding individual outcomes on expansion."""
        if expanded:
            return Text("\n\n").join(self.details)
        if self.kind == "research":
            return self._research_summary()
        if self.kind != "local" and len(self.details) == 1:
            return self.single
        actions = _LOCAL_ACTIONS if self.kind == "local" else _WEB_ACTIONS
        phrases = [f"thought for {self.thought}s"] if self.thought else []
        for name, count in self.counts.items():
            verb, single, plural = actions[name]
            amount = f"{count} {single if count == 1 else plural}"
            phrases.append(amount if self.outcomes else f"{verb} {amount}")
        label = ", ".join(phrases)
        summary = Text("  " + label[:1].upper() + label[1:], style="jarvis.muted")
        for status, count in self.outcomes.items():
            summary.append(f" · {count} {status}", style="not dim red")
        summary.append("  (Ctrl+O)", style="dim")
        return summary

    def _research_summary(self) -> Text:
        """Count searches once across intervening reads. Keep each result in the details."""
        searches = self.counts.get("web_search", 0)
        if searches:
            label = "Ran 1 web search" if searches == 1 else f"Ran {searches} web searches"
        else:
            label = "Read web sources"
        if sum(self.outcomes.values()) == len(self.details):
            operation = (
                "Web search"
                if searches or (not self.counts and self.first_op == "web_search")
                else "Web read"
            )
            status = "failed" if self.counts else next(iter(self.outcomes))
            label = f"{operation} {status}"
        summary = Text("  " + label, style="jarvis.muted")
        summary.append("  (Ctrl+O)", style="dim")
        return summary
