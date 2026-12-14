"""Main inline TUI state machine (`COMPOSE` <-> `RUNNING` <-> `PROMPT`) for `jarvis`."""

from __future__ import annotations

import contextlib
import queue
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from rich.text import Text

from jarvis import __version__, config
from jarvis.client import trust
from jarvis.client.client import GatewayError, Transport
from jarvis.client.gate import run_local_command
from jarvis.client.runtime import RuntimeOptions, TesterNotSignedInError, build_tester_runtime
from jarvis.tui.composer import Composer, StatusInfo, parse_shell_escape, read_git_branch
from jarvis.tui.console import TuiConsole, sanitize_terminal
from jarvis.tui.live import TurnRunner
from jarvis.tui.modes import PermissionMode, next_mode
from jarvis.tui.picker import Choice, pick_one
from jarvis.tui.sessions import SessionStore, new_session_id
from jarvis.tui.slash import SlashContext, handle_slash
from jarvis.voice_client import VoiceClientError
from jarvis.voice_client.ptt import PushToTalkSession
from jarvis.voice_client.tts import speak_text
from jarvis.voice_client.wake import WAKE_DISCLOSURE, WakeCallbacks, WakeClient

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.client.runtime import TesterRuntime


@dataclass(frozen=True, slots=True)
class TuiOptions:
    """Launch options for `run_tui`."""

    folder: Path | None = None
    yolo: bool = False
    effort: str | None = None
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
    folder = (opts.folder or Path.cwd()).resolve()

    if not _ensure_trusted_inline(
        folder,
        yolo=opts.yolo,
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
                Choice("a", "Always allow in this session", hotkey="a"),
                Choice("n", "Deny", hotkey="n"),
            ],
            default=2,
            subtitle=message.strip(),
            console=console,
        )
        return picked or "n"

    try:
        runtime = build_tester_runtime(
            folder,
            yolo=opts.yolo,
            cfg=cfg,
            options=RuntimeOptions(
                state_dir=opts.state_dir,
                on_warning=lambda w: console.print(
                    Text(f"· {sanitize_terminal(w)}", style="jarvis.warn")
                ),
                on_written=lambda _p, _s: None,
                prompt=_gate_prompt,
                transport=opts.transport,
            ),
        )
    except (TesterNotSignedInError, GatewayError) as exc:
        console.print(Text(f"jarvis: {sanitize_terminal(str(exc))}", style="jarvis.err"))
        return 2

    app = _Interactive(opts, console, cfg, runtime)
    runtime.gate.prompt = lambda message: app.runner.ask(lambda: _gate_prompt(message))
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
        probed = self.runtime.model.probe()
        spotify_linked: bool | None = None
        try:
            st = self.runtime.spotify.status()
            spotify_linked = st.linked if st.configured else None
        except GatewayError:
            spotify_linked = None

        effort = self.opts.effort or self.cfg.client.effort
        self.status = StatusInfo(
            cwd=_display_cwd(self.folder),
            branch=read_git_branch(self.folder),
            model=probed.name or "remote",
            effort=effort,
            mode=mode,
            spotify_linked=spotify_linked,
            ptt_key=self.cfg.client.ptt_key,
        )

        self.sessions = SessionStore(
            (self.opts.state_dir / "sessions") if self.opts.state_dir else None
        )
        self.session_id = new_session_id()
        self.turns_count = 0
        self.first_prompt = ""

        self.wake_client: WakeClient | None = None
        self.wake_queue: queue.Queue[str] = queue.Queue()
        self.ptt_session: PushToTalkSession | None = None

        self.runtime.gate.confirm_edit = self._confirm_edit
        self.slash_ctx = SlashContext(
            runtime=self.runtime,
            console=self.console,
            status=self.status,
            sessions=self.sessions,
            session_id=self.session_id,
            on_new_session=self._new_session,
            on_load_session=self._resume,
            on_toggle_wake=lambda enabled: self._toggle_wake(enable=enabled),
            prompt_fn=self.opts.prompt_fn,
        )

        self.runner = TurnRunner(
            self.console,
            self.folder,
            on_context_pct=lambda pct: setattr(self.status, "context_pct", pct),
        )

    @cached_property
    def composer(self) -> Composer:
        """Open terminal input only when the session needs an interactive prompt."""
        return Composer(
            self.folder,
            self.status,
            on_cycle_mode=self._cycle_mode,
            on_ptt_toggle=self._toggle_ptt,
            history_file=(self.opts.state_dir / "tui-history") if self.opts.state_dir else None,
        )

    def _load_session(self, sid: str) -> bool:
        summary = self.sessions.resolve(sid)
        if summary is None:
            return False
        saved_conv = self.sessions.conversation_path(summary.session_id)
        if not saved_conv.is_file():
            return False
        if not self.runtime.agent.resume(saved_conv):
            return False
        self.session_id = summary.session_id
        self.turns_count = summary.turns
        self.first_prompt = summary.preview
        return True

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
                on_state=lambda s: setattr(self.status, "voice_state", s),
                on_wake=lambda phrase: self.console.print(
                    Text(f"● Heard wake word ({sanitize_terminal(phrase)})", style="jarvis.accent")
                ),
                on_final=self.wake_queue.put,
                on_error=lambda err: self.console.print(
                    Text(f"· Voice: {sanitize_terminal(err)}", style="jarvis.warn")
                ),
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
            self.console.print(Text("· Voice is disabled (--no-voice).", style="jarvis.muted"))
            return None
        if self.ptt_session is None or not self.ptt_session.active:
            self.ptt_session = PushToTalkSession(self.runtime.session)
            self.ptt_session.start()
            self.status.ptt_recording = True
            return None
        self.status.ptt_recording = False
        active, self.ptt_session = self.ptt_session, None
        try:
            return active.finish()
        except VoiceClientError as exc:
            self.console.print(
                Text(f"· Dictation error: {sanitize_terminal(str(exc))}", style="jarvis.warn")
            )
            return None

    def _confirm_edit(self, path: str) -> bool:
        return (
            self.runner.ask(
                lambda: (
                    pick_one(
                        f"Write {path}?",
                        [Choice("y", "Allow once", hotkey="y"), Choice("n", "Deny", hotkey="n")],
                        default=1,
                        console=self.console,
                        prompt_fn=self.opts.prompt_fn,
                    )
                    or "n"
                )
            )
            == "y"
        )

    def _cycle_mode(self) -> PermissionMode:
        new = next_mode(self.status.mode)
        self.runtime.gate.yolo = new is PermissionMode.YOLO
        self.runtime.gate.confirm_edit = self._confirm_edit if new is PermissionMode.ASK else None
        return new

    def _new_session(self) -> str:
        self.runtime.agent.forget()
        self.turns_count = 0
        self.first_prompt = ""
        return new_session_id()

    def _resume(self, sid: str) -> bool:
        if not self._load_session(sid):
            return False
        self.slash_ctx.session_id = self.session_id
        return True

    def _welcome(self) -> None:
        if self.opts.resume_id:
            self._resume(self.opts.resume_id)
        elif self.opts.continue_last and (
            latest := self.sessions.list_sessions(cwd=self.folder, limit=1)
        ):
            self._resume(latest[0].session_id)

        # Clean 3-line welcome header directly in native scrollback (zero alt-screen).
        header = Text()
        header.append(f"Jarvis {__version__}", style="bold jarvis.accent")
        header.append(f" · {sanitize_terminal(self.status.cwd)}", style="jarvis.muted")
        if self.status.branch:
            header.append(f" ({sanitize_terminal(self.status.branch)})", style="jarvis.muted")
        self.console.print(header)
        self.console.print(
            Text(
                f"{sanitize_terminal(self.status.model)} · "
                f"{sanitize_terminal(self.runtime.session.server)} · "
                f"effort:{self.status.effort} · {self.status.mode.label}",
                style="jarvis.muted",
            )
        )
        self.console.print(
            Text(
                f"Type a message, /help for commands, @file to reference, !cmd for shell, "
                f"{self.status.ptt_key} for push-to-talk.",
                style="jarvis.muted",
            )
        )

    def run(self) -> int:
        self._welcome()
        try:
            self._loop()
        finally:
            if self.wake_client is not None:
                self.wake_client.stop()
            if self.ptt_session is not None:
                self.ptt_session.cancel()
        return 0

    def _loop(self) -> None:
        if (self.opts.listen or self.cfg.client.wake_enabled) and not self.opts.no_voice:
            self.console.print(
                Text(sanitize_terminal(self._toggle_wake(enable=True)), style="jarvis.accent")
            )

        prefill = ""
        while True:
            spoken = ""
            with contextlib.suppress(queue.Empty):
                spoken = self.wake_queue.get_nowait()

            user_text = self._read(spoken, prefill)
            prefill = ""
            if user_text is None:
                return
            stripped = user_text.strip()
            if not stripped:
                continue

            if not spoken and stripped.startswith("/"):
                if not handle_slash(stripped, self.slash_ctx):
                    break
                self.session_id = self.slash_ctx.session_id
                continue

            if not spoken and (shell_cmd := parse_shell_escape(stripped)) is not None:
                self._shell(shell_cmd)
                continue
            prefill = self._turn(stripped, spoken=bool(spoken))

    def _read(self, spoken: str, prefill: str) -> str | None:
        if spoken:
            self.console.print(Text(f"\u276f {sanitize_terminal(spoken)}", style="jarvis.user"))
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

    def _shell(self, shell_cmd: str) -> None:
        if self.runtime.gate.approve(shell_cmd):
            outcome = run_local_command(shell_cmd, self.folder)
            style = "jarvis.muted" if outcome.ok else "jarvis.err"
            self.console.print(Text(sanitize_terminal(outcome.text), style=style))
        else:
            self.console.print(Text("· Command refused.", style="jarvis.muted"))

    def _turn(self, stripped: str, *, spoken: bool) -> str:
        self.runtime.agent.set_thinking(
            self.cfg.chat.model_copy(
                update={"thinking": self.status.effort, "thinking_max": self.status.effort}
            )
        )
        turn = self.runner.run(self.runtime.agent, stripped)
        prefill = turn.queued_input
        self.turns_count += 1
        if not self.first_prompt:
            self.first_prompt = stripped
        self.sessions.save_meta(
            self.session_id,
            cwd=self.folder,
            preview=self.first_prompt,
            turns=self.turns_count,
            effort=self.status.effort,
        )
        self.runtime.agent.memory.save(self.sessions.conversation_path(self.session_id))
        if (
            turn.reply.strip()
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
