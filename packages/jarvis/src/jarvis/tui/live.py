"""Transient live turn display, permanent tool-block scrollback, `Esc` cancel, and `Ctrl+O`."""

from __future__ import annotations

import codecs
import contextlib
import os
import queue
import select
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Self

from rich.live import Live
from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text

from jarvis.agent import CallShown, Hooks, Progress
from jarvis.tui.console import TuiConsole, sanitize_terminal
from jarvis.tui.diff import render_unified_diff

if sys.platform != "win32":
    import termios
    import tty

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.agent import Agent

_FRAMES: Final = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_COMPACT_LINES: Final = 4
_COMPACT_CHARS: Final = 240


def _tool_badge(call: CallShown) -> tuple[str, str]:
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


SUMMARY_WIDTH = 80


def format_tool_block(
    call: CallShown,
    *,
    expanded: bool = False,
    diff_before: str | None = None,
    diff_after: str | None = None,
) -> Text:
    """Format one completed tool call for permanent terminal scrollback."""
    title, summary = _tool_badge(call)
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


@dataclass(slots=True)
class TurnResult:
    """Outcome of one inline TUI agent turn."""

    reply: str = ""
    cancelled: bool = False
    error: str = ""
    context_pct: int | None = None
    queued_input: str = ""


@dataclass(slots=True)
class _LiveState:
    started: float = field(default_factory=time.monotonic)
    phase: str = "Thinking"
    tokens: int = 0
    rate: float = 0.0
    thought: str = ""
    preview: str = ""
    expanded: bool = False
    context_pct: int | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    stopped: threading.Event = field(default_factory=threading.Event)
    completed: queue.Queue[tuple[CallShown, str | None, str | None]] = field(
        default_factory=queue.Queue
    )
    snapshots: dict[str, str] = field(default_factory=dict)
    result: TurnResult = field(default_factory=TurnResult)


