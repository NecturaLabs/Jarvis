"""Keep server verification summaries distinct from text the model may echo."""

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

LABEL = "**Verification** "
NO_EDITS = "No file edits were recorded for this request."
EDIT_FAILED = "A file edit failed. Check Steps for details."
CHANGES_SAVED = "Changes saved. Behavior remains unverified."
UNCERTAIN = "The last action has an uncertain outcome. Inspect it before continuing."
_EXIT = re.compile(r"Exit status -?\d+\.|Command (?:timed out|stopped)\.")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_NOTES = (
    NO_EDITS,
    EDIT_FAILED,
    "A command did not start. See Steps for the reason.",
    "A command failed or stopped. See Steps for details.",
    "A file change was refused; the operation failed only on its own.",
    "A screenshot records a capture only.",
    "An output manifest alone cannot verify a build from current sources.",
    "Ask for the command or workspace change explicitly if you want it run.",
    CHANGES_SAVED,
    "Earlier checks remain unresolved because their details exceeded the record limit.",
    "Earlier unresolved commands are still recorded.",
    "Jarvis could not finish checking the request. Try the request again.",
    "Name what you want Bash to do in your next message.",
    "Other behavior remains unverified.",
    "Rendered behavior remains unverified.",
    "Replacement review is pending. Commands have read-only workspace access.",
    "Some checks from this request remain unresolved. See Steps.",
    "The command exited successfully.",
    UNCERTAIN,
    "The result remains unverified.",
    "The workspace was read-only for this command.",
)
_RECEIPT_SENTENCE = re.compile(
    r"(?:"
    + "|".join(re.escape(note) for note in _NOTES)
    + r"|(?:Blocked checks|Failed checks|Measured in the preview): [a-z_]+(?:, [a-z_]+)*\."
    + r"|Workspace files changed: (?:0|unknown)\.)(?=\s|$)"
)


def edit_notes(reasons: Collection[str], *, unnamed: bool) -> list[str]:
    """Return what to say of the edits that did not go through, by why each did not.

    `unnamed` says that one was refused for a reason that is not in `reasons`.
    """
    notes = [EDIT_FAILED] if "failed" in reasons else []
    if others := sorted(set(reasons) - {"failed"}):
        notes.append("An edit did not run (" + ", ".join(others) + ").")
    if unnamed:
        notes.append("A file change was refused. Check Steps for the reason.")
    return notes


def command_notes(ended: Iterable[tuple[str, str]]) -> list[str]:
    """Return what to say of commands, each by its state and by what it ended with."""
    commands = list(ended)
    failed = [actual for state, actual in commands if state == "failed"]
    refused = [actual for state, actual in commands if state == "blocked"]
    notes: list[str] = []
    if failed:
        notes.append("A command failed or stopped.")
        notes.extend(actual for actual in failed if _EXIT.fullmatch(actual))
    if refused:
        notes.append("A command did not start.")
        if "scope" in refused:
            notes.append("You asked for no commands.")
    return notes


def with_notes(reply: str, notes: Iterable[str]) -> str:
    """Return the reply with the server's own notes above it, and no echo of them in it."""
    clean = without_echoes(reply)
    if not (said := " ".join(notes)):
        return clean if clean or clean == reply else "No further result was available."
    return LABEL + said + ("\n\n" + clean if clean else "")


def _without_note(line: str) -> str:
    """Strip known receipt sentences only, leaving the model's own prose on that line."""
    if not line.startswith(LABEL):
        return line
    remaining = line[len(LABEL) :]
    match = _RECEIPT_SENTENCE.match(remaining)
    if match is None:
        return line
    while match is not None:
        remaining = remaining[match.end() :].lstrip(" \t")
        match = _RECEIPT_SENTENCE.match(remaining)
    return remaining if remaining.strip() else ""


def without_echoes(reply: str, *, keep_first: bool = False) -> str:
    """Remove echoed receipt text outside code; preserve the leading receipt in saved replies."""
    if LABEL not in reply:
        return reply
    fence = ""
    kept: list[str] = []
    for index, line in enumerate(reply.splitlines(keepends=True)):
        if match := _FENCE.match(line):
            marker, rest = match.groups()
            if not fence:
                fence = marker
            elif marker.startswith(fence) and not rest.strip():
                fence = ""
        elif not fence and not (keep_first and index == 0):
            kept.append(_without_note(line))
            continue
        kept.append(line)
    cleaned = "".join(kept)
    return cleaned.strip("\n") if cleaned != reply else reply
