"""Main inline TUI state machine (`COMPOSE` <-> `RUNNING` <-> `PROMPT`) for `jarvis`."""

from __future__ import annotations

import contextlib
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from rich.text import Text

from jarvis import config
from jarvis.client import coding, trust
from jarvis.client.client import GatewayError, Transport
from jarvis.client.gate import run_local_command
from jarvis.client.recovery import RecoveryBlockedError
from jarvis.client.runtime import (
    RuntimeOptions,
    TesterNotSignedInError,
    build_tester_runtime,
    probe_connections,
)
from jarvis.client.timestamps import format_timing
from jarvis.memory import DAMAGED, Conversation
from jarvis.redact import credential_input
from jarvis.tui.composer import Composer, StatusInfo, parse_shell_escape, read_git_branch
from jarvis.tui.console import TuiConsole, sanitize_terminal
from jarvis.tui.frames import terminal
from jarvis.tui.live import TurnRunner
from jarvis.tui.modes import PermissionMode, next_mode
from jarvis.tui.monitor import Monitor, test_summary
from jarvis.tui.picker import Choice, pick_one
from jarvis.tui.sessions import SessionStore, infer_title, new_session_id, title_context
from jarvis.tui.slash import SlashContext, handle_slash
from jarvis.tui.transcript import print_prompt, reply_turn
from jarvis.tui.viewport import banner_lines
from jarvis.voice_client import VoiceClientError
from jarvis.voice_client.ptt import PushToTalkSession
from jarvis.voice_client.tts import speak_text
from jarvis.voice_client.wake import WAKE_DISCLOSURE, WakeCallbacks, WakeClient

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.client.runtime import TesterRuntime
    from jarvis.pictures import Picture


@dataclass(frozen=True, slots=True)
class TuiOptions:
    """Launch options for `run_tui`."""

    folder: Path | None = None
    yolo: bool = False
    yolofr: bool = False
    read_only: bool = False
    effort: config.Effort | None = None
    continue_last: bool = False
    resume_id: str | None = None
    listen: bool = False
    no_voice: bool = False
    state_dir: Path | None = None
    transport: Transport | None = None
    console: TuiConsole | None = None
    prompt_fn: Callable[[str], str] | None = None


def _ensure_trusted_inline(
    folder: Path,
    *,
    yolo: bool,
    state_dir: Path | None,
    console: TuiConsole,
    prompt_fn: Callable[[str], str] | None,
) -> bool:
    if yolo or trust.is_trusted(folder, state_dir=state_dir):
        return True
    chosen = pick_one(
        f"Trust folder {trust.display_folder(str(folder))}?",
        [
            Choice(
                "yes",
                "Yes, trust this folder",
                hint="Allow reading/writing files here",
                hotkey="y",
            ),
            Choice("no", "No, exit", hotkey="n"),
        ],
        default=1,
        subtitle="Jarvis remembers trusted folders; shell commands still ask before running.",
        console=console,
        prompt_fn=prompt_fn,
    )
    if chosen != "yes":
        return False
    trust.trust(folder, state_dir=state_dir)
    return True


def _display_cwd(folder: Path) -> str:
    home = Path.home()
    try:
        rel = folder.relative_to(home)
        return f"~/{rel.as_posix()}" if str(rel) != "." else "~"
    except ValueError:
        return folder.name or str(folder)


def run_tui(options: TuiOptions | None = None) -> int:
    """Run the interactive inline Jarvis TUI; return process exit code."""
    opts = options or TuiOptions()
    console = opts.console or TuiConsole()
    if opts.prompt_fn is None and console.is_tty:
        with terminal(console.stream) as frames:
            console.frames = frames
            if frames:
                console.start_screen(frames.get_size().rows)
            return _run_session(opts, console)
    return _run_session(opts, console)


