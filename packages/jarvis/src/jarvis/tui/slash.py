"""Handle slash commands in the inline terminal."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text

from jarvis import __version__, config, paths
from jarvis.client import trust
from jarvis.client.client import GatewayError, format_usage_lines, get_usage
from jarvis.tui.composer import SLASH_COMMANDS
from jarvis.tui.console import TuiConsole, sanitize_terminal
from jarvis.tui.picker import Choice, pick_one
from jarvis.tui.settings import Settings

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.client.runtime import TesterRuntime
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
    on_toggle_wake: Callable[[bool], str]
    prompt_fn: Callable[[str], str] | None = None


def handle_slash(line: str, ctx: SlashContext) -> bool:
    """Execute one `/...` slash command; return True to keep running, False to exit."""
    parts = line.strip().split()
    cmd = parts[0].lower()
    arg = " ".join(parts[1:]).strip()

    if cmd in {"/exit", "/quit"}:
        return False
    handlers = {
        "/help": _show_help,
        "/config": _handle_settings,
        "/model": _handle_model,
        "/usage": _handle_usage,
        "/trust": _handle_trust,
        "/status": _handle_status,
    }
    if cmd in handlers:
        handlers[cmd](ctx)
    elif cmd == "/clear":
        ctx.session_id = ctx.on_new_session()
        ctx.console.print(Text("· Started a new conversation.", style="jarvis.muted"))
    elif cmd == "/resume":
        _handle_resume(arg, ctx)
    elif cmd == "/effort":
        _handle_effort(arg, ctx)
    elif cmd == "/spotify":
        _handle_spotify(arg, ctx)
    elif cmd == "/wake":
        _handle_wake(arg, ctx)
    else:
        ctx.console.print(
            Text(f"Unknown command: {sanitize_terminal(cmd)} (try /help)", style="jarvis.warn")
        )
    return True


def _show_help(ctx: SlashContext) -> None:
    table = Table(show_header=False, box=None, padding=(0, 2))
    for name, desc in SLASH_COMMANDS:
        table.add_row(Text(name, style="jarvis.accent"), Text(desc, style="jarvis.muted"))
    ctx.console.print(table)
    ctx.console.print(
        Text(
            f"Keys: Enter send · Alt+Enter or \\+Enter newline · Shift+Tab permission mode · "
            f"{ctx.status.ptt_key} push-to-talk · !cmd shell · Esc cancel · Ctrl+O tool details",
            style="jarvis.muted",
        )
    )


def _handle_resume(arg: str, ctx: SlashContext) -> None:
    if arg:
        if ctx.on_load_session(arg):
            ctx.console.print(
                Text(f"· Resumed session {sanitize_terminal(arg)}.", style="jarvis.ok")
            )
        else:
            ctx.console.print(
                Text(f"Session {sanitize_terminal(arg)} not found.", style="jarvis.warn")
            )
        return
    listed = ctx.sessions.list_sessions(limit=12)
    if not listed:
        ctx.console.print(Text("No saved sessions yet.", style="jarvis.muted"))
        return
    choices = [
        Choice(s.session_id, s.preview, hint=f"{s.session_id} · {s.turns} turns") for s in listed
    ]
    picked = pick_one("Resume session", choices, console=ctx.console, prompt_fn=ctx.prompt_fn)
    if picked and ctx.on_load_session(picked):
        ctx.console.print(Text(f"· Resumed session {picked}.", style="jarvis.ok"))


def _handle_effort(arg: str, ctx: SlashContext) -> None:
    valid = config.EFFORTS
    choice = arg.lower()
    if not choice:
        picked = pick_one(
            "Thinking effort",
            [Choice(e, e) for e in valid],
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
    probed = ctx.runtime.model.probe()
    ctx.status.model = probed.name or "remote"
    detail = probed.report("remote model", label="gateway")
    ctx.console.print(Text(f"Served model (read-only): {sanitize_terminal(detail)}", style="bold"))
    ctx.console.print(
        Text(
            "Model switching runs on the host machine (`jarvisctl model`).",
            style="jarvis.muted",
        )
    )


def _handle_usage(ctx: SlashContext) -> None:
    try:
        data = get_usage(ctx.runtime.session)
    except GatewayError as exc:
        ctx.console.print(
            Text(f"Could not read usage: {sanitize_terminal(str(exc))}", style="jarvis.err")
        )
        return
    for line in format_usage_lines(data):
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


def _handle_status(ctx: SlashContext) -> None:
    probed = ctx.runtime.model.probe()
    rows = [
        ("jarvis", __version__),
        ("gateway", ctx.runtime.session.server),
        ("model", probed.name or "remote"),
        ("session", ctx.session_id),
        ("folder", str(ctx.runtime.folder)),
        ("mode", ctx.status.mode.label),
        ("effort", ctx.status.effort),
        ("voice", ctx.status.voice_state),
        ("config", str(paths.config_file())),
        ("audit", str(paths.audit_file())),
    ]
    table = Table(show_header=False, box=None, padding=(0, 2))
    for key, val in rows:
        table.add_row(Text(key, style="jarvis.muted"), Text(sanitize_terminal(val)))
    ctx.console.print(table)


def _handle_settings(ctx: SlashContext) -> None:
    panel = Settings(ctx.status)
    if ctx.prompt_fn is not None or not ctx.console.is_tty:
        for label, value, command in panel.matches():
            ctx.console.print(Text(f"{label}  {sanitize_terminal(value)}  {command}"))
    elif picked := panel.choose():
        handle_slash(picked, ctx)
