"""Transient live turn display, permanent tool-block scrollback, `Esc` cancel, and `Ctrl+O`."""

from __future__ import annotations

import logging
import queue
import sys
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, override

from prompt_toolkit.buffer import Buffer
from rich.text import Text

from jarvis.agent import CallShown, Hooks, Progress
from jarvis.agent.constants import MODEL_DOWN
from jarvis.client.client import GatewayError
from jarvis.client.gate import MAX_READ_BYTES, project_path, run_local_command
from jarvis.tui.activity import Activity, Frame
from jarvis.tui.changes import Changes
from jarvis.tui.console import TuiConsole, sanitize_terminal
from jarvis.tui.followups import FollowUps
from jarvis.tui.frames import windows_terminal
from jarvis.tui.media import owner_words
from jarvis.tui.tool_output import (
    SUMMARY_WIDTH,
    ToolGroup,
    activity_label,
    format_tool_block,
    tool_badge,
    tool_status,
)
from jarvis.tui.transcript import local_clock, rate_label, reply_turn

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from rich.console import RenderableType

    from jarvis.agent import Agent
    from jarvis.pictures import Picture
    from jarvis.tui.footer import StatusInfo
    from jarvis.tui.media import PastedMessage

__all__ = ["SUMMARY_WIDTH", "TurnResult", "TurnRunner", "format_tool_block", "tool_badge"]

_QUIET_SECONDS = 10
_FRAMES: Final = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


@dataclass(slots=True)
class TurnResult:
    """Outcome of one inline TUI agent turn."""

    reply: str = ""
    cancelled: bool = False
    error: str = ""
    context_pct: int | None = None
    queued_input: str = ""
    failed: bool = False
    timing: str = ""


@dataclass(slots=True)
class _LiveState:
    started: float = field(default_factory=time.monotonic)
    clock: str = ""
    blocked: int = 0
    last_skip: str = ""
    phase: str = "Waiting for model"
    changed: float = field(default_factory=time.monotonic)
    step: int = 0
    tokens: int = 0
    rate: float = 0.0
    thinking: float = 0.0
    changes: Changes = field(default_factory=Changes)
    group: ToolGroup | None = None
    group_index: int = -1
    preview: str = ""
    committing: str = ""
    expanded: bool = False
    context_pct: int | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    stopped: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    questions: queue.Queue[tuple[Callable[[], str], Future[str]]] = field(
        default_factory=queue.Queue
    )
    display: Activity | None = None
    completed: queue.Queue[str | tuple[CallShown, str | None, str | None, int]] = field(
        default_factory=queue.Queue
    )
    draft: Buffer = field(default_factory=Buffer)
    snapshots: dict[str, str] = field(default_factory=dict)
    result: TurnResult = field(default_factory=TurnResult)

    def commit_preview(self) -> None:
        """Move user-visible commentary to the UI queue before the next tool replaces it."""
        if self.preview.strip():
            self.committing = self.preview
            self.completed.put(self.preview)
            self.preview = ""
            self.notify()

    def update_preview(self, chunk: str) -> None:
        with self.lock:
            first = not self.preview and bool(chunk)
            self.preview = chunk
        if first:
            self.notify()

    def notify(self) -> None:
        if display := self.display:
            display.invalidate()

    def work(self, run: Callable[[], None]) -> None:
        try:
            run()
        finally:
            self.done.set()
            self.notify()


class _Warnings(logging.Handler):
    """Stop worker logs overwriting active controls. Gateway errors appear once at turn end."""

    error = ""
    worker: int | None = None

    @override
    def emit(self, record: logging.LogRecord) -> None:
        if record.thread == self.worker and isinstance(record.args, tuple):
            for arg in record.args:
                if isinstance(arg, GatewayError):
                    self.error = str(arg)


