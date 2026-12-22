"""`jarvisctl profile`: show which profile Jarvis runs in, or switch between live and sandbox."""

import sys
from typing import TYPE_CHECKING

from jarvis import paths, profiles
from jarvis.files import write_atomic
from jarvis_host import control, modes
from jarvis_host.cli.units import RESTART_FAILED, restart_if_running

if TYPE_CHECKING:
    import argparse

APPLIES_WHEN_IDLE = "Jarvis restarts once it is idle, and then runs in the {to} profile."


def _apply(to: str) -> tuple[str, int]:
    """Restart the voice service into the new profile without cutting a request.

    With no voice request under way it is restarted now; else a note is left and the voice
    service restarts itself once idle (the way a change from the chat's settings does). Returns
    what to say and the exit code.
    """
    note = paths.restart_pending_file()
    with modes.voice_idle() as idle:
        if idle:
            note.unlink(missing_ok=True)
            return ("", 0) if restart_if_running() else (RESTART_FAILED, 1)
    try:
        write_atomic(note, "profile switched\n", 0o600)
    except OSError as exc:
        # The service follows the choice by itself (`stale`); say it, and that asking again retries.
        return f"the restart note could not be written ({exc}); run this again to retry", 1
    return APPLIES_WHEN_IDLE.format(to=to), 0


def _behind(choice: str) -> str:
    """Return the profile the running voice service reports when it is not `choice`, else "".

    The service is the record of where Jarvis runs: a switch whose restart never happened (the
    note could not be written, the service was busy) is still unfinished here.
    """
    reply = control.send("status")
    running = reply.get("profile") if reply is not None and reply.get("ok") else None
    return running if isinstance(running, str) and running != choice else ""


def cmd_profile(args: argparse.Namespace) -> int:
    """Show the profile, or switch it and restart the voice service into the new one.

    Asking again for the choice already made finishes a switch the service has not followed.
    """
    name: str | None = args.name
    choice = profiles.chosen()
    behind = _behind(choice)
    if name is None or (name == choice and not behind):
        suffix = f" (the running service has not switched from {behind} yet)" if behind else ""
        print(f"profile: {choice}{suffix}")
        return 0
    if name != choice:
        try:
            profiles.switch(name, source="cli")
        except OSError as exc:
            print(f"jarvis: could not switch to {name}: {exc}", file=sys.stderr)
            return 1
    said, code = _apply(name)
    print(f"profile: {name}")
    if said:
        print(
            said if code == 0 else f"jarvis: {said}", file=sys.stdout if code == 0 else sys.stderr
        )
    return code
