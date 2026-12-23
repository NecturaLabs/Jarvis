"""`jarvisctl archive` and `jarvisctl forget`: what Jarvis kept, exported or deleted."""

import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, cast

from jarvis import cliout, paths
from jarvis_host import archivezip, modes, privacy
from jarvis_host.cli.run import voice_service_lock
from jarvis_host.cli.units import RUNNING, unit_state
from jarvis_host.services import JARVIS_UNIT, STRATA_UNIT

if TYPE_CHECKING:
    import argparse
    from typing import TextIO


def cmd_archive(args: argparse.Namespace) -> int:
    """Export the local archive without starting any service."""
    debug_dir = os.environ.get("JARVIS_DEBUG_AUDIO_DIR")
    inputs = args.input_recordings
    if inputs is None and debug_dir and Path(debug_dir).is_dir():
        inputs = Path(debug_dir)
    try:
        saved = archivezip.export(paths.state_dir(), args.destination, input_recordings=inputs)
    except FileExistsError:
        print(f"jarvis: {args.destination} already exists", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"jarvis: could not export the archive: {exc}", file=sys.stderr)
        return 1
    args.archive_summary = {"path": str(args.destination), **asdict(saved)}
    said = archivezip.SAID["saved"].format(
        transcripts=saved.transcripts,
        user=saved.user_recordings,
        jarvis=saved.jarvis_recordings,
        path=args.destination,
    )
    print(cliout.note(said))
    return 0


def cmd_forget(_args: argparse.Namespace) -> int:
    """Delete everything Jarvis kept about the owner, once the owner typed the confirmation.

    Refused while anything of Jarvis could write it again: the voice service or `jarvisctl run`
    (the voice-service lock), a request any process is answering (`jarvisctl -p`, `jarvisctl acp`,
    or voice: the mode-answering lock) and the model server (its unit, which holds the log).
    """
    try:
        voice = voice_service_lock()
    except OSError as exc:
        print(privacy.SAID["cannot_check"].format(why=exc), file=sys.stderr)
        return 2
    try:
        if (why := _forget_blocked(voice_held=voice is None)) is not None:
            print(privacy.SAID[why], file=sys.stderr)
            return 2
        return _forget_everything()
    finally:
        if voice is not None:
            os.close(voice)


def _forget_blocked(*, voice_held: bool) -> str | None:
    """Return why nothing may be forgotten now (something of Jarvis runs) in `SAID`, or None."""
    if voice_held or unit_state(JARVIS_UNIT) in RUNNING:
        return "voice_runs"
    if unit_state(STRATA_UNIT) in RUNNING:
        return "model_runs"
    with modes.nobody_answering() as free:
        if not free:
            return "answering"
    return None


def _forget_everything() -> int:
    """Say what `jarvisctl forget --everything` deletes, ask for the confirmation and delete it."""
    if cast("TextIO | None", sys.stdout) is None:  # it was closed before the start
        print(privacy.SAID["not_shown"], file=sys.stderr)
        return 2
    found = privacy.present()
    if not found:
        print(privacy.SAID["nothing"])
        return 0
    print(privacy.SAID["deletes"])
    for item in found:
        print(privacy.SAID["one"].format(what=item.what))
    print(privacy.SAID["leaves"])
    try:
        typed = input(privacy.SAID["ask"].format(phrase=privacy.FORGET_PHRASE))
    except EOFError:
        typed = ""
    if typed.strip().lower() != privacy.FORGET_PHRASE:
        print(privacy.SAID["not_deleted"])
        return 1
    try:
        # A request that began at the question would write its words again, and one that begins now
        # waits until all is deleted.
        with modes.nobody_answering() as free:
            done = privacy.forget_everything() if free else None
    except OSError as exc:
        print(privacy.SAID["cannot_check"].format(why=exc), file=sys.stderr)
        return 2
    if done is None:
        print(privacy.SAID["answering"], file=sys.stderr)
        return 2
    deleted, failed = done
    for what in deleted:
        print(cliout.check(privacy.SAID["deleted"].format(what=what), ok=True))
    for what in failed:
        said = privacy.SAID["failed"].format(what=what)
        print(cliout.check(said, privacy.SAID["by_hand"], ok=False))
    return 1 if failed else 0