class TurnRunner:
    """Runs one `Agent.handle` turn with transient Rich live status and scrollback commits."""

    def __init__(
        self,
        console: TuiConsole,
        folder: Path,
        *,
        expanded_tools: bool = False,
        status: StatusInfo | None = None,
        on_context_pct: Callable[[int], None] | None = None,
    ) -> None:
        """Create a turn runner bound to `console` and project `folder`."""
        self.console = console
        self.publish_reply: Callable[[RenderableType], None] = console.print
        self.folder = folder
        self.status = status
        self.expanded_tools = expanded_tools
        self.followups = FollowUps(status)
        # A foreground turn and its background title share one gateway slot.
        self.model_slot = threading.Lock()
        self._on_context_pct = on_context_pct
        self._active: _LiveState | None = None
        self.checkpoint: Callable[[dict[str, object]], None] | None = None

    def command_phase(self, phase: str) -> None:
        """Show local work immediately, before its finished receipt arrives."""
        if state := self._active:
            with state.lock:
                state.phase = phase
                state.commit_preview()
                state.changed = time.monotonic()
                state.tokens = 0
                state.rate = 0.0
            state.notify()

    def next_message(self) -> str | PastedMessage | None:
        """Return the next submitted follow-up, never a command or unfinished draft."""
        return self.followups.queued.popleft() if self.followups.queued else None

    def ask(self, choose: Callable[[], str]) -> str:
        """Give a worker's inline approval prompt exclusive use of the terminal."""
        state = self._active
        if state is None:
            return choose()
        answer = Future[str]()
        state.questions.put((choose, answer))
        state.notify()
        while self._active is state:
            try:
                return answer.result(timeout=0.2)
            except TimeoutError:
                if answer.done():
                    return answer.result()
        return "n"

    def shell(self, command: str, on_output: Callable[[str], None] | None, timeout: int) -> str:
        """Keep input responsive for a foreground ! command after its approval."""
        state = _LiveState(phase="Running command")
        if self.status:
            state.draft.on_text_changed += self.status.media.discard_removed

        def run() -> None:
            outcome = run_local_command(
                command,
                self.folder,
                timeout_s=timeout,
                on_output=on_output,
                cancelled=state.stopped.is_set,
            )
            state.result.reply = outcome.text
            state.result.failed = not outcome.ok

        worker = threading.Thread(
            target=state.work, args=(run,), daemon=True, name="jarvis-command"
        )
        self._active = state
        worker.start()
        try:
            self._watch(state, worker)
        finally:
            self._active = None
        self.console.print(
            Text(
                sanitize_terminal(state.result.reply),
                style="jarvis.err" if state.result.failed else "jarvis.muted",
            )
        )
        return state.draft.text

    def run(
        self, agent: Agent, text: str, *, draft: str = "", pictures: tuple[Picture, ...] = ()
    ) -> TurnResult:
        """Execute one turn, streaming progress & committing tools + final Markdown reply."""
        if self.console.frames:
            self.expanded_tools = self.console.frames.expanded
        state = _LiveState(expanded=self.expanded_tools)
        if self.status:
            self.status.steps.clear()
            self.status.sources.pages.clear()
        if draft:
            state.draft.insert_text(draft)
        if self.status:
            state.draft.on_text_changed += self.status.media.discard_removed
        hooks = self._hooks(state)
        result = state.result

        warnings = _Warnings()

        def _worker() -> None:
            logger = logging.getLogger("jarvis")
            warnings.worker = threading.get_ident()
            logger.addHandler(warnings)
            try:
                result.reply = (
                    agent.handle(owner_words(text, pictures), hooks, pictures=pictures)
                    if pictures
                    else agent.handle(text, hooks)
                )
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - report worker failures to the terminal thread
                result.error = str(exc)
            finally:
                logger.removeHandler(warnings)

        thread = threading.Thread(
            target=state.work, args=(_worker,), name="jarvis-tui-turn", daemon=True
        )
        if self.console.is_tty and sys.stdin.isatty():
            self._active = state
        thread.start()

        try:
            self._watch(state, thread)
        except KeyboardInterrupt, EOFError:
            state.stopped.set()
            result.cancelled = True
            self._active = None
            thread.join(timeout=3.0)

        finally:
            self._active = None

        with state.lock:
            result.context_pct = state.context_pct

        result.queued_input = state.draft.text
        self._publish(agent, state, warnings)
        return result

    def _thinking_time(self, state: _LiveState) -> None:
        if (
            self.console.frames
            and round(state.thinking)
            and (state.group is None or state.group.kind == "local")
            and state.result.reply.strip()
        ):
            frames = self.console.frames
            label = f"  Thought for {round(state.thinking)}s"
            if frames.offset and frames.total_rows - frames.offset - frames.view_rows >= len(
                frames.wrapped or []
            ):
                # These rows precede the preview the reader is already looking at.
                width = max(1, self.console.content_width)
                frames.total_rows += 1 + (len(label) + width - 1) // width
            self.console.print(Text(label, style="dim"))
            self.console.print()

    def _publish(self, agent: Agent, state: _LiveState, warnings: _Warnings) -> None:
        result = state.result
        for note in self.followups.finish():
            self.console.print(Text("↳ You · " + sanitize_terminal(note), style="jarvis.user"))
        if self.status and self.status.steps:
            self.console.print()
        self._thinking_time(state)
        self.console.flush_warnings()
        if result.failed and warnings.error and not result.error:
            result.error = warnings.error
            result.reply = result.reply.removesuffix(MODEL_DOWN).rstrip()
        if result.cancelled and result.reply.strip():
            self.console.print(Text("· Interrupted · partial reply", style="jarvis.warn"))
        if result.error:
            self.console.print(
                Text(f"Error: {sanitize_terminal(result.error)}", style="jarvis.err")
            )
        if result.cancelled and not result.reply.strip():
            self.console.print(Text("· Cancelled.", style="jarvis.muted"))
        elif result.reply.strip():
            measured = agent.last_rate()
            rate = measured if isinstance(measured, (float, int)) and measured > 0 else None
            reply = reply_turn(
                result.reply,
                rate_label(rate or state.rate, measured=bool(rate)),
                links=self.console.is_tty,
                clock=state.clock or local_clock(self.status.time_format if self.status else "12h"),
                elapsed=None
                if result.cancelled or result.failed
                else time.monotonic() - state.started,
            ).with_blocked(state.blocked)
            result.timing = reply.timing
            self.publish_reply(reply)
        self._review(state)

        if self.console.is_tty and (
            result.error or (result.cancelled and not result.reply.strip())
        ):
            self.console.print()

    def _review(self, state: _LiveState) -> None:
        if state.changes.files:
            self.console.print(state.changes.summary())
        if self.status and (sources := self.status.sources.summary(state.result.reply)):
            self.console.print(sources)

    def _watch(self, state: _LiveState, thread: threading.Thread) -> None:
        if self._active is state:
            pending = state.questions

            def ready() -> bool:
                return state.done.is_set() or not pending.empty() or not state.completed.empty()

            display = state.display = Activity(
                lambda: self._frame(state),
                lambda ch: self._key(state, ch),
                status=self.status,
                buffer=state.draft,
                followups=self.followups if state.phase != "Running command" else None,
            )
            state.clock = display.clock
            while not state.done.is_set():
                if not ready():
                    display.display(self.console.stream, ready)
                self._flush_tools(state)
                while not pending.empty():
                    choose, answer = pending.get_nowait()
                    try:
                        answer.set_result("n" if state.stopped.is_set() else choose())
                    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - return UI errors to the requesting worker
                        answer.set_exception(exc)
            state.display = None
        thread.join()
        self._flush_tools(state)

    def _key(self, state: _LiveState, ch: str) -> None:
        if ch in {"\x1b", "\x03"}:
            state.stopped.set()
            state.result.cancelled = True
        elif ch == "\x0f":
            self.expanded_tools = not self.expanded_tools
            state.expanded = self.expanded_tools
            if frames := self.console.frames:
                frames.toggle_details()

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
                state.changed = time.monotonic()
                state.commit_preview()
        else:
            if tool_status(call) == "Blocked":
                state.blocked += 1
            # Client writes can arrive as completion-only events.
            with state.lock:
                state.commit_preview()
                state.phase = "Waiting for model"
                state.changed = time.monotonic()
                state.tokens = 0
                state.rate = 0.0
            before = state.snapshots.pop(call.digest, None)
            after = self._snapshot(call) if before is not None else None
            if call.change is not None:
                before, after = call.change
            with state.lock:
                thinking = round(state.thinking)
                state.thinking = 0
            state.completed.put((call, before, after, thinking))
            state.notify()

    def _hooks(self, state: _LiveState) -> Hooks:
        def _on_progress(prog: Progress) -> None:
            with state.lock:
                if prog.doing == "thinking":
                    state.phase = "Thinking"
                    state.thinking = max(state.thinking, prog.seconds)
                elif prog.doing == "reply":
                    state.phase = "Writing"
                else:
                    state.phase = f"Calling {prog.doing}"
                if (prog.step, prog.tokens) != (state.step, state.tokens):
                    state.changed = time.monotonic()
                state.step = prog.step
                state.tokens = prog.tokens
                state.rate = prog.rate

        def _on_context(info: dict[str, int | bool]) -> None:
            used = int(info.get("used", 0))
            window = int(info.get("window", 0))
            if window > 0:
                pct = min(100, round(used * 100 / window))
                with state.lock:
                    state.context_pct = pct
                if self._on_context_pct is not None:
                    self._on_context_pct(pct)

        def finish(outcome: str) -> None:
            state.result.cancelled |= outcome == "stopped"
            state.result.failed = outcome == "failed"

        return Hooks(
            finished=finish,
            model_turn=lambda: self.model_slot,
            checkpoint=self.checkpoint,
            steer=self.followups.take,
            steering=self.followups.steering,
            steer_cuts_answer=False,
            compacted=lambda info: self.console.warn(
                f"Compacted {info['before']:,} to {info['after']:,} tokens."
            ),
            cancelled=state.stopped.is_set,
            progress=_on_progress,
            thought=lambda _chunk: None,
            preview=state.update_preview,
            call_shown=lambda call: self._record_call(state, call),
            cite=self.status.sources.cite if self.status else None,
            context=_on_context,
        )

    def _flush_tools(self, state: _LiveState) -> None:
        while True:
            try:
                event = state.completed.get_nowait()
            except queue.Empty:
                return
            separate = bool(self.status and self.status.steps)
            if isinstance(event, str):
                with state.lock:
                    if state.committing == event:
                        state.committing = ""
                if separate:
                    self.console.print()
                update = reply_turn(event, "", links=self.console.is_tty, clock="")
                self.console.responsive(lambda update=update: update, from_stream=True)
                self.console.print()
                state.group = None
                continue
            call, before, after, thinking = event
            state.changes.record(call)
            details: list[Text] = []
            block = format_tool_block(
                call,
                expanded=state.expanded and not self.console.frames,
                diff_before=before,
                diff_after=after,
                width=self.console.content_width,
                windows=self.console.is_tty and windows_terminal(),
                on_detail=details.append,
            )
            if self.status:
                self.status.steps.append(details[0])
            frames = self.console.frames
            if frames and frames.transcript is not None:
                self._show_group(state, call, block, details[0], thinking)
                continue
            skip = call.op if call.reason == "repeated" and not state.expanded else ""
            if skip and skip == state.last_skip:
                continue
            state.last_skip = skip
            if separate:
                self.console.print()
            self.console.print(block)

    def _show_group(
        self, state: _LiveState, call: CallShown, block: Text, detail: Text, thinking: int
    ) -> None:
        frames = self.console.frames
        if not frames or frames.transcript is None:
            return
        group = state.group
        replacing = False
        if (
            group is not None
            and group.accepts(call.op)
            and state.group_index == len(frames.transcript) - 1
        ):
            if group.kind == "local":
                group.thought += thinking
            replacing = True
        else:
            if frames.transcript and frames.transcript[-1].strip():
                self.console.print()
            group = state.group = ToolGroup(call.op, thinking)
            state.group_index = len(frames.transcript)
        group.add(call, block, detail)
        index = state.group_index
        self.console.responsive(
            lambda: group.render(expanded=frames.detail_open(index)),
            replace_last=replacing,
            foldable=True,
        )

    @staticmethod
    def _frame(state: _LiveState) -> Frame:
        elapsed = time.monotonic() - state.started
        frames = "|/-\\" if windows_terminal() else _FRAMES
        spinner = frames[int(elapsed * 10) % len(frames)]
        minutes, seconds = divmod(round(elapsed), 60)
        meta = [f"{minutes}m {seconds}s" if minutes else f"{seconds}s"]
        with state.lock:
            quiet = round(time.monotonic() - state.changed)
            if quiet >= _QUIET_SECONDS:
                meta.append(f"no update for {quiet}s")
            if state.step:
                meta.append(f"step {state.step}")
            if state.tokens:
                meta.append(f"{state.tokens} tokens")
            if quiet < _QUIET_SECONDS and (label := rate_label(state.rate)):
                meta.append(label)
            if state.expanded:
                meta.append("expanded")
            action = "Cancelling" if state.stopped.is_set() else sanitize_terminal(state.phase)
            phase = f"{spinner} {action}…"
            preview = state.committing or state.preview
            return preview, phase, " · ".join(meta), state.draft.text
