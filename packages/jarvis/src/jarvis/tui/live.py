"""Transient live turn display, permanent tool-block scrollback, `Esc` cancel, and `Ctrl+O`."""

from __future__ import annotations

import queue
import sys
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text

from jarvis.agent import CallShown, Hooks, Progress
from jarvis.client.gate import MAX_READ_BYTES, project_path
from jarvis.tui.activity import Activity, Frame
from jarvis.tui.console import TuiConsole, sanitize_terminal
from jarvis.tui.tool_output import SUMMARY_WIDTH, activity_label, format_tool_block, tool_badge

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.agent import Agent

__all__ = ["SUMMARY_WIDTH", "TurnResult", "TurnRunner", "format_tool_block", "tool_badge"]

_FRAMES: Final = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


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
        self.publish_reply: Callable[[Table], None] = console.print
        self.folder = folder
        self.expanded_tools = expanded_tools
        self._on_context_pct = on_context_pct
        self._questions: queue.Queue[tuple[Callable[[], str], Future[str]]] | None = None

    def ask(self, choose: Callable[[], str]) -> str:
        """Give a worker's inline approval prompt exclusive use of the terminal."""
        pending = self._questions
        if pending is None:
            return choose()
        answer = Future[str]()
        pending.put((choose, answer))
        while self._questions is pending:
            try:
                return answer.result(timeout=0.2)
            except TimeoutError:
                if answer.done():
                    return answer.result()
        return "n"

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
        if self.console.is_tty and sys.stdin.isatty():
            self._questions = queue.Queue()
        thread.start()

        try:
            self._watch(state, thread)
        except KeyboardInterrupt, EOFError:
            state.stopped.set()
            result.cancelled = True
            self._questions = None
            thread.join(timeout=3.0)

        finally:
            self._questions = None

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
            self.publish_reply(reply)
        return result

    def _watch(self, state: _LiveState, thread: threading.Thread) -> None:
        pending = self._questions
        if pending is None:
            thread.join()
        else:

            def ready() -> bool:
                return not thread.is_alive() or not pending.empty() or not state.completed.empty()

            display = Activity(lambda: self._frame(state), lambda ch: self._key(state, ch))
            while thread.is_alive():
                if not ready():
                    display.display(self.console.stream, ready)
                self._flush_tools(state.completed, expanded=state.expanded)
                while not pending.empty():
                    choose, answer = pending.get_nowait()
                    try:
                        answer.set_result("n" if state.stopped.is_set() else choose())
                    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - return UI errors to the requesting worker
                        answer.set_exception(exc)
        self._flush_tools(state.completed, expanded=state.expanded)

    def _key(self, state: _LiveState, ch: str) -> None:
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
        try:
            target = project_path(self.folder, str(call.args.get("path", "")))
            if not target.is_file():
                return "" if not target.exists() else None
            with target.open("rb") as handle:
                raw = handle.read(MAX_READ_BYTES + 1)
            return raw.decode("utf-8", errors="replace") if len(raw) <= MAX_READ_BYTES else None
        except ValueError:
            return None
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
                state.phase = activity_label(call)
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

    @staticmethod
    def _frame(state: _LiveState) -> Frame:
        elapsed = time.monotonic() - state.started
        spinner = _FRAMES[int(elapsed * 10) % len(_FRAMES)]
        minutes, seconds = divmod(round(elapsed), 60)
        meta = [f"{minutes}m {seconds}s" if minutes else f"{seconds}s"]
        with state.lock:
            if state.tokens:
                meta.append(f"{state.tokens} tokens")
            if state.expanded:
                meta.append("expanded")
            phase = f"{spinner} {sanitize_terminal(state.phase)}…"
            preview = "\n".join(state.preview.splitlines()[-6:])
            return preview, phase, " · ".join(meta), state.result.queued_input
