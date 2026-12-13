"""CLI commands for tester mode: `login`, `logout`, `trust`, `usage` (ADR 0061)."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, TextIO

from jarvis import cliout
from jarvis.redact import redact
from jarvis.tester import build_info, trust
from jarvis.tester import creds as creds_mod
from jarvis.tester.client import (
    GatewayError,
    TokenSession,
    Transport,
    format_usage_lines,
    get_usage,
    logout_device,
    poll_device_token,
    start_device_login,
)
from jarvis.tester.gate import terminal_text

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable
    from pathlib import Path


@dataclass(frozen=True, slots=True)
class CliContext:
    """Optional test hooks for tester CLI commands."""

    state_dir: Path | None = None
    prompt: Callable[[str], str] = input
    stream: TextIO | None = None
    transport: Transport | None = None
    sleep: Callable[[float], None] | None = None


def cmd_login(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """Sign this computer in to a Jarvis web chat gateway using RFC 8628 device grant."""
    env = ctx or CliContext()
    out = sys.stdout if env.stream is None else env.stream
    err = sys.stderr
    raw_server = getattr(args, "server", None) or build_info.DEFAULT_SERVER_URL
    if not raw_server:
        try:
            raw_server = env.prompt("Jarvis server HTTPS URL: ").strip()
        except EOFError, KeyboardInterrupt:
            return 2
    if not raw_server:
        print("jarvis: pass --server <HTTPS URL> to sign in.", file=err)
        return 2
    try:
        server = creds_mod.normalize_server_url(raw_server)
        started = start_device_login(server, transport=env.transport)
    except (ValueError, GatewayError) as exc:
        print(f"jarvis: {exc}", file=err)
        return 1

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

    creds_mod.save(saved, state_dir=env.state_dir)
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


def cmd_trust(args: argparse.Namespace, *, ctx: CliContext | None = None) -> int:
    """List trusted folders, or remove one with `--remove <folder>`."""
    env = ctx or CliContext()
    remove = getattr(args, "remove", None)
    if remove:
        normalized = redact(trust.normalize_folder(remove))
        removed = trust.untrust(remove, state_dir=env.state_dir)
        folders = [redact(path) for path in trust.list_trusted(state_dir=env.state_dir)]
        args.trust_answer = {"folders": folders, "removed": normalized if removed else None}
        if removed:
            print(cliout.check(f"removed {terminal_text(normalized)}", ok=True))
            return 0
        print(cliout.check(f"{terminal_text(normalized)} was not in the trusted list", ok=False))
        return 1
    folders = [redact(path) for path in trust.list_trusted(state_dir=env.state_dir)]
    args.trust_answer = {"folders": folders, "removed": None}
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
    for line in format_usage_lines(data):
        print(line)
    return 0