def _run_session(opts: TuiOptions, console: TuiConsole) -> int:
    folder = (opts.folder or Path.cwd()).resolve()

    if not _ensure_trusted_inline(
        folder,
        yolo=opts.yolo or opts.yolofr,
        state_dir=opts.state_dir,
        console=console,
        prompt_fn=opts.prompt_fn,
    ):
        return 2

    cfg = config.load()

    def _gate_prompt(message: str) -> str:
        if opts.prompt_fn is not None:
            return opts.prompt_fn(message)
        picked = pick_one(
            "Run shell command?",
            [
                Choice("y", "Allow once", hotkey="y"),
                Choice("a", "Allow for this session", hotkey="a"),
                Choice("n", "Deny", hotkey="n"),
            ],
            default=2,
            subtitle=message,
            status=app.status,
            console=console,
        )
        return picked or "n"

    try:
        runtime = build_tester_runtime(
            folder,
            yolo=opts.yolo or opts.yolofr,
            cfg=cfg,
            options=RuntimeOptions(
                channel="interactive",
                yolofr=opts.yolofr,
                read_only=opts.read_only,
                effort=opts.effort,
                state_dir=opts.state_dir,
                on_warning=console.warn,
                on_written=lambda _p, _s: None,
                transport=opts.transport,
            ),
        )
    except (TesterNotSignedInError, GatewayError) as exc:
        console.print(Text(f"jarvis: {sanitize_terminal(str(exc))}", style="jarvis.err"))
        return 2

    app = _Interactive(opts, console, cfg, runtime)
    runtime.gate.confirm_command = lambda message: app.runner.ask(lambda: _gate_prompt(message))
    return app.run()