class TurnRunner:
    """Runs one `Agent.handle` turn with transient Rich live status and scrollback commits."""

    def __init__(
        self,
        console: TuiConsole,
        folder: Path,
        *,
        expanded_tools: bool = False,
        on_context_pct: Callable[[int], None] | None = None,
    ) -> None:
        """Create a turn runner bound to `console` and project `folder`."""
        self.console = console
        self.folder = folder
        self.expanded_tools = expanded_tools
        self._on_context_pct = on_context_pct
        self._terminal = threading.Lock()
        self._live: Live | None = None

    def ask(self, choose: Callable[[], str]) -> str:
        """Give a worker's inline approval prompt exclusive use of the terminal."""
        with self._terminal:
            live = self._live
            if live is None:
                return choose()
            live.stop()
            try:
                return choose()
            finally:
                live.start()

    def run(self, agent: Agent, text: str) -> TurnResult:
        """Execute one turn, streaming progress & committing tools + final Markdown reply."""
        state = _LiveState(expanded=self.expanded_tools)
        hooks = self._hooks(state)
        result = state.result

        def _worker() -> None:
            try:
                result.reply = agent.handle(text, hooks)
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - report worker failures to the terminal thread
                result.error = str(exc)

        thread = threading.Thread(target=_worker, name="jarvis-tui-turn", daemon=True)
        thread.start()

        try:
            self._watch(state, thread)
        except KeyboardInterrupt:
            state.stopped.set()
            result.cancelled = True
            thread.join(timeout=3.0)

        finally:
            self._live = None

        with state.lock:
            result.context_pct = state.context_pct

        if result.error:
            self.console.print(
                Text(f"Error: {sanitize_terminal(result.error)}", style="jarvis.err")
            )
        elif result.cancelled and not result.reply.strip():
            self.console.print(Text("· Cancelled.", style="jarvis.muted"))
        elif result.reply.strip():
            reply = Table.grid(expand=True)
            reply.add_column(width=2)
            reply.add_column(ratio=1)
            reply.add_row(Text("● "), Markdown(sanitize_terminal(result.reply)))
            self.console.print(reply)
        return result

    def _watch(self, state: _LiveState, thread: threading.Thread) -> None:
        watcher = _RawKeyWatcher() if self.console.is_tty and sys.stdin.isatty() else None
        with (
            watcher or contextlib.nullcontext(),
            Live(
                self._render_live(state),
                console=self.console.rich,
                transient=True,
                auto_refresh=False,
            ) as live,
        ):
            while thread.is_alive():
                with self._terminal:
                    self._live = live
                    self._flush_tools(state.completed, expanded=state.expanded)
                    if watcher is not None:
                        self._keys(state, watcher.poll())
                    with state.lock:
                        frame = self._render_live(state)
                    with self.console.sync_frame():
                        live.update(frame, refresh=True)
                thread.join(timeout=0.08)
            self._flush_tools(state.completed, expanded=state.expanded)

    def _keys(self, state: _LiveState, keys: list[str]) -> None:
        for ch in keys:
            if ch in {"\x1b", "\x03"}:
                state.stopped.set()
                state.result.cancelled = True
            elif ch == "\x0f":
                self.expanded_tools = not self.expanded_tools
                state.expanded = self.expanded_tools
            elif ch in {"\x7f", "\b"}:
                state.result.queued_input = state.result.queued_input[:-1]
            elif ch >= " " and ch != "\x7f":
                state.result.queued_input += ch

    def _snapshot(self, call: CallShown) -> str | None:
        if call.op != "write_file":
            return None
        target = (self.folder / str(call.args.get("path", ""))).resolve()
        if not target.is_relative_to(self.folder.resolve()):
            return None
        try:
            return target.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ""
        except OSError:
            return None

    def _record_call(self, state: _LiveState, call: CallShown) -> None:
        if call.op == "no_action":
            return
        if call.text is None:
            if (snapshot := self._snapshot(call)) is not None:
                state.snapshots[call.digest] = snapshot
            with state.lock:
                title, _ = _tool_badge(call)
                state.phase = f"Running {title}"
        else:
            before = state.snapshots.pop(call.digest, None)
            after = self._snapshot(call) if before is not None else None
            state.completed.put((call, before, after))

    def _hooks(self, state: _LiveState) -> Hooks:
        def _on_progress(prog: Progress) -> None:
            with state.lock:
                if prog.doing == "thinking":
                    state.phase = "Thinking"
                elif prog.doing == "reply":
                    state.phase = "Writing"
                else:
                    state.phase = f"Calling {prog.doing}"
                state.tokens = prog.tokens
                state.rate = prog.rate

        def _on_thought(chunk: str) -> None:
            with state.lock:
                state.thought = chunk[-240:]

        def _on_preview(chunk: str) -> None:
            with state.lock:
                state.preview = chunk

        def _on_context(info: dict[str, int | bool]) -> None:
            used = int(info.get("used", 0))
            window = int(info.get("window", 0))
            if window > 0:
                pct = min(100, round(used * 100 / window))
                with state.lock:
                    state.context_pct = pct
                if self._on_context_pct is not None:
                    self._on_context_pct(pct)

        return Hooks(
            cancelled=state.stopped.is_set,
            progress=_on_progress,
            thought=_on_thought,
            preview=_on_preview,
            call_shown=lambda call: self._record_call(state, call),
            context=_on_context,
        )

    def _flush_tools(
        self,
        completed: queue.Queue[tuple[CallShown, str | None, str | None]],
        *,
        expanded: bool,
    ) -> None:
        while True:
            try:
                call, before, after = completed.get_nowait()
            except queue.Empty:
                return
            self.console.print(
                format_tool_block(call, expanded=expanded, diff_before=before, diff_after=after)
            )

    def _render_live(self, state: _LiveState) -> Text:
        elapsed = time.monotonic() - state.started
        spinner = _FRAMES[int(elapsed * 10) % len(_FRAMES)]
        out = Text()
        if state.preview:
            tail = sanitize_terminal(state.preview).splitlines()[-6:]
            out.append("● " + "\n  ".join(tail) + "\n\n")
        out.append(f"{spinner} {sanitize_terminal(state.phase)}… ", style="jarvis.accent")
        meta = [f"{elapsed:.0f}s"]
        if state.tokens:
            meta.append(f"{state.tokens} tokens")
        meta.append("Esc to interrupt")
        if state.expanded:
            meta.append("expanded")
        out.append(f"({' · '.join(meta)})", style="jarvis.muted")
        if self.console.is_tty:
            rule = "─" * self.console.rich.width
            out.append(f"\n\n{rule}\n", style="jarvis.rule")
            out.append("\u276f " + sanitize_terminal(state.result.queued_input))
            out.append(f"\n{rule}", style="jarvis.rule")
        return out


class _RawKeyWatcher:
    """Non-blocking POSIX cbreak key watcher for `Esc` cancel & `Ctrl+O` during a running turn."""

    def __init__(self) -> None:
        self._fd = sys.stdin.fileno()
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._saved: Any = None

    def __enter__(self) -> Self:
        if sys.platform == "win32":
            return self
        try:
            self._saved = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)
        except ImportError, OSError, ValueError:
            self._saved = None
        return self

    def __exit__(self, *_exc: object) -> None:
        if sys.platform != "win32" and self._saved is not None:
            with contextlib.suppress(Exception):
                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)
            self._saved = None

    def poll(self) -> list[str]:
        if self._saved is None:
            return []
        keys: list[str] = []
        with contextlib.suppress(OSError, ValueError):
            while select.select([self._fd], [], [], 0.0)[0]:
                data = os.read(self._fd, 4096)
                if not data:
                    break
                keys.extend(self._decoder.decode(data))
        return keys
