"""Handle slash commands in the inline terminal."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app_session
from prompt_toolkit.key_binding import KeyBindings
from rich.table import Table
from rich.text import Text

from jarvis import __version__, config, paths
from jarvis.client import trust
from jarvis.client.client import GatewayError, format_usage_lines, get_usage
from jarvis.tui.composer import SLASH_COMMANDS
from jarvis.tui.console import TuiConsole, sanitize_terminal
from jarvis.tui.frames import configure_escape
from jarvis.tui.modes import PermissionMode
from jarvis.tui.picker import Choice, pick_one
from jarvis.tui.sessions import session_title
from jarvis.tui.settings import PanelData, Settings

if TYPE_CHECKING:
    from collections.abc import Callable

    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

    from jarvis.client.runtime import TesterRuntime
    from jarvis.model import ModelStatus
    from jarvis.tui.composer import StatusInfo
    from jarvis.tui.sessions import SessionStore


@dataclass(slots=True)
class SlashContext:
    """Mutable session references manipulated by inline TUI slash commands."""

    runtime: TesterRuntime
    console: TuiConsole
    status: StatusInfo
    sessions: SessionStore
    session_id: str
    on_new_session: Callable[[], str]
    on_load_session: Callable[[str], bool]
    on_rename: Callable[[str], None]
    on_compact: Callable[[], bool]
    on_save_session: Callable[[], None]
    on_toggle_wake: Callable[[bool], str]
    prompt_fn: Callable[[str], str] | None = None


def handle_slash(line: str, ctx: SlashContext) -> bool:
    """Execute one `/...` slash command; return True to keep running, False to exit."""
    parts = line.strip().split()
    cmd = parts[0].lower()
    if cmd == "/options":
        cmd = "/config"
    arg = " ".join(parts[1:]).strip()

    if cmd in {"/exit", "/quit"}:
        return False
    actions = {
        "/sources": _sources,
        "/rename": _handle_rename,
        "/resume": _handle_resume,
        "/effort": _handle_effort,
        "/followups": _handle_followups,
        "/time-format": _handle_time_format,
        "/spotify": _handle_spotify,
        "/wake": _handle_wake,
    }
    handlers = {
        "/help": _show_help,
        "/context": _context,
        "/compact": _compact,
        "/steps": _steps,
        "/recovery": _recovery,
        "/config": _handle_settings,
        "/model": _handle_model,
        "/usage": _handle_usage,
        "/trust": _handle_trust,
        "/status": _handle_status,
    }
    if cmd in {"/config", "/usage", "/status"} and ctx.console.is_tty and ctx.prompt_fn is None:
        _open_panel(ctx, cmd)
    elif cmd in handlers:
        handlers[cmd](ctx)
    elif cmd == "/clear":
        ctx.session_id = ctx.on_new_session()
        ctx.status.context_pct = None
        if ctx.console.is_tty:
            if ctx.console.frames:
                ctx.console.frames.history_rows = 0
                ctx.console.frames.opening = None
            if sys.platform == "win32":
                output = get_app_session().output
                output.erase_screen()
                output.cursor_goto(0, 0)
                output.flush()
            else:
                ctx.console.rich.clear(home=True)
        else:
            ctx.console.print(Text("· Started a new conversation.", style="jarvis.muted"))
    elif cmd in actions:
        actions[cmd](arg, ctx)
    else:
        ctx.console.print(
            Text(f"Unknown command: {sanitize_terminal(cmd)} (try /help)", style="jarvis.warn")
        )
    return True


def _compact(ctx: SlashContext) -> None:
    agent = ctx.runtime.agent
    before = agent.context_use()
    if before.turns <= 1:
        ctx.console.print(
            Text("Nothing to compact. The latest exchange stays intact.", style="jarvis.muted")
        )
        return
    ctx.console.print(Text("Summarizing earlier turns…", style="jarvis.muted"))
    if not ctx.on_compact():
        ctx.console.warn("Could not summarize earlier turns. Conversation unchanged.")
        return
    after = agent.context_use()
    ctx.status.context_pct = min(100, round(100 * after.used / max(1, after.window)))
    try:
        ctx.on_save_session()
    except OSError, ValueError:
        ctx.console.warn("Compacted in memory. Could not save the session.")
        return
    count = before.turns - after.turns
    ctx.console.print(
        Text(
            f"Compacted {count} earlier {'turn' if count == 1 else 'turns'}. "
            f"Context {before.used:,} → {after.used:,} tokens. Latest exchange kept.",
            style="jarvis.ok",
        )
    )


def _context(ctx: SlashContext) -> None:
    usage = ctx.runtime.agent.context_use()
    percent = min(100, round(100 * usage.used / max(1, usage.window)))
    ctx.console.print(
        Text(
            f"Context  {usage.used:,} / {usage.window:,} tokens  ·  {percent}%  ·  "
            f"{usage.turns} turn" + ("" if usage.turns == 1 else "s"),
            style="bold",
        )
    )
    ctx.console.print(
        Text(
            f"Prompt and tools {usage.fixed:,}  ·  "
            f"Memory {usage.memory:,} / {usage.memory_budget:,}  ·  "
            + ("Summarized" if usage.summarized else "No summary"),
            style="jarvis.muted",
        )
    )


def _recovery(ctx: SlashContext) -> None:
    missing = ctx.runtime.gate.journal.unresolved()
    if not missing:
        ctx.console.print(Text("No unresolved actions in this session.", style="jarvis.muted"))
        return
    ctx.console.print(Text("Unconfirmed actions", style="bold"))
    for label in dict.fromkeys(missing):
        ctx.console.print(Text(f"  {label}  x{missing.count(label)}"))
    ctx.console.print(
        Text(
            "Pending means the final result is missing. An uncertain action may have run. "
            "Commands and checks are blocked in this session. Inspect the results independently.",
            style="jarvis.warn",
        )
    )


def _sources(arg: str, ctx: SlashContext) -> None:
    pages = ctx.status.sources.pages
    if arg:
        key = arg.strip("[]").upper()
        ctx.console.print(pages.get(key, Text("Unavailable reference.", style="jarvis.warn")))
    elif pages:
        selected = pick_one(
            "Read snapshots",
            [Choice(key, detail.plain.splitlines()[0]) for key, detail in pages.items()],
            status=ctx.status,
            console=ctx.console,
            prompt_fn=ctx.prompt_fn,
            summarize=False,
        )
        if selected is not None and selected in pages:
            ctx.console.print(pages[selected])
    else:
        ctx.console.print(Text("No read snapshots in the last turn.", style="jarvis.muted"))


def _steps(ctx: SlashContext) -> None:
    steps = ctx.status.steps
    if not steps:
        ctx.console.print(Text("No tool results in the last turn.", style="jarvis.muted"))
        return
    choices = [Choice(str(i), step.plain.splitlines()[0]) for i, step in enumerate(steps)]
    selected = pick_one(
        "Tool results",
        choices,
        status=ctx.status,
        console=ctx.console,
        prompt_fn=ctx.prompt_fn,
        summarize=False,
    )
    if selected is not None:
        ctx.console.print(steps[int(selected)])


_HELP_COLUMNS = 40


def _show_help(ctx: SlashContext) -> None:
    table = Table.grid(padding=(0, 2))
    for name, desc in SLASH_COMMANDS:
        command = Text(name, style="jarvis.accent")
        detail = Text(desc, style="jarvis.muted", overflow="fold")
        if ctx.console.rich.width < _HELP_COLUMNS:
            table.add_row(command)
            table.add_row(detail)
        else:
            table.add_row(command, detail)
    ctx.console.print(table)
    modes = Table.grid(padding=(0, 2))
    for mode in PermissionMode:
        modes.add_row(Text(mode.label, style=mode.style), Text(mode.help_text))
    ctx.console.print(modes)
    ptt = ctx.status.ptt_key.replace("c-", "CTRL+").upper()
    keys = Text("Keys  ", style="jarvis.muted")
    for key, description in (
        ("ENTER", " send · "),
        ("ALT+ENTER", " or "),
        ("\\+ENTER", " newline · "),
        ("SHIFT+TAB", " permission mode · "),
        (ptt, " push-to-talk · "),
        ("!cmd", " shell · "),
        ("ESC", " cancel · "),
        ("CTRL+V", " paste image or video · "),
        ("CTRL+O", " toggle tool details · "),
        ("CTRL+END", " jump to bottom\nWhile working  "),
        ("ENTER", f" {ctx.status.while_working} · "),
        ("CTRL+S", " steer · "),
        ("CTRL+Q", " queue · "),
        ("CTRL+ENTER", " or "),
        ("CTRL+X CTRL+S", " send now · "),
        ("↑", " edit queued"),
    ):
        keys.append(key, style="not dim")
        keys.append(description)
    ctx.console.print(keys)


def _handle_rename(arg: str, ctx: SlashContext) -> None:
    if not arg:
        keys = KeyBindings()

        @keys.add("escape", eager=True)
        def cancel(event: KeyPressEvent) -> None:
            event.app.exit(result="")

        ask = ctx.prompt_fn
        try:
            if ask is None:
                session = PromptSession[str](key_bindings=keys, erase_when_done=True)
                configure_escape(session.app)
                ask = session.prompt
            arg = ask("Session name: ")
        except EOFError, KeyboardInterrupt:
            return
    if name := session_title(arg):
        ctx.on_rename(name)
        ctx.console.print(Text("· Session name: " + name, style="jarvis.ok"))


def _handle_resume(arg: str, ctx: SlashContext) -> None:
    if arg:
        if ctx.on_load_session(arg):
            if ctx.console.frames:
                return
            ctx.console.print(
                Text(
                    f"· Resumed session {ctx.status.title or sanitize_terminal(arg)}.",
                    style="jarvis.ok",
                )
            )
        else:
            ctx.console.print(
                Text(f"Session {sanitize_terminal(arg)} not found.", style="jarvis.warn")
            )
        return
    listed = ctx.sessions.list_sessions(limit=12, cwd=ctx.runtime.folder)
    if not listed:
        ctx.console.print(Text("No saved sessions yet.", style="jarvis.muted"))
        return
    choices = []
    for session in listed:
        tokens = ctx.sessions.context_size(session)
        choices.append(
            Choice(
                session.session_id,
                session.title or f"Untitled {session.session_id}",
                hint=f"{tokens:,} tokens" if tokens is not None else "—",
                last_active=session.last_active_at(ctx.status.time_format),
            )
        )
    picked = pick_one(
        "Resume session",
        choices,
        status=ctx.status,
        console=ctx.console,
        prompt_fn=ctx.prompt_fn,
        summarize=False,
    )
    if picked:
        _handle_resume(picked, ctx)


def _handle_time_format(arg: str, ctx: SlashContext) -> None:
    choice = arg.lower()
    if choice not in {"12h", "24h"}:
        ctx.console.print(
            Text(
                f"Time format · {ctx.status.time_format}. Use /time-format 12h or /time-format 24h."
            )
        )
        return
    saved = config.load()
    chat = saved.chat.model_copy(update={"time_format": choice})
    config.save(saved.model_copy(update={"chat": chat}), base=saved)
    ctx.status.time_format = chat.time_format
    if ctx.console.frames:
        ctx.console.frames.update_times(chat.time_format)
    ctx.console.print(Text(f"· Time format · {choice}", style="jarvis.ok"))


def _handle_followups(arg: str, ctx: SlashContext) -> None:
    choice = arg.lower()
    if choice not in {"steer", "queue"}:
        ctx.console.print(
            Text(
                f"Enter while working · {ctx.status.while_working}. "
                "Use /followups steer or /followups queue."
            )
        )
        return
    saved = config.load()
    chat = saved.chat.model_copy(update={"while_working": choice})
    updated = saved.model_copy(update={"chat": chat})
    config.save(updated, base=saved)
    ctx.status.while_working = choice
    ctx.console.print(Text(f"· Enter while working · {choice}", style="jarvis.ok"))


def _handle_effort(arg: str, ctx: SlashContext) -> None:
    valid = config.EFFORTS
    choice = arg.lower()
    if not choice:
        picked = pick_one(
            "Thinking effort",
            [Choice(e, e, "Current" if e == ctx.status.effort else "") for e in valid],
            status=ctx.status,
            summarize=False,
            default=valid.index(ctx.status.effort) if ctx.status.effort in valid else 1,
            console=ctx.console,
            prompt_fn=ctx.prompt_fn,
        )
        if not picked:
            return
        choice = picked
    if choice not in valid:
        ctx.console.print(Text(f"Effort must be one of: {', '.join(valid)}", style="jarvis.warn"))
        return
    ctx.status.effort = valid[valid.index(choice)]
    saved = config.load()
    updated = saved.model_copy(
        update={"client": saved.client.model_copy(update={"effort": choice})}  # type: ignore[arg-type]
    )
    config.save(updated, base=saved)
    ctx.console.print(Text(f"· Effort set to {choice}.", style="jarvis.ok"))


def _handle_model(ctx: SlashContext) -> None:
    _choose_model(ctx)


def _choose_model(ctx: SlashContext) -> bool:
    """Return to Config when a model choice is cancelled there."""
    models: dict[str, ModelStatus] = {}
    error = ""

    def load() -> list[Choice]:
        nonlocal error
        try:
            models.update(ctx.runtime.model.available_models())
        except GatewayError, OSError, ValueError:
            error = "Could not load models. Try again."
            return []
        if not models:
            error = "No models are available right now."
            return []
        active = ctx.status.model if ctx.status.model in models else next(iter(models))
        return [Choice(name, name, "Current" if name == active else "") for name in models]

    selected = pick_one(
        "Model",
        load,
        status=ctx.status,
        console=ctx.console,
        prompt_fn=ctx.prompt_fn,
        summarize=False,
    )
    if error:
        ctx.console.print(Text(error, style="jarvis.warn"))
    elif selected and selected in models:
        ctx.runtime.model.select_model(models[selected])
        ctx.status.model = selected
        ctx.status.vision = models[selected].pictures
        if ctx.status.context_pct is not None:
            usage = ctx.runtime.agent.context_use()
            ctx.status.context_pct = min(100, round(100 * usage.used / max(1, usage.window)))
        ctx.console.print(Text(f"· Model set to {selected}.", style="jarvis.ok"))
    else:
        return False
    return True


def _handle_usage(ctx: SlashContext) -> None:
    try:
        data = get_usage(ctx.runtime.session)
    except GatewayError as exc:
        ctx.console.print(
            Text(f"Could not read usage: {sanitize_terminal(str(exc))}", style="jarvis.err")
        )
        return
    for line in format_usage_lines(data, time_format=ctx.status.time_format):
        ctx.console.print(Text(sanitize_terminal(line)))


def _handle_spotify(arg: str, ctx: SlashContext) -> None:
    sub = arg.split(maxsplit=1)[0].lower() if arg else "status"
    try:
        _spotify_action(sub, ctx)
    except GatewayError as exc:
        ctx.console.print(Text(f"Spotify error: {sanitize_terminal(str(exc))}", style="jarvis.err"))


def _spotify_action(sub: str, ctx: SlashContext) -> None:
    if sub == "status":
        st = ctx.runtime.spotify.status()
        ctx.status.spotify_linked = st.linked
        if not st.configured:
            ctx.console.print(
                Text("Spotify is not configured on this server.", style="jarvis.muted")
            )
        elif st.linked:
            ctx.console.print(
                Text("Spotify connected (shared with Jarvis Web).", style="jarvis.ok")
            )
        else:
            ctx.console.print(
                Text("Spotify not connected. Run /spotify login to link.", style="jarvis.warn")
            )
    elif sub == "login":
        url, expires = ctx.runtime.spotify.connect()
        ctx.console.print(
            Text(
                f"Open to connect Spotify (valid {expires // 60} min):\n  {url}",
                style="jarvis.accent",
            )
        )
    elif sub == "logout":
        ctx.runtime.spotify.disconnect()
        ctx.status.spotify_linked = False
        ctx.console.print(Text("Spotify disconnected.", style="jarvis.ok"))
    else:
        ctx.console.print(Text("Usage: /spotify [status | login | logout]", style="jarvis.warn"))


def _handle_wake(arg: str, ctx: SlashContext) -> None:
    sub = arg.lower()
    if sub in {"on", "start", "off", "stop"}:
        enabled = sub in {"on", "start"}
        msg = ctx.on_toggle_wake(enabled)
        style = "jarvis.accent" if enabled else "jarvis.muted"
        ctx.console.print(Text(sanitize_terminal(msg), style=style))
    else:
        ctx.console.print(
            Text(
                f"Wake listening: {ctx.status.voice_state} (use /wake on or /wake off)",
                style="jarvis.muted",
            )
        )


def _handle_trust(ctx: SlashContext) -> None:
    folders = [trust.display_folder(p) for p in trust.trusted_paths()]
    if not folders:
        ctx.console.print(Text("No trusted folders yet.", style="jarvis.muted"))
        return
    for folder in folders:
        ctx.console.print(Text(f"  {sanitize_terminal(folder)}"))


def _status_rows(ctx: SlashContext) -> list[tuple[str, str]]:
    probed = ctx.runtime.model.probe()
    return [
        ("jarvis", __version__),
        ("gateway", ctx.runtime.session.server),
        (
            "model",
            (probed.name or "remote")
            if probed.reachable
            else probed.report("remote", label="gateway"),
        ),
        ("session", ctx.session_id),
        ("name", ctx.status.title or "New session"),
        ("folder", str(ctx.runtime.folder)),
        ("mode", ctx.status.mode.label),
        ("effort", ctx.status.effort),
        ("voice", ctx.status.voice_state),
        *ctx.status.project_details(),
        ("config", str(paths.config_file())),
        ("audit", str(paths.audit_file())),
    ]


def _handle_status(ctx: SlashContext) -> None:
    table = Table(show_header=False, box=None, padding=(0, 2))
    for key, val in _status_rows(ctx):
        table.add_row(Text(key, style="jarvis.muted"), Text(sanitize_terminal(val)))
    ctx.console.print(table)


def _handle_settings(ctx: SlashContext) -> None:
    panel = Settings(ctx.status)
    for label, value, command in panel.matches():
        ctx.console.print(Text(f"{label}  {sanitize_terminal(value)}  {command}"))


def _open_panel(ctx: SlashContext, command: str) -> None:
    """Fetch data only on opening a tab, never on a redraw or resize."""

    def load(tab: str) -> PanelData:
        if tab == "Usage":
            return PanelData(usage=get_usage(ctx.runtime.session))
        return PanelData(
            details=tuple(
                (label[:1].upper() + label[1:], value) for label, value in _status_rows(ctx)
            )
        )

    panel = Settings(ctx.status, tab=command[1:].title(), heading=True, load=load)
    while selected := panel.choose():
        if selected != "/model":
            handle_slash(selected, ctx)
            return
        if _choose_model(ctx):
            return
