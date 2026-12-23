"""Keep server verification summaries distinct from text the model may echo."""

import re
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

TEXTS: Final[dict[str, Any]] = contract.TEXTS["receipt"]
LABEL: Final[str] = TEXTS["label"]
KNOWN: Final[dict[str, str]] = TEXTS["known"]
NO_EDITS: Final = KNOWN["no_edits"]
EDIT_FAILED: Final = KNOWN["edit_failed"]
CHANGES_SAVED: Final = KNOWN["changes_saved"]
UNCERTAIN: Final = KNOWN["uncertain"]
_EXIT = re.compile(r"Exit status -?\d+\.|Command (?:timed out|stopped)\.")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
RECEIPT_SENTENCE = re.compile(
    r"(?:"
    + "|".join(re.escape(note) for note in KNOWN.values())
    + r"|(?:Blocked checks|Failed checks|Measured in the preview): [a-z_]+(?:, [a-z_]+)*\."
    + r"|Workspace files changed: (?:0|unknown)\.)(?=\s|$)"
)


def edit_notes(reasons: Collection[str], *, unnamed: bool) -> list[str]:
    """Return what to say of the edits that did not go through, by why each did not.

    `unnamed` says that one was refused for a reason that is not in `reasons`.
    """
    notes = [EDIT_FAILED] if "failed" in reasons else []
    if others := sorted(set(reasons) - {"failed"}):
        notes.append(TEXTS["edits_not_run"].format(why=", ".join(others)))
    if unnamed:
        notes.append(TEXTS["edit_refused"])
    return notes


def command_notes(ended: Iterable[tuple[str, str]]) -> list[str]:
    """Return what to say of commands, each by its state and by what it ended with."""
    commands = list(ended)
    failed = [actual for state, actual in commands if state == "failed"]
    refused = [actual for state, actual in commands if state == "blocked"]
    notes: list[str] = []
    if failed:
        notes.append(TEXTS["command_failed"])
        notes.extend(actual for actual in failed if _EXIT.fullmatch(actual))
    if refused:
        notes.append(TEXTS["command_refused"])
        if "scope" in refused:
            notes.append(TEXTS["no_commands"])
    return notes


def with_notes(reply: str, notes: Iterable[str]) -> str:
    """Return the reply with the server's own notes above it, and no echo of them in it."""
    clean = without_echoes(reply)
    if not (said := " ".join(notes)):
        return clean if clean or clean == reply else TEXTS["nothing_more"]
    return LABEL + said + ("\n\n" + clean if clean else "")


def _without_note(line: str) -> str:
    """Strip known receipt sentences only, leaving the model's own prose on that line."""
    if not line.startswith(LABEL):
        return line
    remaining = line[len(LABEL) :]
    match = RECEIPT_SENTENCE.match(remaining)
    if match is None:
        return line
    while match is not None:
        remaining = remaining[match.end() :].lstrip(" \t")
        match = RECEIPT_SENTENCE.match(remaining)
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
