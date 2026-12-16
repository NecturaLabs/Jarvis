"""Manage gateway sign-in, servers, Spotify, folder trust and usage."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, TextIO

from jarvis import cliout, config
from jarvis.client import build_info, trust
from jarvis.client import creds as creds_mod
from jarvis.client.client import (
    GatewayError,
    TokenSession,
    Transport,
    format_usage_lines,
    get_usage,
    logout_device,
    poll_device_token,
    start_device_login,
)
from jarvis.client.gate import terminal_text
from jarvis.client.spotify import GatewaySpotifyClient

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable
    from pathlib import Path


@dataclass(frozen=True, slots=True)
class CliContext:
    """Optional test hooks for user CLI commands."""

    state_dir: Path | None = None
    config_file: Path | None = None
    prompt: Callable[[str], str] = input
    stream: TextIO | None = None
    transport: Transport | None = None
    sleep: Callable[[float], None] | None = None


def effective_server(cfg: config.Config | None = None) -> tuple[str, str]:
    """Return `(url, source)` where `source` is `'config'`, `'default'`, or `'none'`."""
    active = cfg if cfg is not None else config.load()
    if active.client.server_url:
        return active.client.server_url, "config"
    if build_info.DEFAULT_SERVER_URL:
        return build_info.DEFAULT_SERVER_URL, "default"
    return "", "none"


def cmd_server(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Inspect, set, or reset the backend server URL stored in user config."""
    env = ctx or CliContext()
    cfg = config.load(env.config_file)
    reset = bool(getattr(args, "reset", False))
    url_arg = getattr(args, "url", None)

    if reset and url_arg:
        print(cliout.check("pass either a server URL or --reset, not both", ok=False))
        return 2

    if reset:
        updated = cfg.model_copy(
            update={"client": cfg.client.model_copy(update={"server_url": ""})}
        )
        config.save(updated, env.config_file, base=cfg)
        url, source = effective_server(updated)
        args.server_answer = {
            "server": url or None,
            "source": source,
            "configured": None,
            "default": build_info.DEFAULT_SERVER_URL or None,
        }
        if url:
            print(cliout.check(f"server reset to built-in default ({url})", ok=True))
        else:
            print(cliout.note("Cleared custom server URL (no built-in default in this build)."))
        return 0

    if url_arg:
        try:
            normalized = creds_mod.normalize_server_url(str(url_arg))
        except ValueError as exc:
            print(cliout.check(str(exc), ok=False))
            return 2
        updated = cfg.model_copy(
            update={"client": cfg.client.model_copy(update={"server_url": normalized})}
        )
        config.save(updated, env.config_file, base=cfg)
        args.server_answer = {
            "server": normalized,
            "source": "config",
            "configured": normalized,
            "default": build_info.DEFAULT_SERVER_URL or None,
        }
        print(cliout.check(f"server set to {normalized}", ok=True))
        return 0

    url, source = effective_server(cfg)
    args.server_answer = {
        "server": url or None,
        "source": source,
        "configured": cfg.client.server_url or None,
        "default": build_info.DEFAULT_SERVER_URL or None,
    }
    if not url:
        print(
            cliout.note("No backend server configured. Set one with `jarvis server <HTTPS URL>`.")
        )
        return 0
    label = "custom config" if source == "config" else "built-in default"
    print(f"{url} ({label})")
    return 0


def _saved_login(env: CliContext, server: str) -> creds_mod.Credentials | None:
    try:
        return creds_mod.read_saved(env.state_dir)
    except ValueError as exc:
        msg = f"Saved sign-in is invalid. To replace it, run jarvis login --server {server}"
        raise ValueError(msg) from exc


def _verified_login(env: CliContext, saved: creds_mod.Credentials) -> bool:
    try:
        get_usage(
            TokenSession(saved, state_dir=env.state_dir, transport=env.transport, persisted=True)
        )
    except GatewayError as exc:
        if exc.code in {"invalid_grant", "invalid_token"} and exc.status in {400, 401}:
            return False
        raise
    return True


