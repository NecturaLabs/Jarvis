"""`jarvis archive` and `jarvis forget`: what Jarvis kept, exported or deleted."""

import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import archivezip, cliout, modes, paths, privacy
from jarvis.cli.frontends import chat_window_lock
from jarvis.cli.run import voice_service_lock
from jarvis.cli.units import RUNNING, unit_state
from jarvis.services import JARVIS_UNIT, STRATA_UNIT

if TYPE_CHECKING:
    import argparse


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
    print(
        cliout.note(
            f"Saved {saved.transcripts} transcripts, {saved.user_recordings} microphone WAVs and "
            f"{saved.jarvis_recordings} Jarvis WAVs to {args.destination}"
        )
    )
    return 0


def cmd_forget(_args: argparse.Namespace) -> int:
    """Delete everything Jarvis kept about the owner, once the owner typed the confirmation.

    Refused while anything of Jarvis could write it again: the voice service or a `jarvis run`
    (the voice-service lock), a chat window (its lock), a request any process is answering (a
    `jarvis ask`, a `jarvis acp` request, a chat or voice one: the mode-answering lock) and the
    model server (its unit, which holds the log). A `jarvis acp` that is open but idle holds
    nothing Jarvis can see, so the refusal cannot cover it: close it in T3 Code first. The locks
    are held while it deletes, so none of these can start meanwhile.
    """
    chat = chat_window_lock()
    if chat is None:
        print("jarvis: close the chat window first; it keeps its conversation.", file=sys.stderr)
        return 2
    try:
        voice = voice_service_lock()
    except OSError as exc:
        os.close(chat)
        print(f"jarvis: cannot check whether Jarvis runs: {exc}", file=sys.stderr)
        return 2
    try:
        if (why := _forget_blocked(voice_held=voice is None)) is not None:
            print(f"jarvis: {why}", file=sys.stderr)
            return 2
        return _forget_everything()
    finally:
        os.close(chat)
        if voice is not None:
            os.close(voice)


def _forget_blocked(*, voice_held: bool) -> str | None:
    """Return why nothing may be forgotten now (something of Jarvis runs), or None."""
    stop = "stop Jarvis first (`jarvis stop`, and close any `jarvis ask` or `jarvis acp`)"
    if voice_held or unit_state(JARVIS_UNIT) in RUNNING:
        return f"{stop}; the voice service would write it all again."
    if unit_state(STRATA_UNIT) in RUNNING:
        return f"{stop}; the model server is writing its log."
    with modes.nobody_answering() as free:
        if not free:
            return f"{stop}; a request is being answered."
    return None


def _forget_everything() -> int:
    """Say what `jarvis forget --everything` deletes, ask for the confirmation and delete it."""
    found = privacy.present()
    if not found:
        print("Nothing is kept: there is nothing to forget.")
        return 0
    print("This deletes, for good:")
    for item in found:
        print(f"  - {item.what}")
    print(
        "Your config, the model and voice files and Strata's key stay, as do the files Jarvis made "
        "for you and any copy you exported."
    )
    try:
        typed = input(f'Type "{privacy.FORGET_PHRASE}" to go on: ')
    except EOFError:
        typed = ""
    if typed.strip().lower() != privacy.FORGET_PHRASE:
        print("Nothing was deleted.")
        return 1
    deleted, failed = privacy.forget_everything()
    for what in deleted:
        print(cliout.check(f"deleted {what}", ok=True))
    for what in failed:
        print(cliout.check(f"could not delete {what}", "delete it by hand", ok=False))
    return 1 if failed else 0
