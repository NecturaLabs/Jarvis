"""Standalone CLI entry point for the tester wheel (`jarvis = jarvis.tester.dispatch:main`).

Ships only the tester commands (ADR 0061) with zero imports of owner-only modules (voice,
audio, Spotify, desktop/Hyprland, webchat server, systemd units). Runs natively on Linux,
macOS, and Windows.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import traceback
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

from jarvis import __version__, cliout, paths
from jarvis.longterm import cli as memory_cli
from jarvis.tester import build_info, trust
from jarvis.tester import creds as creds_mod
from jarvis.tester.chat_cli import run_tester_chat
from jarvis.tester.cli import cmd_login, cmd_logout, cmd_trust, cmd_usage
from jarvis.tester.client import GatewayModel, TokenSession
from jarvis.tester.runtime import run_tester_ask

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

AGENT_FLAGS: Final = frozenset({"--agent", "--agent-format"})
INTERACTIVE: Final = frozenset({"ask", "chat", "forget", "login"})

TESTER_COMMAND_GROUPS: Final[tuple[tuple[str, tuple[tuple[str, str], ...]], ...]] = (
    (
        "Everyday",
        (
            ("chat", "open the chat window"),
            ("ask", "send one typed request and print the answer"),
            ("login", "sign this computer in to a Jarvis web chat gateway"),
            ("logout", "sign this computer out and revoke its gateway token"),
            ("trust", "list trusted folders, or forget one with --remove"),
            ("usage", "show tier, five-hour and weekly token and transfer usage"),
            ("status", "show sign-in state and whether the gateway model is reachable"),
            ("model", "show the remote model served by the gateway"),
            ("tools", "list the tools available in tester mode"),
        ),
    ),
    (
        "Data & maintenance",
        (
            ("memory", "list, search, correct or forget what long-term memory keeps"),
            ("forget", "delete local tester logs, chats, memory and notes"),
            ("archive", "export saved local chats and audit log to a private ZIP"),
            ("doctor", "check local setup and gateway connectivity without generating tokens"),
            ("update", "show how to update the tester CLI"),
            ("uninstall", "show how to uninstall the tester CLI"),
            ("help", "show this list"),
        ),
    ),
)
TESTER_COMMAND_NAMES: Final = frozenset(
    name for _group, items in TESTER_COMMAND_GROUPS for name, _summary in items
)
_TESTER_TOOLS: Final[tuple[tuple[str, str], ...]] = (
    ("list_files", "List files and folders inside the trusted project folder"),
    ("read_file", "Read a text file inside the trusted project folder"),
    ("search_files", "Search text files inside the trusted project folder"),
    ("write_file", "Write a text file inside the trusted project folder"),
    ("run_command", "Run a shell command after y/a/n confirmation (or --yolo)"),
    ("web_read", "Read the main text of a public web page"),
    ("workspace_list", "List files in your own remote Jarvis workspace"),
    ("workspace_read", "Read a file from your own remote Jarvis workspace"),
    ("workspace_write", "Create or update a file in your own remote Jarvis workspace"),
    ("workspace_delete", "Delete a file from your own remote Jarvis workspace"),
    ("artifact_create", "Create a saved workspace artifact under artifacts/"),
    ("artifact_update", "Update an existing workspace artifact"),
    ("artifact_list", "List saved workspace artifacts"),
    ("artifact_delete", "Delete a saved workspace artifact"),
)


def _commands_help() -> str:
    lines = ["commands:"]
    for group, items in TESTER_COMMAND_GROUPS:
        lines.append(f"  {group}")
        lines.extend(f"    {name:15} {summary}" for name, summary in items)
        lines.append("")
    lines.extend(
        (
            "Run `jarvis <command> --help` for a command's options.",
            "Running `jarvis` alone opens the chat.",
        )
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser containing only tester-build commands."""
    parser = argparse.ArgumentParser(
        prog="jarvis",
        usage="jarvis [<command> [options]]",
        description="Jarvis tester CLI: local tools with your owner's remote model gateway.",
        epilog=_commands_help(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        color=False,
    )
    parser.add_argument("--version", action="version", version=f"jarvis {__version__} (tester)")
    yolo_help = "skip folder trust and shell command prompts (prints warning and logs)"
    parser.add_argument("--yolo", action="store_true", help=yolo_help)
    sub = parser.add_subparsers(dest="command", metavar="<command>", help=argparse.SUPPRESS)
    made = {
        name: sub.add_parser(name, help=summary, description=summary, color=False)
        for _group, items in TESTER_COMMAND_GROUPS
        for name, summary in items
    }
    for each in (parser, *made.values()):
        each.add_argument(
            "--agent",
            "--agent-format",
            dest="agent",
            action="store_true",
            default=argparse.SUPPRESS,
            help=f"answer in one line of JSON (or set {cliout.AGENT_ENV}=1)",
        )
    made["ask"].add_argument("text", nargs="+", metavar="words", help="the request to send")
    for name in ("ask", "chat"):
        made[name].add_argument(
            "--yolo", action="store_true", default=argparse.SUPPRESS, help=yolo_help
        )
    made["login"].add_argument("--server", metavar="URL", default=None, help="gateway HTTPS URL")
    made["trust"].add_argument("--remove", metavar="FOLDER", default=None, help="forget a folder")
    made["status"].add_argument("--json", action="store_true", help="print JSON status")
    made["archive"].add_argument("destination", type=Path, metavar="ZIP", help="new ZIP to write")
    made["forget"].add_argument(
        "--everything", action="store_true", required=True, help="delete local tester data"
    )
    made["uninstall"].add_argument("--yes", action="store_true", help="clear local tester data")
    memory_cli.add_arguments(made["memory"])
    return parser


def _cmd_help(_args: argparse.Namespace) -> int:
    build_parser().print_help()
    return 0


def _cmd_ask(args: argparse.Namespace) -> int:
    return run_tester_ask(" ".join(args.text), yolo=bool(getattr(args, "yolo", False)))


def _cmd_chat(args: argparse.Namespace) -> int:
    return run_tester_chat(yolo=bool(getattr(args, "yolo", False)))


def _cmd_status(args: argparse.Namespace) -> int:
    saved = creds_mod.load()
    payload: dict[str, object] = {
        "tester_build": build_info.TESTER_BUILD,
        "signed_in": saved is not None,
        "server": saved.server if saved else build_info.DEFAULT_SERVER_URL or None,
        "trusted_folders": len(trust.trusted_paths()),
        "model": None,
        "reachable": False,
    }
    if saved is not None:
        probed = GatewayModel(TokenSession(saved)).probe()
        payload["reachable"] = probed.reachable
        payload["model"] = probed.name
        payload["state"] = probed.state
    args.status_answer = payload
    if getattr(args, "json", False):
        print(json.dumps(payload))
        return 0
    if saved is None:
        print(cliout.note("Not signed in. Run `jarvis login`."))
        return 0
    status_word = "reachable" if payload["reachable"] else "unreachable"
    print(cliout.check(f"gateway {saved.server} ({status_word})", ok=bool(payload["reachable"])))
    if payload["model"]:
        print(cliout.note(f"model: {payload['model']}"))
    return 0


def _cmd_model(args: argparse.Namespace) -> int:
    saved = creds_mod.load()
    if saved is None:
        args.model_answer = {"signed_in": False, "model": None}
        print(cliout.check("not signed in", "run `jarvis login`", ok=False))
        return 1
    probed = GatewayModel(TokenSession(saved)).probe()
    args.model_answer = {
        "signed_in": True,
        "server": saved.server,
        "reachable": probed.reachable,
        "model": probed.name,
        "state": probed.state,
        "context": probed.context,
    }
    if not probed.reachable:
        print(cliout.check(f"gateway unreachable: {probed.issue}", ok=False))
        return 1
    print(f"Gateway model: {probed.name or 'unknown'} ({probed.state or 'state unknown'})")
    return 0


def _cmd_tools(args: argparse.Namespace) -> int:
    args.tools_answer = {"tools": [{"name": n, "description": d} for n, d in _TESTER_TOOLS]}
    for name, desc in _TESTER_TOOLS:
        print(f"{name:18} {desc}")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    saved = creds_mod.load()
    checks: list[tuple[bool, str, str]] = [
        (True, f"jarvis {__version__} (tester build)", ""),
        (
            saved is not None,
            f"signed in to {saved.server}" if saved else "not signed in",
            "run `jarvis login`",
        ),
    ]
    if saved is not None:
        probed = GatewayModel(TokenSession(saved)).probe()
        checks.append((probed.reachable, f"gateway {probed.report('remote model')}", ""))
    for ok, what, fix in checks:
        print(cliout.check(what, fix, ok=ok))
    summary = cliout.summary(checks)
    print(summary)
    args.doctor_answer = {
        "checks": [
            {"status": "ok" if ok else "fail", "what": what, "fix": "" if ok else fix}
            for ok, what, fix in checks
        ],
        "summary": summary,
    }
    return 0 if all(ok for ok, _, _ in checks) else 1


def _cmd_archive(args: argparse.Namespace) -> int:
    dest: Path = args.destination
    written = 0
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with (
            os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output,
            zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as zf,
        ):
            for src in (paths.chat_conversation_file(), paths.audit_file()):
                if src.is_file() and not src.is_symlink():
                    zf.write(src, arcname=src.name)
                    written += 1
    except OSError as exc:
        print(cliout.check(str(exc), ok=False))
        return 1
    args.archive_summary = {"path": str(dest), "files": written}
    print(cliout.check(f"wrote {dest} ({written} file(s))", ok=True))
    return 0


def _cmd_forget(_args: argparse.Namespace) -> int:
    state = paths.state_dir()
    removed = 0
    for target in (
        paths.chat_conversation_file(),
        paths.audit_file(),
        paths.memory_file(),
        trust.trust_path(state),
    ):
        if target.exists():
            target.unlink(missing_ok=True)
            removed += 1
    print(cliout.check(f"removed {removed} local file(s)", ok=True))
    return 0


def _cmd_update(_args: argparse.Namespace) -> int:
    print(
        "Update the tester CLI with your platform's one-line installer from the latest "
        "GitHub release (install-tester.sh on Linux/macOS or install-tester.ps1 on Windows)."
    )
    return 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    if getattr(args, "yes", False):
        creds_mod.clear()
        _cmd_forget(args)
        print(cliout.check("cleared local tester data", ok=True))
        print(cliout.note("Remove the installed tool with `uv tool uninstall jarvis-tester`."))
        return 0
    print(cliout.note("Run `jarvis uninstall --yes` to clear local tester data, then:"))
    print("  uv tool uninstall jarvis-tester")
    return 0


COMMANDS: Final[dict[str, Callable[[argparse.Namespace], int]]] = {
    "help": _cmd_help,
    "ask": _cmd_ask,
    "chat": _cmd_chat,
    "login": cmd_login,
    "logout": cmd_logout,
    "trust": cmd_trust,
    "usage": cmd_usage,
    "status": _cmd_status,
    "model": _cmd_model,
    "tools": _cmd_tools,
    "memory": memory_cli.command,
    "forget": _cmd_forget,
    "archive": _cmd_archive,
    "doctor": _cmd_doctor,
    "update": _cmd_update,
    "uninstall": _cmd_uninstall,
}


def _agent_field(attr: str) -> Callable[[argparse.Namespace], dict[str, object]]:
    return lambda args: cast("dict[str, object]", getattr(args, attr, {}))


AGENT_FIELDS: Final[dict[str, Callable[[argparse.Namespace], dict[str, object]]]] = {
    "archive": _agent_field("archive_summary"),
    "doctor": _agent_field("doctor_answer"),
    "logout": _agent_field("logout_answer"),
    "memory": memory_cli.agent_fields,
    "model": _agent_field("model_answer"),
    "status": _agent_field("status_answer"),
    "tools": _agent_field("tools_answer"),
    "trust": _agent_field("trust_answer"),
    "usage": _agent_field("usage_answer"),
}


def _lines(text: str) -> list[str]:
    return [cliout.strip(line) for line in text.splitlines() if line.strip()]


def _agent_main(words: list[str]) -> int:
    out, err = io.StringIO(), io.StringIO()
    args: argparse.Namespace | None = None
    code = 2
    with cliout.captured(out, err):
        try:
            args = build_parser().parse_args(words)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    if args is None:
        command = next((w for w in words if w in COMMANDS), None)
        cliout.emit(
            {
                "command": command,
                "ok": code == 0,
                "exit": code,
                "output": _lines(out.getvalue()),
                "errors": _lines(err.getvalue()),
            }
        )
        return code
    name = args.command or "status"
    if name in INTERACTIVE:
        cliout.emit(
            {
                "command": name,
                "ok": False,
                "exit": 2,
                "errors": [f"{name} is interactive: run it in a terminal, without --agent"],
            }
        )
        return 2
    out2, err2 = io.StringIO(), io.StringIO()
    answer: dict[str, object] = {"command": name}
    with cliout.captured(out2, err2):
        try:
            code = COMMANDS[name](args)
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - structured JSON error
            code = 1
            traceback.print_exc()
    answer |= {"ok": code == 0, "exit": code}
    if name in AGENT_FIELDS and code == 0:
        answer |= AGENT_FIELDS[name](args)
    else:
        answer["output"] = _lines(out2.getvalue())
    if errs := _lines(err2.getvalue()):
        answer["errors"] = errs
    cliout.emit(answer)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    """Run the tester CLI and return its exit code."""
    words = sys.argv[1:] if argv is None else list(argv)
    if cliout.agent_mode(asked=any(w in AGENT_FLAGS for w in words)):
        return _agent_main(words)
    args = build_parser().parse_args(words)
    if args.command is None:
        return _cmd_chat(args)
    return COMMANDS[args.command](args)
