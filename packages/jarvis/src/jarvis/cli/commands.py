"""Command handlers for the cross-platform `jarvis` user CLI (ADR 0062)."""

from __future__ import annotations

import json
import shutil
import sys
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import cliout, config, paths
from jarvis.agent import Hooks
from jarvis.cli.parser import display_version
from jarvis.client import build_info, coding, gate
from jarvis.client import client as remote_client
from jarvis.client import creds as creds_mod
from jarvis.client.cli import (
    CliContext,
    cmd_login,
    cmd_logout,
    cmd_server,
    cmd_spotify,
    cmd_trust,
    cmd_usage,
    effective_server,
)
from jarvis.client.client import GatewayError, GatewayModel, TokenSession
from jarvis.client.gate import TrustPrompt, ensure_folder_trusted
from jarvis.client.runtime import (
    RuntimeOptions,
    TesterNotSignedInError,
    build_tester_runtime,
    probe_connections,
)
from jarvis.client.spotify import GatewaySpotifyClient
from jarvis.longterm import cli as memory_cli
from jarvis.voice_client import VoiceClientError
from jarvis.voice_client.tts import speak_text
from jarvis.voice_client.vad import ensure_vad_model
from jarvis.voice_client.wake import WAKE_DISCLOSURE, WakeCallbacks, WakeClient, fetch_wake_info

if TYPE_CHECKING:
    import argparse


def _read_piped_stdin() -> str:
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    try:
        return sys.stdin.read().strip()
    except OSError:
        return ""


