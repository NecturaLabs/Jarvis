"""Keep server verification summaries distinct from text the model may echo."""

import re
from typing import Any, Final

from jarvis import contract

TEXTS: Final[dict[str, Any]] = contract.TEXTS["receipt"]
INTERRUPTED: Final[str] = contract.TEXTS["service"]["interrupted"]
LABEL: Final[str] = TEXTS["label"]
KNOWN: Final[dict[str, str]] = TEXTS["known"]
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
RECEIPT_SENTENCE = re.compile(
    r"(?:"
    + "|".join(re.escape(note) for note in KNOWN.values())
    + "|"
    + contract.PATTERNS["receipt_check"]
    + r")(?=\s|$)"
)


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
