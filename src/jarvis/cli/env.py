"""`jarvis env`: show which environment Jarvis runs in, or switch between live and sandbox."""

import sys
from typing import TYPE_CHECKING

from jarvis import environment, modes, paths
from jarvis.cli.units import RESTART_FAILED, restart_if_running
from jarvis.files import write_atomic

if TYPE_CHECKING:
    import argparse

APPLIES_WHEN_IDLE = "Jarvis restarts once it is idle, and then runs in the {to} environment."


def _apply(to: str) -> tuple[str, int]:
    """Restart the voice service into the new environment without cutting a request.

    With no voice request under way it is restarted now; else a note is left and the voice
    service restarts itself once idle (the way a change from the chat's settings does). Returns
    what to say and the exit code.
    """
    note = paths.restart_pending_file()
    with modes.voice_idle() as idle:
        if idle:
            note.unlink(missing_ok=True)
            return ("", 0) if restart_if_running() else (RESTART_FAILED, 1)
    write_atomic(note, "environment switched\n", 0o600)
    return APPLIES_WHEN_IDLE.format(to=to), 0


def cmd_env(args: argparse.Namespace) -> int:
    """Show the environment, or switch it and restart the voice service into the new one."""
    name: str | None = args.name
    choice = environment.chosen()
    if name is None or name == choice:
        running = paths.environment()
        suffix = (
            f" (the running service has not switched from {running} yet)"
            if running != choice
            else ""
        )
        print(f"environment: {choice}{suffix}")
        return 0
    try:
        environment.switch(name, source="cli")
    except OSError as exc:
        print(f"jarvis: could not switch to {name}: {exc}", file=sys.stderr)
        return 1
    said, code = _apply(name)
    print(f"environment: {name}")
    if said:
        print(
            said if code == 0 else f"jarvis: {said}", file=sys.stdout if code == 0 else sys.stderr
        )
    return code