def cmd_print(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Run one-shot non-interactive `jarvis -p [TEXT]` (with optional piped stdin)."""
    env = ctx or CliContext()
    explicit = str(getattr(args, "print_prompt", "") or "").strip()
    piped = _read_piped_stdin()
    prompt_text = f"{explicit}\n\n{piped}" if explicit and piped else explicit or piped
    if not prompt_text:
        print("jarvis: pass a prompt after -p or pipe text on stdin.", file=sys.stderr)
        return 2

    folder = Path(args.folder).expanduser().resolve() if args.folder else Path.cwd().resolve()
    yolo = bool(getattr(args, "yolo", False) or getattr(args, "yolofr", False))
    io = TrustPrompt(
        prompt=env.prompt,
        stream=sys.stderr,
        state_dir=env.state_dir,
        yolofr=bool(getattr(args, "yolofr", False)),
    )
    if not ensure_folder_trusted(folder, yolo=yolo, io=io):
        return 2
    try:
        runtime = build_tester_runtime(
            folder,
            yolo=yolo,
            cfg=config.load(env.config_file),
            options=RuntimeOptions(
                yolofr=bool(getattr(args, "yolofr", False)),
                read_only=bool(getattr(args, "read_only", False)),
                effort=args.effort,
                state_dir=env.state_dir,
                prompt=env.prompt,
                transport=env.transport,
            ),
        )
    except (TesterNotSignedInError, GatewayError) as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2
    outcomes: list[str] = []
    receipts: list[dict[str, object]] = []

    def record(event: dict[str, object]) -> None:
        if event.get("event") == "tool_outcome" and event.get("version") == 1:
            fields = (
                "attempt",
                "op",
                "environment",
                "phase",
                "source",
                "outcome",
                "reason",
                "mode",
                "changes",
                "incomplete",
                "started",
                "exit_code",
                "certain",
                "elapsed_ms",
                "truncated",
            )
            receipts.append({key: event[key] for key in fields if key in event})

    try:
        reply = runtime.agent.handle(prompt_text, Hooks(finished=outcomes.append, recorded=record))
    except GatewayError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 1
    finally:
        runtime.agent.release_operations()
    args.print_answer = {
        "reply": reply,
        "server": runtime.session.server,
        "checks": list(runtime.gate.journal.checks.values()),
        "tool_outcomes": receipts,
        "outcome": outcomes[-1] if outcomes else "unknown",
    }
    if outcomes and outcomes[-1] != "completed":
        args.print_answer["error"] = reply
        print(reply, file=sys.stderr)
        return 1
    print(reply)
    return 0


def cmd_status(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Show sign-in, backend server, model reachability, and Spotify status."""
    env = ctx or CliContext()
    cfg = config.load(env.config_file)
    server_url, server_source = effective_server(cfg)
    saved = creds_mod.load(state_dir=env.state_dir)
    payload: dict[str, object] = {
        "version": display_version(),
        "signed_in": saved is not None,
        "server": saved.server if saved else (server_url or None),
        "server_source": server_source,
        "model": None,
        "model_reachable": False,
        "spotify_linked": None,
        "vad_cached": paths.vad_cache_file().is_file(),
    }
    if saved is not None:
        session = TokenSession(saved, state_dir=env.state_dir, transport=env.transport)
        probed, linked = probe_connections(GatewayModel(session), GatewaySpotifyClient(session))
        payload["model"] = probed.name
        payload["model_reachable"] = probed.reachable
        payload["spotify_linked"] = linked
    args.status_answer = payload
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
        return 0
    print(f"Jarvis {display_version()}")
    print(f"Server:  {payload['server'] or 'not configured'} ({server_source})")
    print(f"Account: {'signed in' if saved else 'not signed in (run `jarvis login`)'}")
    if saved:
        model_label = payload["model"] or (
            "reachable" if payload["model_reachable"] else "unreachable"
        )
        print(f"Model:   {model_label}")
        if payload["spotify_linked"] is not None:
            print(f"Spotify: {'connected' if payload['spotify_linked'] else 'not connected'}")
    print(f"VAD:     {'cached' if payload['vad_cached'] else 'not downloaded yet'}")
    return 0


def cmd_model(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Show the served remote model (read-only)."""
    env = ctx or CliContext()
    saved = creds_mod.load(state_dir=env.state_dir)
    if saved is None:
        args.model_answer = {"signed_in": False}
        print(cliout.check("not signed in", "run `jarvis login`", ok=False))
        return 1
    session = TokenSession(saved, state_dir=env.state_dir, transport=env.transport)
    probed = GatewayModel(session).probe()
    args.model_answer = {
        "server": saved.server,
        "reachable": probed.reachable,
        "name": probed.name,
        "state": probed.state,
        "context": probed.context,
        "pictures": probed.pictures,
        "read_only": True,
    }
    print(probed.report("remote model", label="gateway"))
    print(cliout.note("Model switching runs on the host machine (`jarvisctl model`)."))
    return 0 if probed.reachable else 1


def cmd_tools(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """List the local and gateway tools available to `jarvis`."""
    del ctx
    tool_names = [
        "use_tools",
        "todo_write",
        "list_files",
        "read_guide",
        "preview_open",
        "preview_inspect",
        "preview_interact",
        "preview_close",
        "read_file",
        "search_files",
        "write_file",
        "run_command",
        "calculate",
        "web_search",
        "web_read",
        "reddit_search",
        "reddit_read",
        "spotify_play",
        "spotify_pause",
        "spotify_resume",
        "spotify_seek",
        "spotify_next",
        "spotify_previous",
        "spotify_set_volume",
        "spotify_change_volume",
        "spotify_shuffle",
        "spotify_repeat",
        "spotify_queue",
        "spotify_like",
        "spotify_playlists",
        "spotify_now_playing",
        "workspace_list",
        "workspace_read",
        "workspace_write",
        "workspace_delete",
        "artifact_create",
        "artifact_update",
        "artifact_list",
        "artifact_delete",
    ]
    folder = Path(args.folder).expanduser().resolve() if args.folder else Path.cwd().resolve()
    read_only = bool(getattr(args, "read_only", False))
    if not read_only:
        tool_names.extend(["redact_xlsx", "redact_docx", "edit_document", "create_document"])
    if not read_only and gate.pdf_available():
        tool_names.append("redact_pdf")
    if read_only or not gate.preview_browser(folder):
        tool_names = [name for name in tool_names if not name.startswith("preview_")]
    if read_only:
        readable = {
            "use_tools",
            "todo_write",
            "read_guide",
            "list_files",
            "read_file",
            "search_files",
            "calculate",
            "web_search",
            "web_read",
            "reddit_search",
            "reddit_read",
            "workspace_list",
            "workspace_read",
            "artifact_list",
            "spotify_playlists",
            "spotify_now_playing",
        }
        tool_names = [name for name in tool_names if name in readable]
    classes = config.load().boundaries.classes
    denied = frozenset(name for name, value in classes.items() if value == "deny")
    tool_names = coding.available_tools(tool_names, denied)
    args.tools_answer = {"tools": tool_names, "count": len(tool_names)}
    for name in tool_names:
        print(name)
    return 0


def cmd_wake(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Check server-side wake-word availability or download/verify local Silero VAD."""
    env = ctx or CliContext()
    saved = creds_mod.load(state_dir=env.state_dir)
    if saved is None:
        args.wake_answer = {"available": False}
        print(cliout.check("not signed in", "run `jarvis login`", ok=False))
        return 1
    session = TokenSession(saved, state_dir=env.state_dir, transport=env.transport)
    action = getattr(args, "wake_action", "status")
    try:
        info = fetch_wake_info(session)
        if action == "test":
            vad_path = ensure_vad_model(session)
            args.wake_answer = {**info, "vad_path": str(vad_path), "vad_verified": True}
            print(cliout.check(f"Silero VAD verified at {vad_path}", ok=True))
            return 0
    except VoiceClientError as exc:
        args.wake_answer = {"available": False, "error": str(exc)}
        print(cliout.check(str(exc), ok=False))
        return 1
    args.wake_answer = info
    if info.get("available"):
        raw = info.get("phrases")
        phrases = ", ".join(map(str, raw)) if isinstance(raw, list) and raw else "hey jarvis"
        print(cliout.check(f"server-side wake available ({phrases})", ok=True))
    else:
        print(cliout.note("Server-side wake-word listening is not enabled on this server."))
    return 0


def cmd_listen(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Run a headless VAD-gated wake-listen + speech conversation loop in the terminal."""
    env = ctx or CliContext()
    folder = Path(args.folder).expanduser().resolve() if args.folder else Path.cwd().resolve()
    yolo = bool(getattr(args, "yolo", False) or getattr(args, "yolofr", False))
    no_speak = bool(getattr(args, "no_speak", False))
    io = TrustPrompt(
        prompt=env.prompt,
        stream=sys.stderr,
        state_dir=env.state_dir,
        yolofr=bool(getattr(args, "yolofr", False)),
    )
    if not ensure_folder_trusted(folder, yolo=yolo, io=io):
        return 2
    try:
        runtime = build_tester_runtime(
            folder,
            yolo=yolo,
            options=RuntimeOptions(
                yolofr=bool(getattr(args, "yolofr", False)),
                read_only=bool(getattr(args, "read_only", False)),
                state_dir=env.state_dir,
                prompt=env.prompt,
                transport=env.transport,
            ),
        )
    except (TesterNotSignedInError, GatewayError) as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2

    def _on_final(spoken: str) -> None:
        print(f"\nYou: {spoken}", flush=True)
        try:
            reply = runtime.agent.handle(spoken, Hooks())
        except GatewayError as exc:
            print(f"jarvis: {exc}", file=sys.stderr)
            return
        print(f"Jarvis: {reply}", flush=True)
        if not no_speak and reply.strip():
            try:
                speak_text(runtime.session, reply)
            except VoiceClientError as exc:
                print(f"jarvis: {exc}", file=sys.stderr)

    client = WakeClient(
        runtime.session,
        WakeCallbacks(
            on_wake=lambda phrase: print(f"[wake: {phrase}] Listening…", flush=True),
            on_final=_on_final,
            on_error=lambda err: print(f"jarvis: {err}", file=sys.stderr),
        ),
    )
    try:
        client.start()
    except VoiceClientError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 1
    print(WAKE_DISCLOSURE, flush=True)
    print("Press Ctrl+C to stop listening.", flush=True)
    try:
        while client.running:
            time.sleep(0.25)
    except KeyboardInterrupt:
        pass
    finally:
        client.stop()
    return 0


def cmd_acp(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Run the gateway-backed ACP JSON-RPC stdio server."""
    env = ctx or CliContext()
    from jarvis.client.acp import GatewayAcpServer  # ruff: ignore[import-outside-top-level] - ACP loads terminal rendering

    server = GatewayAcpServer(
        state_dir=env.state_dir,
        config_file=env.config_file,
        effort=args.effort,
        transport=env.transport,
        yolo=bool(getattr(args, "yolo", False)),
        read_only=bool(getattr(args, "read_only", False)),
    )
    return server.serve_forever()


def cmd_memory(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Manage local long-term memories (`jarvis memory ...`)."""
    del ctx
    code = memory_cli.command(args)
    args.memory_answer = memory_cli.agent_fields(args)
    return code


def cmd_archive(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Export local user sessions, history, and audit log into a ZIP archive."""
    del ctx
    dest = Path(args.output).expanduser().resolve()
    if dest.exists():
        print(cliout.check(f"{dest} already exists; refusing to overwrite", ok=False))
        return 1
    sources = [
        paths.audit_file(),
        paths.chat_conversation_file(),
        paths.tui_history_file(),
    ]
    sessions_dir = paths.tui_sessions_dir()
    if sessions_dir.is_dir():
        sources.extend(sorted(sessions_dir.glob("*.json")))
    included: list[str] = []
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "x", compression=zipfile.ZIP_DEFLATED) as zf:
        for src in sources:
            if src.is_file():
                arcname = src.relative_to(paths.state_dir()).as_posix()
                zf.write(src, arcname=arcname)
                included.append(arcname)
    args.archive_answer = {"path": str(dest), "files": included}
    print(cliout.check(f"archived {len(included)} file(s) to {dest}", ok=True))
    return 0


def _erase_sessions(removed: list[str]) -> None:
    sessions = paths.tui_sessions_dir()
    with creds_mod.locked(sessions.with_suffix(".lock")):
        if sessions.is_dir():
            shutil.rmtree(sessions)
            removed.append(str(sessions))


def cmd_forget(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Erase local sessions, history, audit log, and conversation state (keeps sign-in)."""
    del ctx
    if not getattr(args, "everything", False):
        print(cliout.check("pass --everything to erase local sessions and history", ok=False))
        return 2
    removed: list[str] = []
    for path in (paths.audit_file(), paths.chat_conversation_file(), paths.tui_history_file()):
        if path.is_file():
            path.unlink()
            removed.append(str(path))
    _erase_sessions(removed)
    args.forget_answer = {"removed": removed}
    print(cliout.check(f"cleared {len(removed)} local item(s)", ok=True))
    return 0


def cmd_doctor(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Run cross-platform health checks for the `jarvis` user CLI."""
    env = ctx or CliContext()
    checks: list[dict[str, object]] = []

    def _add(what: str, *, ok: bool, fix: str = "") -> None:
        checks.append({"what": what, "status": "ok" if ok else "fail", "fix": fix})

    cfg = config.load(env.config_file)
    server_url, _ = effective_server(cfg)
    _add(
        f"backend server ({server_url or 'unset'})",
        ok=bool(server_url),
        fix="run `jarvis server <HTTPS URL>`",
    )
    saved = creds_mod.load(state_dir=env.state_dir)
    _add("signed in", ok=saved is not None, fix="run `jarvis login`")
    if saved is not None:
        probed = GatewayModel(
            TokenSession(saved, state_dir=env.state_dir, transport=env.transport)
        ).probe()
        _add(
            f"gateway reachable ({saved.server})",
            ok=probed.reachable,
            fix=probed.issue or "check server",
        )
    _add(
        f"Silero VAD cache ({paths.vad_cache_file()})",
        ok=paths.vad_cache_file().is_file(),
        fix="run `jarvis wake test` to download public Silero VAD",
    )
    args.doctor_answer = {"checks": checks}
    failed = 0
    for item in checks:
        ok = item["status"] == "ok"
        if not ok:
            failed += 1
        print(cliout.check(str(item["what"]), str(item["fix"]), ok=ok))
    return 0 if failed == 0 else 1


def cmd_update(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Install the same site release that interactive chat checks in the background."""
    if not gate.managed_cli():
        message = "For automatic updates, install Jarvis from CLI & ACP on Jarvis Web."
        args.update_answer = {"updated": False, "instruction": message}
        print(cliout.note(message))
        return 0
    try:
        update = remote_client.check_cli_update(
            lambda _: None, transport=ctx.transport if ctx else None
        )
    except GatewayError as exc:
        args.update_answer = {"error": str(exc), "updated": False}
        print(cliout.check(str(exc), ok=False), file=sys.stderr)
        return 1
    if update and not gate.install_cli_update(update, Path.cwd()):
        message = "Update failed. Close other Jarvis sessions and try again."
        args.update_answer = {"error": message, "updated": False}
        print(cliout.check(message, ok=False), file=sys.stderr)
        return 1
    build = update.build if update else build_info.BUILD_NUMBER
    args.update_answer = {"updated": bool(update), "build": build}
    print(f"Updated Jarvis to b{build}." if update else f"Jarvis b{build} is up to date.")
    return 0


def cmd_uninstall(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Show uninstall instructions and optionally remove local sign-in and cached state."""
    env = ctx or CliContext()
    purged: list[str] = []
    if args.purge_state and not args.yes:
        print(
            cliout.check("pass --yes with --purge-state to remove saved sessions", ok=False),
            file=sys.stderr,
        )
        return 2
    if args.yes and creds_mod.clear(state_dir=env.state_dir):
        purged.append("credentials")
    if args.purge_state:
        _erase_sessions(purged)
        folder = paths.vad_cache_file().parent
        if folder.is_dir():
            shutil.rmtree(folder)
            purged.append(str(folder))
    args.uninstall_answer = {"instruction": "uv tool uninstall jarvis", "purged": purged}
    for item in purged:
        print(cliout.check(f"removed {item}", ok=True))
    print(cliout.note("Remove the CLI with: uv tool uninstall jarvis"))
    return 0


def _editor_options(args: argparse.Namespace) -> str:
    if args.resume_id is not None or args.continue_last or args.folder is not None:
        return "the editor selects the ACP session and project folder"
    if args.listen or args.no_voice:
        return "voice options do not apply to ACP"
    if args.read_only and args.yolo:
        return "choose either --read-only or --yolo"
    return ""


def _invalid_options(args: argparse.Namespace) -> str:
    if args.yolofr and (args.read_only or args.yolo or args.command not in {None, "listen"}):
        return "use --yolofr alone for a local CLI session, listen or -p"
    if args.print_prompt is not None and args.command:
        return "use -p on its own, without a subcommand"
    if args.command == "acp":
        return _editor_options(args)
    if args.no_voice and (args.listen or args.command == "listen"):
        return "listening requires voice input. Remove --no-voice to listen."
    if args.folder and not Path(args.folder).expanduser().is_dir():
        return f"not a project folder: {args.folder}"
    return (
        "choose either --resume or --continue"
        if args.resume_id is not None and args.continue_last
        else ""
    )


def dispatch(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    ctx: CliContext | None = None,
) -> int:
    """Dispatch parsed `jarvis` CLI arguments to the matching handler."""
    if error := _invalid_options(args):
        print(f"jarvis: {error}", file=sys.stderr)
        return 2
    if args.command == "help":
        parser.print_help()
        return 0
    if args.command is None:
        piped = sys.stdin is not None and not sys.stdin.isatty()
        if args.print_prompt is not None or (
            piped and args.resume_id is None and not args.continue_last and not args.listen
        ):
            return cmd_print(args, ctx=ctx)
        folder = Path(args.folder).expanduser().resolve() if args.folder else None
        env = ctx or CliContext()
        from jarvis.tui.app import TuiOptions, run_tui  # ruff: ignore[import-outside-top-level] - only interactive commands need the editor

        return run_tui(
            TuiOptions(
                folder=folder,
                yolo=bool(args.yolo),
                yolofr=bool(args.yolofr),
                read_only=bool(args.read_only),
                effort=args.effort,
                continue_last=bool(args.continue_last),
                resume_id=args.resume_id,
                listen=bool(args.listen),
                no_voice=bool(args.no_voice),
                state_dir=env.state_dir,
                transport=env.transport,
            )
        )

    handlers = {
        "login": cmd_login,
        "logout": cmd_logout,
        "server": cmd_server,
        "usage": cmd_usage,
        "status": cmd_status,
        "spotify": cmd_spotify,
        "listen": cmd_listen,
        "wake": cmd_wake,
        "trust": cmd_trust,
        "model": cmd_model,
        "tools": cmd_tools,
        "acp": cmd_acp,
        "memory": cmd_memory,
        "archive": cmd_archive,
        "forget": cmd_forget,
        "doctor": cmd_doctor,
        "update": cmd_update,
        "uninstall": cmd_uninstall,
    }
    handler = handlers.get(args.command)
    if handler is None:
        parser.print_help()
        return 2
    return handler(args, ctx=ctx)
