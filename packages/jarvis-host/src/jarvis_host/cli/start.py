"""Read the `jarvisctl` command line, then load what the command needs.

The commands, and all they act on, are imported only once the line is read, so `--version`,
`--help` and a mistyped line load none of it.
"""

import io
import sys
from typing import TYPE_CHECKING

from jarvis import cliout
from jarvis_host import paths as host_paths
from jarvis_host.cli.parser import COMMAND_NAMES, build_parser

if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence

AGENT_FLAGS = frozenset({"--agent", "--agent-format"})


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `jarvisctl` host command and return its exit code."""
    host_paths.activate()
    words = sys.argv[1:] if argv is None else list(argv)
    if cliout.agent_mode(asked=any(word in AGENT_FLAGS for word in words)):
        return _agent_main(words)
    args = build_parser().parse_args(words)
    from jarvis_host.cli import entry  # ruff: ignore[import-outside-top-level] - every command

    return entry.run(args)


def _agent_main(words: list[str]) -> int:
    """`main` for an agent: even a mistyped command line is answered in one line of JSON."""
    out, err = io.StringIO(), io.StringIO()
    args: argparse.Namespace | None = None
    code = 2
    with cliout.captured(out, err):
        try:
            args = build_parser().parse_args(words)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    if args is not None:
        from jarvis_host.cli import entry  # ruff: ignore[import-outside-top-level] - as above

        return entry.run_for_agent(args)
    command = next((word for word in words if word in COMMAND_NAMES), None)
    cliout.emit(
        {
            "command": command,
            "ok": code == 0,
            "exit": code,
            "output": printed_lines(out.getvalue()),
            "errors": printed_lines(err.getvalue()),
        }
    )
    return code


def printed_lines(text: str) -> list[str]:
    """Return the non-empty lines a command printed, without colour."""
    return [cliout.strip(line) for line in text.splitlines() if line.strip()]