class _Interactive:
    """One trusted folder, its active conversation, and the input devices it owns."""

    def __init__(
        self, opts: TuiOptions, console: TuiConsole, cfg: config.Config, runtime: TesterRuntime
    ) -> None:
        self.opts = opts
        self.console = console
        self.cfg = cfg
        self.runtime = runtime
        self.folder = runtime.folder
        mode = PermissionMode.YOLO if opts.yolo else PermissionMode.ASK
        if opts.yolofr:
            mode = PermissionMode.YOLOFR
        if opts.read_only:
            mode = PermissionMode.READ_ONLY
        probed, spotify_linked = probe_connections(runtime.model, runtime.spotify)

        effort = self.opts.effort or self.cfg.client.effort
        self.status = StatusInfo(
            cwd=_display_cwd(self.folder),
            branch=read_git_branch(self.folder),
            model=probed.name or "remote",
            effort=effort,
            mode=mode,
            spotify_linked=spotify_linked,
            ptt_key=self.cfg.client.ptt_key,
            time_format=self.cfg.chat.time_format,
            while_working=self.cfg.chat.while_working,
            vision=probed.pictures,
        )

        self.sessions = SessionStore(
            (self.opts.state_dir / "sessions") if self.opts.state_dir else None
        )
        self.session_id = new_session_id()
        self.turns_count = 0
        self.first_prompt = ""
        self.timings: dict[str, str] = {}
        self._metadata = threading.Lock()
        self._titles = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-title")
        self._naming: set[str] = set()

        self.wake_client: WakeClient | None = None
        self.wake_queue: queue.Queue[str] = queue.Queue()
        self.ptt_session: PushToTalkSession | None = None

        self.runtime.gate.confirm_edit = self._confirm_edit
        self.runtime.gate.confirm_path = self._confirm_path
        self.runtime.gate.review_edit = self._confirm_edit
        self.runtime.gate.on_output = self._test_output if cfg.chat.project_line else None
        self.slash_ctx = SlashContext(
            runtime=self.runtime,
            console=self.console,
            status=self.status,
            sessions=self.sessions,
            session_id=self.session_id,
            on_new_session=self._new_session,
            on_load_session=self._resume,
            on_rename=self._rename,
            on_save_session=self._save_session,
            on_compact=self._compact,
            on_toggle_wake=lambda enabled: self._toggle_wake(enable=enabled),
            prompt_fn=self.opts.prompt_fn,
        )

        self.runner = TurnRunner(
            self.console,
            self.folder,
            status=self.status,
            on_context_pct=lambda pct: setattr(self.status, "context_pct", pct),
        )

        self.runtime.gate.on_phase = self.runner.command_phase
        self.runtime.model.on_phase = self.runner.command_phase

    @cached_property
    def composer(self) -> Composer:
        """Open terminal input only when the session needs an interactive prompt."""
        return Composer(
            self.folder,
            self.status,
            on_cycle_mode=self._cycle_mode,
            console=self.console,
            on_ptt_toggle=self._toggle_ptt,
            history_file=(self.opts.state_dir / "tui-history") if self.opts.state_dir else None,
        )

    def _load_session(self, sid: str) -> bool:
        summary = self.sessions.resolve(sid)
        if summary is None or summary.cwd != str(self.folder):
            return False
        saved_conv = self.sessions.conversation_path(summary.session_id)
        try:
            journal = replace(self.runtime.gate.journal, builds={})
            journal.bind(summary.session_id)
        except OSError, ValueError, KeyError, TypeError:
            self.console.warn("Cannot verify recovery data. Open a new session.")
            return False
        if summary.turns == 0:
            self.runtime.agent.forget()
        elif not saved_conv.is_file() or not self.runtime.agent.resume(saved_conv):
            # Older clients counted failed requests even when the saved memory was empty.
            try:
                if Conversation(0).read(saved_conv):
                    return False
            except DAMAGED:
                return False
            self.runtime.agent.forget()
        self.runtime.gate.journal = journal
        self._reset_shell()
        turns = self.runtime.agent.memory.turns
        self.status.steps.clear()
        self.status.sources.pages.clear()
        with self._metadata:
            latest = self.sessions.resolve(summary.session_id) or summary
            self.status.title = latest.title
            self.timings = latest.timings
            self.session_id = summary.session_id
        self.runtime.refresh()
        usage = self.runtime.agent.context_use()
        self.status.context_pct = (
            min(100, round(usage.used * 100 / usage.window)) if usage.window else None
        )
        self.turns_count = len(turns)
        self.first_prompt = summary.preview if turns else ""
        self._show_session(self.runtime.agent.memory)
        journal = self.runtime.gate.journal
        if journal.recovering and (journal.actions or journal.checks):
            self.console.print(
                Text(
                    "Previous turn interrupted. Check for changes before continuing.",
                    style="jarvis.warn",
                )
            )
        return True

    def _show_session(self, memory: Conversation) -> None:
        """Replace the previous display only after the saved conversation loaded."""
        if frames := self.console.frames:
            frames.start_chat(self.status)
        elif self.console.is_tty:
            self.console.rich.clear(home=True)
        if (frames or self.console.is_tty) and self.opts.prompt_fn is None:
            # A startup resume draws the transcript before the first prompt.
            self.composer.viewport.welcome = False
        if memory.summary:
            self.console.print(Text("Earlier conversation summary", style="jarvis.muted"))
            self.console.print(Text(sanitize_terminal(memory.summary)))
            self.console.print()
        for turn in memory.turns:
            if turn.request:
                print_prompt(self.console, turn.request)
                self.console.print()
            if turn.reply:
                reply = reply_turn(turn.reply, "", links=self.console.is_tty, clock="")
                if timing := self.timings.get(turn.uid):
                    reply = replace(reply, timing=format_timing(timing, self.status.time_format))
                if frames and self.opts.prompt_fn is None:
                    self.composer.viewport.show_reply(reply)
                else:
                    self.console.print(reply)
                    self.console.print()

    def _test_output(self, output: str) -> None:
        if summary := test_summary(output):
            self.status.tests = summary

    def _voice_state(self, state: str) -> None:
        self.status.voice_state = state
        self._refresh()

    def _notice(self, text: str) -> None:
        self.status.notice = sanitize_terminal(text)
        self._refresh()

    def _refresh(self) -> None:
        if composer := self.__dict__.get("composer"):
            composer.viewport.session.app.invalidate()

    def _toggle_wake(self, *, enable: bool) -> str:
        if not enable:
            if self.wake_client is not None:
                self.wake_client.stop()
                self.wake_client = None
            self.status.voice_state = "off"
            return "Wake-word listening stopped."
        if self.opts.no_voice:
            return "Voice is disabled (--no-voice)."
        if self.wake_client is not None and self.wake_client.running:
            return "Wake-word listening is already active."
        client = WakeClient(
            self.runtime.session,
            WakeCallbacks(
                on_state=self._voice_state,
                on_wake=lambda phrase: self._notice(f"Heard wake word ({phrase})"),
                on_final=self.wake_queue.put,
                on_error=lambda err: self._notice(f"Voice: {err}"),
            ),
        )
        try:
            client.start()
        except VoiceClientError as exc:
            self.status.voice_state = "off"
            return f"Could not start wake listening: {exc}"
        self.wake_client = client
        return WAKE_DISCLOSURE

    def _toggle_ptt(self) -> str | None:
        if self.opts.no_voice:
            self._notice("Voice is disabled (--no-voice).")
            return None
        if self.ptt_session is None:

            def recording() -> None:
                if self.ptt_session is session:
                    self.status.ptt_recording = True
                    self._notice("")

            def failed(message: str) -> None:
                if self.ptt_session is session:
                    self.ptt_session = None
                    self.status.ptt_recording = False
                    self._notice(f"Dictation error: {message}")

            session = PushToTalkSession(
                self.runtime.session, on_recording=recording, on_error=failed
            )
            self.ptt_session = session
            self._notice("Preparing microphone… Press the dictation key again to cancel.")
            session.start()
            return None
        active, self.ptt_session = self.ptt_session, None
        if not self.status.ptt_recording:
            active.cancel()
            self._notice("Dictation cancelled.")
            return None
        self.status.ptt_recording = False
        try:
            return active.finish()
        except VoiceClientError as exc:
            self._notice(f"Dictation error: {exc}")
            return None

    def _confirm_path(self, message: str) -> str:
        return self.runner.ask(
            lambda: (
                pick_one(
                    "Access a path outside this project?",
                    [
                        Choice("y", "Allow once", hotkey="y"),
                        Choice("a", "Allow folder for this session", hotkey="a"),
                        Choice("n", "Deny", hotkey="n"),
                    ],
                    subtitle=message,
                    default=2,
                    status=self.status,
                    console=self.console,
                    prompt_fn=self.opts.prompt_fn,
                )
                or "n"
            )
        )

    def _confirm_edit(self, action: str) -> bool:
        return (
            self.runner.ask(
                lambda: (
                    pick_one(
                        action.splitlines()[0],
                        [Choice("y", "Allow once", hotkey="y"), Choice("n", "Deny", hotkey="n")],
                        subtitle="\n".join(action.splitlines()[1:]),
                        default=1,
                        status=self.status,
                        console=self.console,
                        prompt_fn=self.opts.prompt_fn,
                    )
                    or "n"
                )
            )
            == "y"
        )

    def _reset_shell(self) -> None:
        self.runtime.gate.allow_all = False
        self.runtime.gate.directories.clear()
        self.status.shell_allowed = False

    def _cycle_mode(self) -> PermissionMode:
        self._reset_shell()
        new = next_mode(self.status.mode)
        self.runtime.gate.yolo = new in {PermissionMode.YOLO, PermissionMode.YOLOFR}
        self.runtime.gate.auto_edit = new is PermissionMode.AUTO_EDIT
        self.runtime.gate.yolofr = new is PermissionMode.YOLOFR
        self.runtime.registry.yolofr = self.runtime.gate.yolofr
        self.runtime.registry.planning = new is PermissionMode.PLAN
        self.runtime.gate.confirm_edit = (
            self._confirm_edit if new in {PermissionMode.ASK, PermissionMode.YOLOFR} else None
        )
        return new

    def _new_session(self) -> str:
        self._reset_shell()
        self.runtime.agent.forget()
        self.status.steps.clear()
        self.status.sources.pages.clear()
        with self._metadata:
            self.session_id = new_session_id()
            self.status.title = ""
            self.timings = {}
        if self.console.is_tty and self.opts.prompt_fn is None:
            self.composer.viewport.welcome = True
        self.turns_count = 0
        self.first_prompt = ""
        sid = self.session_id
        self.runtime.gate.journal.bind(sid)
        self.runtime.refresh()
        return sid

    def _resume(self, sid: str) -> bool:
        if not self._load_session(sid):
            return False
        self.slash_ctx.session_id = self.session_id
        return True

    def _restore(self) -> bool:
        sid = self.opts.resume_id
        if sid is not None and not sid:
            handle_slash("/resume", self.slash_ctx)
        elif self.opts.continue_last:
            recent = self.sessions.list_sessions(cwd=self.folder, limit=1)
            if recent:
                sid = recent[0].session_id
            else:
                self.console.print(
                    Text("No saved sessions here. Starting a new one.", style="jarvis.muted")
                )
        if sid:
            if not self._resume(sid):
                self.console.print(
                    Text(
                        f"Could not resume {sanitize_terminal(sid)} in this folder. "
                        "Use /resume to choose a session.",
                        style="jarvis.warn",
                    )
                )
                return False
            if not self.console.frames:
                self.console.print(
                    Text(
                        f"Resumed session {self.status.title or self.session_id}.",
                        style="jarvis.ok",
                    )
                )
        return True

    def _welcome(self) -> None:
        if self.opts.prompt_fn is None:
            return  # The composer prints the banner before opening the editor.
        header = Text("◉ Jarvis", style="bold")
        for line in banner_lines(self.status):
            header.append("\n" + sanitize_terminal(line), style="dim not bold")
        self.console.print(header)

    def run(self) -> int:
        if not self._restore():
            return 2
        self._welcome()
        monitor = None
        if self.opts.prompt_fn is None and self.console.is_tty:
            monitor = Monitor(
                self.folder,
                self.opts.state_dir,
                self.status,
                self._refresh,
            )
            monitor.start(
                toolbar=self.cfg.chat.toolbar,
                project_line=self.cfg.chat.project_line,
            )
        try:
            self._loop()
        except RecoveryBlockedError as exc:
            self.console.warn(str(exc))
            return 1
        except OSError:
            self.console.warn(
                "Local storage or terminal unavailable. Check recovery before retrying."
            )
            return 1
        finally:
            self.console.flush_warnings()
            self._titles.shutdown()
            self.runtime.agent.release_operations()
            self.runtime.model.close()
            if monitor:
                monitor.close()
            if self.wake_client is not None:
                self.wake_client.stop()
            if self.ptt_session is not None:
                self.ptt_session.cancel()
        if monitor and not monitor.apply_update():
            self.console.print(
                Text("Update failed. Jarvis will retry next time.", style="jarvis.warn")
            )
        return 0

    def _loop(self) -> None:
        self._start_listening()
        self._chat()

    def _start_listening(self) -> None:
        if (self.opts.listen or self.cfg.client.wake_enabled) and not self.opts.no_voice:
            self.console.print(
                Text(sanitize_terminal(self._toggle_wake(enable=True)), style="jarvis.accent")
            )

    def _trust_after_switch(self, text: str, *, spoken: bool) -> bool:
        if not text.strip() or (not spoken and text.lstrip().startswith("/")):
            return True
        if (self.opts.yolo or self.opts.yolofr) and not self.runtime.gate.allowed():
            return _ensure_trusted_inline(
                self.folder,
                yolo=False,
                state_dir=self.opts.state_dir,
                console=self.console,
                prompt_fn=self.opts.prompt_fn,
            )
        return True

    def _chat(self) -> None:
        prefill = ""
        while True:
            if followup := self.runner.next_message():
                print_prompt(self.console, str(followup))
                self.console.print()
                prefill = self._turn(
                    self.status.media.pastes.deliver(followup), spoken=False, draft=prefill
                )
                continue
            spoken = ""
            with contextlib.suppress(queue.Empty):
                spoken = self.wake_queue.get_nowait()

            self.status.shell_allowed = self.runtime.gate.allow_all
            user_text = self._read(spoken, prefill)
            prefill = ""
            if user_text is None or not self._trust_after_switch(user_text, spoken=bool(spoken)):
                return
            stripped = user_text.strip()
            if not stripped:
                continue

            if not spoken and stripped.startswith("/"):
                if not self._command(stripped):
                    break
                continue

            if not spoken and (shell_cmd := parse_shell_escape(stripped)) is not None:
                prefill = self._shell(shell_cmd)
                if self.console.is_tty:
                    self.console.print()
                continue
            if self.console.is_tty:
                self.console.print()
            images = (
                self.composer.take_pictures() if not spoken and self.opts.prompt_fn is None else ()
            )
            prefill = self._turn(stripped, spoken=bool(spoken), pictures=images)

    def _command(self, line: str) -> bool:
        previous = self.console.frames.transcript if self.console.frames else None
        if not handle_slash(line, self.slash_ctx):
            return False
        self.session_id = self.slash_ctx.session_id
        if (
            self.console.is_tty
            and self.opts.prompt_fn is None
            and not self.composer.viewport.welcome
            and (not self.console.frames or self.console.frames.transcript is previous)
        ):
            self.console.print()
        return True

    def _read(self, spoken: str, prefill: str) -> str | None:
        if spoken:
            print_prompt(self.console, spoken)
            return spoken
        if self.opts.prompt_fn is None:
            self.composer.voice_pending = (
                (lambda: not self.wake_queue.empty()) if self.wake_client is not None else None
            )
            return self.composer.prompt(prefill=prefill)
        try:
            return self.opts.prompt_fn("\u276f ")
        except EOFError:
            return None

    def _shell(self, shell_cmd: str) -> str:
        if self.status.mode is PermissionMode.PLAN:
            self.console.print(
                Text(
                    "Plan mode blocks shell commands. Press Shift+Tab to change modes.",
                    style="jarvis.warn",
                )
            )
            return ""
        if self.opts.read_only or not self.runtime.gate.allowed():
            self.console.warn("Commands unavailable for this project.")
            return ""
        if credential_input(shell_cmd):
            self.console.print(Text("Keep passwords out of commands.", style="jarvis.err"))
            return ""
        if self.runtime.gate.approve(shell_cmd):
            if self.console.is_tty and self.opts.prompt_fn is None:
                return self.runner.shell(
                    shell_cmd,
                    self.runtime.gate.on_output,
                    int(self.cfg.coding.shell.timeout_s or 180),
                )
            outcome = run_local_command(
                shell_cmd, self.folder, on_output=self.runtime.gate.on_output
            )
            style = "jarvis.muted" if outcome.ok else "jarvis.err"
            self.console.print(Text(sanitize_terminal(outcome.text), style=style))
        elif self.opts.prompt_fn is not None or not self.console.is_tty:
            self.console.print(Text("· Command refused.", style="jarvis.muted"))

        return ""

    def _rename(self, title: str) -> None:
        with self._metadata:
            self._save_meta(title)
            self.status.title = title

    def _compact(self) -> bool:
        with self.runner.model_slot:
            return self.runtime.agent.compact(everything=True)

    def _save_session(self) -> None:
        memory = self.runtime.agent.memory
        memory.save(self.sessions.conversation_path(self.session_id))
        with self._metadata:
            self.turns_count = len(memory.turns)
            self.timings = {
                t.uid: self.timings[t.uid] for t in memory.turns if t.uid in self.timings
            }
            self._save_meta(self.status.title)

    def _save_meta(self, title: str) -> None:
        self.sessions.save_meta(
            self.session_id,
            cwd=self.folder,
            preview=self.first_prompt,
            turns=self.turns_count,
            context_tokens=self.runtime.agent.memory.cost(),
            effort=self.status.effort,
            title=title,
            timings=self.timings,
        )

    def _name_session(self) -> None:
        sid = self.session_id
        with self._metadata:
            if self.status.title or sid in self._naming:
                return
            self._naming.add(sid)
        context = title_context(self.runtime.agent.memory)

        def name() -> None:
            try:
                with self.runner.model_slot:
                    title = infer_title(self.runtime.model, context)
                self._apply_title(sid, title)
            except GatewayError, OSError, ValueError, RecursionError:
                # A later successful exchange can supply a clearer topic or retry a busy gateway.
                return
            finally:
                with self._metadata:
                    self._naming.discard(sid)

        self._titles.submit(name)

    def _apply_title(self, sid: str, title: str) -> None:
        with self._metadata:
            if title and self.sessions.finish_title(sid, title) and self.session_id == sid:
                self.status.title = title
                self._refresh()

    def _checkpoint(self, stripped: str) -> None:
        journal = self.runtime.gate.journal
        journal.bind(self.session_id)
        if not self.turns_count:
            self.first_prompt = stripped
            journal.on_intent = lambda: self._save_meta(self.status.title)
        else:
            journal.on_intent = None
        journal.checkpoint({"words": stripped})
        self.runtime.refresh()
        self.runner.checkpoint = journal.checkpoint

    def _turn(
        self, stripped: str, *, spoken: bool, draft: str = "", pictures: tuple[Picture, ...] = ()
    ) -> str:
        if credential_input(stripped):
            self.console.print(Text("Keep passwords out of chat.", style="jarvis.err"))
            return draft
        self._checkpoint(stripped)
        previous = self.runtime.agent.memory.turns[-1:]
        self.runtime.agent.set_thinking(coding.settings(self.cfg, self.status.effort))
        if self.console.is_tty and self.opts.prompt_fn is None and not spoken:
            self.runner.publish_reply = self.composer.viewport.show_reply
        else:
            self.runner.publish_reply = self.console.print
        turn = self.runner.run(self.runtime.agent, stripped, draft=draft, pictures=pictures)
        if turn.cancelled or turn.failed:
            self.runtime.gate.journal.interrupted()
        prefill = turn.queued_input
        memory = self.runtime.agent.memory
        if not memory.turns or memory.turns[-1:] == previous:
            return prefill
        self.first_prompt = self.first_prompt or stripped
        if turn.timing:
            self.timings[memory.turns[-1].uid] = turn.timing
        self._save_session()
        if not turn.failed and not turn.cancelled:
            self.runtime.gate.journal.completed()
            if turn.reply.strip() and not turn.error and not self.runner.followups.queued:
                self._name_session()
        if (
            turn.reply.strip()
            and not turn.cancelled
            and not self.opts.no_voice
            and (self.cfg.client.speak_replies or bool(spoken))
        ):
            try:
                speak_text(self.runtime.session, turn.reply)
            except VoiceClientError as exc:
                self.console.print(
                    Text(f"· Speech: {sanitize_terminal(str(exc))}", style="jarvis.warn")
                )
        return prefill
