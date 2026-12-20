"""Keep server verification summaries distinct from text the model may echo."""

import re

LABEL = "**Verification** "
NO_EDITS = "No file edits were recorded for this request."
EDIT_FAILED = "A file edit failed. Check Steps for details."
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
    "Changes saved. Behavior remains unverified.",
    "Earlier checks remain unresolved because their details exceeded the record limit.",
    "Earlier unresolved commands are still recorded.",
    "Jarvis could not finish checking the request. Try the request again.",
    "Name what you want Bash to do in your next message.",
    "Other behavior remains unverified.",
    "Rendered behavior remains unverified.",
    "Replacement review is pending. Commands have read-only workspace access.",
    "Some checks from this request remain unresolved. See Steps.",
    "The command exited successfully.",
    "The last action has an uncertain outcome. Inspect it before continuing.",
    "The result remains unverified.",
    "The workspace was read-only for this command.",
)
_RECEIPT_SENTENCE = re.compile(
    r"(?:"
    + "|".join(re.escape(note) for note in _NOTES)
    + r"|(?:Blocked checks|Failed checks|Measured in the preview): [a-z_]+(?:, [a-z_]+)*\."
    + r"|Workspace files changed: (?:0|unknown)\.)(?=\s|$)"
)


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