def cmd_login(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Sign this computer in to the Jarvis gateway using RFC 8628 device grant."""
    env = ctx or CliContext()
    out = sys.stdout if env.stream is None else env.stream
    err = sys.stderr
    cfg = config.load(env.config_file)
    default_url, _ = effective_server(cfg)
    raw_server = getattr(args, "server", None) or default_url
    if not raw_server:
        try:
            raw_server = env.prompt("Jarvis server HTTPS URL: ").strip()
        except EOFError, KeyboardInterrupt:
            raw_server = ""
    if not raw_server:
        print("jarvis: pass --server <HTTPS URL> or run `jarvis server <HTTPS URL>`.", file=err)
        return 2
    try:
        server = creds_mod.normalize_server_url(raw_server)
        previous = _saved_login(env, server) if getattr(args, "if_needed", False) else None
        return _sign_in(
            env,
            server,
            previous,
            out,
            require_empty=previous is None and getattr(args, "if_needed", False),
        )
    except (OSError, ValueError, GatewayError) as exc:
        print(f"jarvis: {exc}", file=err)
        return 1


def _sign_in(
    env: CliContext,
    server: str,
    previous: creds_mod.Credentials | None,
    out: TextIO,
    *,
    require_empty: bool,
) -> int:
    err = sys.stderr
    if previous:
        if previous.server != server:
            print("Already signed in elsewhere. Run jarvis logout to switch.", file=err)
            return 2
        if _verified_login(env, previous):
            print("Already signed in.", file=out)
            return 0
    started = start_device_login(server, transport=env.transport)
    print(f"Open: {started.verification_uri_complete or started.verification_uri}", file=out)
    print(f"Code: {started.user_code}", file=out)
    print("Check that the code matches and press Allow in your browser.", file=out)
    out.flush()

    try:
        if env.sleep is not None:
            saved = poll_device_token(server, started, sleep=env.sleep, transport=env.transport)
        else:
            saved = poll_device_token(server, started, transport=env.transport)
    except GatewayError as exc:
        print(f"jarvis: {exc}", file=err)
        return 1
    except KeyboardInterrupt:
        print("jarvis: sign-in cancelled.", file=err)
        return 130

    creds_mod.save(saved, state_dir=env.state_dir, previous=previous, require_empty=require_empty)
    print(f"Signed in to {server}.", file=out)
    return 0


def cmd_logout(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Revoke this computer on the gateway and clear saved local tokens."""
    env = ctx or CliContext()
    saved = creds_mod.load(state_dir=env.state_dir)
    if saved is None:
        args.logout_answer = {"signed_out": False, "server": None, "revoked": False}
        print(cliout.note("Not signed in."))
        return 0
    revoked = logout_device(saved, transport=env.transport)
    creds_mod.clear(state_dir=env.state_dir)
    args.logout_answer = {"signed_out": True, "server": saved.server, "revoked": revoked}
    if revoked:
        print(cliout.check(f"signed out of {saved.server}", ok=True))
    else:
        print(
            cliout.note(
                f"Cleared local sign-in for {saved.server} (could not reach server to revoke)."
            )
        )
    return 0


def cmd_spotify(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Inspect, connect, or disconnect Spotify via the Jarvis gateway (shared with Jarvis Web)."""
    env = ctx or CliContext()
    out = sys.stdout if env.stream is None else env.stream
    saved = creds_mod.load(state_dir=env.state_dir)
    if saved is None:
        args.spotify_answer = {"configured": False, "linked": False}
        print(cliout.check("not signed in", "run `jarvis login`", ok=False))
        return 1
    session = TokenSession(saved, state_dir=env.state_dir, transport=env.transport)
    spotify = GatewaySpotifyClient(session)
    action = getattr(args, "spotify_action", None) or "status"

    try:
        return _spotify_action(spotify, action, args, out)
    except GatewayError as exc:
        args.spotify_answer = {"error": str(exc)}
        print(cliout.check(str(exc), ok=False))
        return 1


def _spotify_action(
    spotify: GatewaySpotifyClient, action: str, args: argparse.Namespace, out: TextIO
) -> int:
    if action == "status":
        status = spotify.status()
        args.spotify_answer = {"configured": status.configured, "linked": status.linked}
        if not status.configured:
            print(cliout.note("Spotify is not configured on this server."))
        elif status.linked:
            print(cliout.check("Spotify connected (shared with Jarvis Web)", ok=True))
        else:
            print(cliout.check("Spotify not connected", "run `jarvis spotify login`", ok=False))
        return 0
    if action == "login":
        url, expires_in = spotify.connect()
        args.spotify_answer = {"url": url, "expires_in": expires_in}
        print(f"Open this link to connect Spotify (valid for {expires_in // 60} min):", file=out)
        print(f"  {url}", file=out)
        return 0
    if action == "logout":
        spotify.disconnect()
        args.spotify_answer = {"disconnected": True, "linked": False}
        print(cliout.check("Spotify disconnected", ok=True))
        return 0
    print(cliout.check(f"unknown spotify action: {action}", ok=False))
    return 2


def cmd_trust(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """List trusted folders, or remove one with `--remove <folder>`."""
    env = ctx or CliContext()
    remove = getattr(args, "remove", None)
    removed = bool(remove) and trust.untrust(remove, state_dir=env.state_dir)
    folders = [trust.display_folder(path) for path in trust.trusted_paths(state_dir=env.state_dir)]
    normalized = trust.display_folder(trust.normalize_folder(remove)) if remove else None
    args.trust_answer = {"folders": folders, "removed": normalized if removed else None}
    if normalized is not None:
        if removed:
            print(cliout.check(f"removed {terminal_text(normalized)}", ok=True))
            return 0
        print(cliout.check(f"{terminal_text(normalized)} was not in the trusted list", ok=False))
        return 1
    if not folders:
        print(cliout.note("No trusted folders yet."))
        return 0
    for folder in folders:
        print(terminal_text(folder))
    return 0


def cmd_usage(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Show the signed-in account's tier, token usage, transfer usage, and local reset times."""
    env = ctx or CliContext()
    saved = creds_mod.load(state_dir=env.state_dir)
    if saved is None:
        args.usage_answer = {}
        print(cliout.check("not signed in", "run `jarvis login`", ok=False))
        return 1
    session = TokenSession(saved, state_dir=env.state_dir, transport=env.transport)
    try:
        data = get_usage(session)
    except GatewayError as exc:
        args.usage_answer = {}
        print(cliout.check(str(exc), ok=False))
        return 1
    args.usage_answer = {"server": saved.server, **data}
    for line in format_usage_lines(data, time_format=config.load(env.config_file).chat.time_format):
        print(line)
    return 0
