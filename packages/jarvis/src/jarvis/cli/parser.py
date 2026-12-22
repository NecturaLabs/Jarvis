"""Argument parser for the cross-platform `jarvis` user CLI (ADR 0062)."""

from __future__ import annotations

import argparse
from typing import Final

from jarvis import __version__, config
from jarvis.client import build_info
from jarvis.longterm import arguments as memory_arguments

REMOVED_CHAT_TIP: Final = (
    "Tip: just run `jarvis` to open the interactive terminal, "
    'or `jarvis -p "..."` for a one-shot request.'
)


def display_version() -> str:
    """Show the release commit count for packaged clients."""
    return f"b{build_info.BUILD_NUMBER}" if build_info.BUILD_NUMBER else __version__


def build_parser() -> argparse.ArgumentParser:
    """Build the `jarvis` user CLI parser (zero host/owner-only commands)."""
    parser = argparse.ArgumentParser(
        prog="jarvis",
        description="Jarvis cross-platform CLI and inline terminal UI.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {display_version()}")
    parser.add_argument(
        "--agent",
        action="store_true",
        help="Emit one JSON line for agent/script consumers (or set JARVIS_AGENT_FORMAT=1).",
    )
    parser.add_argument(
        "-p",
        "--print",
        dest="print_prompt",
        nargs="?",
        const="",
        default=None,
        metavar="TEXT",
        help="Run a one-shot request (reads piped stdin if TEXT is omitted or combined).",
    )
    parser.add_argument(
        "-c",
        "--continue",
        dest="continue_last",
        action="store_true",
        help="Continue the most recent conversation in this folder.",
    )
    parser.add_argument(
        "-r",
        "--resume",
        dest="resume_id",
        nargs="?",
        const="",
        default=None,
        metavar="ID",
        help="Choose a saved session or resume one by ID or prefix.",
    )
    parser.add_argument(
        "--effort",
        choices=config.EFFORTS,
        default=None,
        help="Thinking effort level for this session.",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Allow review without file changes, commands or service actions.",
    )
    parser.add_argument(
        "--yolo",
        action="store_true",
        help="Skip folder trust and shell command approval prompts for this session.",
    )
    parser.add_argument(
        "--yolofr",
        action="store_true",
        help="Run local commands and edits across the PC without prompts.",
    )
    parser.add_argument(
        "--listen",
        action="store_true",
        help="Start interactive session with VAD-gated wake-word listening enabled.",
    )
    parser.add_argument(
        "--no-voice",
        action="store_true",
        help="Disable microphone input and spoken replies for this session.",
    )
    parser.add_argument(
        "--folder",
        default=None,
        metavar="PATH",
        help="Project folder to operate in (default: current directory).",
    )

    sub = parser.add_subparsers(dest="command")

    login = sub.add_parser("login", help="Sign in to the Jarvis gateway (RFC 8628 device login).")
    login.add_argument(
        "--server",
        default=None,
        help="Override gateway HTTPS URL (default: configured or built-in server).",
    )

    login.add_argument(
        "--if-needed", action="store_true", help="Keep an existing sign-in when installing."
    )

    sub.add_parser("logout", help="Revoke this computer's sign-in and clear local tokens.")

    server = sub.add_parser("server", help="Show, set, or reset the backend server URL.")
    server.add_argument("url", nargs="?", default=None, help="Backend HTTPS URL to save.")
    server.add_argument(
        "--reset", action="store_true", help="Clear custom URL and revert to the built-in default."
    )

    sub.add_parser("usage", help="Show account tier, token usage, transfer usage, and reset times.")

    status = sub.add_parser("status", help="Show sign-in, server, model, and Spotify status.")
    status.add_argument("--json", action="store_true", help="Print status as JSON.")

    spotify = sub.add_parser(
        "spotify", help="Check, connect, or disconnect Spotify (shared with Jarvis Web)."
    )
    spotify.add_argument(
        "spotify_action",
        nargs="?",
        choices=("status", "login", "logout"),
        default="status",
        help="Action: status (default), login, or logout.",
    )

    listen = sub.add_parser(
        "listen", help="Run VAD-gated hands-free wake-word + speech loop in the terminal."
    )
    listen.add_argument(
        "--no-speak", action="store_true", help="Print replies without speaking them aloud."
    )

    wake = sub.add_parser("wake", help="Check server-side wake-word availability or local VAD.")
    wake.add_argument(
        "wake_action",
        nargs="?",
        choices=("status", "test"),
        default="status",
        help="Action: status (default) or test (verify/download Silero VAD).",
    )

    trust_p = sub.add_parser("trust", help="List trusted folders or remove one.")
    trust_p.add_argument(
        "--remove", default=None, metavar="FOLDER", help="Remove a trusted folder."
    )

    sub.add_parser("model", help="Show the served remote model (read-only).")
    sub.add_parser("tools", help="List available local and gateway tools.")

    acp = sub.add_parser("acp", help="Run gateway-backed ACP JSON-RPC stdio server for editors.")
    _editor_options(acp)

    memory_p = sub.add_parser("memory", help="List, search, correct or remove local memories.")
    memory_arguments.add_arguments(memory_p)

    archive = sub.add_parser("archive", help="Export local Jarvis sessions and audit log to a ZIP.")
    archive.add_argument("output", help="Destination ZIP file path.")

    forget = sub.add_parser("forget", help="Erase local sessions, history and the audit log.")
    forget.add_argument(
        "--everything",
        action="store_true",
        help="Clear sessions, history and the audit log. Keep sign-in and memories.",
    )

    sub.add_parser("doctor", help="Check local configuration, gateway sign-in and VAD cache.")
    sub.add_parser("update", help="Check for and install the latest Jarvis CLI build.")

    uninstall = sub.add_parser("uninstall", help="Show uninstall steps or clear local state.")
    uninstall.add_argument("--yes", action="store_true", help="Clear the saved local sign-in.")
    uninstall.add_argument(
        "--purge-state",
        action="store_true",
        help="With --yes, also delete local sessions and cached VAD.",
    )

    sub.add_parser("help", help="Show command help.")
    return parser


def _editor_options(acp: argparse.ArgumentParser) -> None:
    acp.add_argument(
        "--read-only", action="store_true", default=argparse.SUPPRESS, help="Offer read-only tools."
    )
    acp.add_argument(
        "--coding",
        action="store_true",
        help="Compatibility option. Uses the same model and permissions as jarvis acp.",
    )
    acp.add_argument("--effort", choices=config.EFFORTS, default=argparse.SUPPRESS)
    acp.add_argument(
        "--yolo",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Skip command prompts in trusted editor projects.",
    )
