"""Cross-platform interactive terminal chat for tester CLI mode (ADR 0060).

Runs cleanly on Linux, macOS, and Windows without taking over the alternate screen, so
per-command shell confirmations (`y` / `a` / `n`) and written-file notices read naturally
inline. Supports `/usage`, `/status`, `/clear`, `/help`, and `/exit`.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final, TextIO

from jarvis import config
from jarvis.agent import Hooks
from jarvis.audit import AuditLog
from jarvis.tester.client import GatewayError
from jarvis.tester.gate import TrustPrompt, ensure_folder_trusted
from jarvis.tester.runtime import (
    RuntimeOptions,
    TesterNotSignedInError,
    build_tester_runtime,
    tester_status_lines,
    tester_usage_lines,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.tester.runtime import TesterRuntime

_HELP_LINES: Final[tuple[str, ...]] = (
    "Commands:",
    "  /usage   Show tier, 5-hour/weekly token usage, and hourly transfer limits",
    "  /status  Show gateway connection, served model, and local file paths",
    "  /clear   Start a fresh local conversation",
    "  /help    Show this command list",
    "  /exit    Leave chat",
)


def _handle_slash(line: str, runtime: TesterRuntime, out: TextIO) -> bool:
    """Handle one slash command; return True to exit chat."""
    cmd = line.strip().split(" ", 1)[0].lower()
    if cmd in {"/exit", "/quit"}:
        return True
    if cmd in {"/help", "/?"}:
        for item in _HELP_LINES:
            print(item, file=out)
        return False
    if cmd == "/usage":
        for item in tester_usage_lines(runtime.session):
            print(item, file=out)
        return False
    if cmd == "/status":
        toolbar, details = tester_status_lines(runtime.session, runtime.model)
        print(toolbar, file=out)
        for label, value in details:
            print(f"  {label:14} {value}", file=out)
        return False
    if cmd in {"/clear", "/new", "/reset"}:
        runtime.agent.forget()
        print("Started a new local conversation.", file=out)
        return False
    print(f"Unknown command {cmd}; type /help for commands.", file=out)
    return False


def run_tester_chat(
    *,
    folder: Path | None = None,
    yolo: bool = False,
    options: RuntimeOptions | None = None,
    out: TextIO | None = None,
    prompt: Callable[[str], str] = input,
) -> int:
    """Run the interactive tester chat loop in `folder`."""
    opts = options or RuntimeOptions(prompt=prompt)
    stdout = sys.stdout if out is None else out
    stderr = sys.stderr if opts.stream is None else opts.stream
    target = (folder or Path.cwd()).resolve()
    audit_path = (opts.state_dir / "audit.jsonl") if opts.state_dir else None
    audit = AuditLog(audit_path, privacy=config.load().privacy) if audit_path else None
    io = TrustPrompt(prompt=opts.prompt, stream=stderr, audit=audit, state_dir=opts.state_dir)
    if not ensure_folder_trusted(target, yolo=yolo, io=io):
        return 2
    try:
        runtime = build_tester_runtime(target, yolo=yolo, options=opts)
    except (TesterNotSignedInError, GatewayError) as exc:
        print(f"jarvis: {exc}", file=stderr)
        return 2

    print(
        f"Jarvis tester chat ({target}) — /help for commands, /usage for limits, /exit to quit.",
        file=stdout,
    )
    while True:
        try:
            line = prompt("> ")
        except EOFError, KeyboardInterrupt:
            print(file=stdout)
            return 0
        text = line.strip()
        if not text:
            continue
        if text.startswith("/"):
            if _handle_slash(text, runtime, stdout):
                return 0
            continue
        try:
            reply = runtime.agent.handle(text, Hooks())
        except GatewayError as exc:
            print(f"jarvis: {exc}", file=stderr)
            continue
        print(reply, file=stdout)
