"""Entry point for the cross-platform `jarvis` user CLI (ADR 0062)."""

from __future__ import annotations

import io
import sys
from typing import TYPE_CHECKING

from jarvis import cliout, config, paths
from jarvis.cli.parser import REMOVED_CHAT_TIP, build_parser

if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence

    from jarvis.client.cli import CliContext

_AGENT_REFUSED: frozenset[str | None] = frozenset({None, "login", "listen", "acp"})


def _agent_payload(command: str, args: object) -> dict[str, object]:
    for attr in (
        f"{command}_answer",
        "print_answer",
        "status_answer",
        "server_answer",
        "spotify_answer",
        "usage_answer",
        "logout_answer",
        "trust_answer",
        "model_answer",
        "tools_answer",
        "wake_answer",
        "memory_answer",
        "archive_answer",
        "forget_answer",
        "doctor_answer",
        "update_answer",
        "uninstall_answer",
    ):
        value = getattr(args, attr, None)
        if isinstance(value, dict):
            return value
    return {}


def dispatch(
    args: argparse.Namespace, parser: argparse.ArgumentParser, *, ctx: CliContext | None = None
) -> int:
    """Parser-only actions can finish before loading the agent and its tools."""
    from jarvis.cli.commands import dispatch as run_command  # ruff: ignore[import-outside-top-level] - keep help and version lightweight

    return run_command(args, parser, ctx=ctx)


def _run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    try:
        return dispatch(args, parser)
    except (config.ConfigError, OSError) as exc:
        print(cliout.check(str(exc), ok=False, stream=sys.stderr), file=sys.stderr)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Run the cross-platform `jarvis` user CLI; returns process exit code."""
    paths.select_app(paths.USER_APP)
    raw = list(sys.argv[1:] if argv is None else argv)

    # Helpful migration tip for users typing the removed `jarvis chat` or `jarvis ask`.
    first = next((arg for arg in raw if arg != "--agent"), None)
    agent_mode = cliout.agent_mode(asked="--agent" in raw)
    if not agent_mode and first in {"chat", "ask"}:
        print(REMOVED_CHAT_TIP, file=sys.stderr)
        return 2

    parser = build_parser()
    # Allow `--agent` either before or after the subcommand for ergonomic scripting.
    cleaned = [arg for arg in raw if arg != "--agent"]

    if agent_mode:
        out_p, err_p = io.StringIO(), io.StringIO()
        try:
            with cliout.captured(out_p, err_p):
                args = parser.parse_args(cleaned)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 2
            payload: dict[str, object] = {
                "command": cleaned[0] if cleaned else "jarvis",
                "ok": code == 0,
                "exit": code,
            }
            if out_p.getvalue().strip():
                payload["output"] = out_p.getvalue().strip()
            if err_p.getvalue().strip():
                payload["error"] = err_p.getvalue().strip()
            cliout.emit(payload)
            return code
    else:
        args = parser.parse_args(cleaned)

    if (
        agent_mode
        and args.command in _AGENT_REFUSED
        and (args.command or args.print_prompt is None)
    ):
        name = args.command or "jarvis"
        cliout.emit(
            {
                "command": name,
                "ok": False,
                "exit": 2,
                "error": f"`{name}` is interactive and does not support --agent.",
            }
        )
        return 2

    if not agent_mode:
        return _run(args, parser)

    out, err = io.StringIO(), io.StringIO()
    with cliout.captured(out, err):
        code = _run(args, parser)
    cmd_name = args.command or ("print" if args.print_prompt is not None else "jarvis")
    payload = _agent_payload(cmd_name, args)
    if not payload and out.getvalue().strip():
        payload = {"output": out.getvalue().strip()}
    if diagnostic := err.getvalue().strip():
        payload.setdefault("error" if code else "warning", diagnostic)
    cliout.emit({"command": cmd_name, "ok": code == 0, "exit": code, **payload})
    return code


__all__ = ["build_parser", "main"]
