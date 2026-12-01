"""`remember`: what the owner asks Jarvis to keep in mind for good, outside any one conversation.

A conversation is condensed as it grows, forgotten when the owner clears it and, by voice, after a
long pause; a fact the owner stated in it ("my name is ...", "never take song requests from the
call") can go with it. The owner says what to remember in any words; the model writes it as a
short note and calls `remember`. The notes are kept in a private file and added to the system
prompt of every request, by voice and in the chat, so they hold across conversations, the
summary, the idle reset and restarts: the way a coding agent keeps its memory file apart from its
transcript. Only the owner's own request may write or remove one: a request heard in PC audio,
even under the owner's authority, or a scheduled one may not, and with outside text in the
conversation it waits for the owner's yes, as an action does, so a page cannot plant one.
"""

import json
import logging
import time
from typing import TYPE_CHECKING, Any

from jarvis.files import write_atomic
from jarvis.jsonutil import obj, objs
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis.policy import OpClass
from jarvis.wording import NOT_RUN, line, owner_only

if TYPE_CHECKING:
    from pathlib import Path

NAME = "remember"
MAX_NOTE = 200  # characters a note may take
MAX_NOTES = 40  # notes kept; the oldest goes when a new one would pass it
log = logging.getLogger(__name__)


def notes_note(notes: list[str]) -> str:
    """Return the system prompt's note listing `notes`, numbered as `remember` removes them."""
    if not notes:
        return ""
    listed = "\n".join(f"{number}. {note}" for number, note in enumerate(notes, 1))
    return (
        "\n\nThe owner asked you to remember these, whatever the conversation holds; keep to "
        "them in every request, and use remember to change them:\n"
        f"{listed}"
    )


class NotesStore:
    """The owner's notes, in a private file (`notes` reads them, `save` writes them)."""

    def __init__(self, path: Path) -> None:
        """Keep the notes in `path` (mode 0600)."""
        super().__init__()
        self._path = path

    def notes(self) -> list[str]:
        """Return the notes kept now, oldest first; none when the file cannot be read."""
        try:
            data: object = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return []
        kept = objs(obj(data).get("notes"))
        texts = (entry.get("text") for entry in kept)
        return [text.strip()[:MAX_NOTE] for text in texts if isinstance(text, str) and text.strip()]

    def note(self) -> str:
        """Return the system prompt's note for the notes kept now (`notes_note`)."""
        return notes_note(self.notes())

    def save(self, notes: list[str]) -> None:
        """Keep `notes` (none removes the file)."""
        if not notes:
            self._path.unlink(missing_ok=True)
            return
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        rows = [{"text": note, "at": round(time.time())} for note in notes[-MAX_NOTES:]]
        write_atomic(self._path, json.dumps({"notes": rows}, ensure_ascii=False), mode=0o600)

    def _run(self, args: dict[str, Any]) -> Result:
        request = current_request()
        if request is None or not request.owner_asked or request.scheduled:
            raise OperationRefusedError(owner_only("change what you remember"))
        note = str(args.get("note", "")).strip()
        remove = int(args.get("remove", 0))
        if not note and not remove:
            return Result(line(NOT_RUN, "nothing was given", "Give a note or a number."), ok=False)
        notes = self.notes()
        if remove and not 1 <= remove <= len(notes):
            reason = f"there is no note {remove}" if notes else "there are no notes"
            return Result(line(NOT_RUN, reason), ok=False)
        gone = notes.pop(remove - 1) if remove else ""
        if note:
            notes.append(note[:MAX_NOTE])
        try:
            self.save(notes)
        except OSError as exc:
            msg = "the notes could not be saved. Tell the owner in a few words."
            raise OperationError(msg) from exc
        done = [f"removed: {gone}"] if gone else []
        done += [f"kept: {note[:MAX_NOTE]}"] if note else []
        return Result(f"Notes {'; '.join(done)}. Say so in a few words.")

    def operation(self) -> Operation:
        """Return `remember`."""
        return Operation(
            "remember",  # NAME, written out for the product-rule scan
            "Keep something the owner wants remembered for good, whatever the conversation: a "
            "fact about them (their name), a preference, or a standing instruction (never do X, "
            "always do Y). Call it when they tell you something like that, or ask you to remember "
            "or forget it. Your notes are listed in your instructions, numbered.",
            {
                "type": "object",
                "properties": {
                    "note": {
                        "type": "string",
                        "maxLength": MAX_NOTE,
                        "description": (
                            "The note in a short sentence about the owner, in the third person "
                            '("The owner\'s name is Sam.").'
                        ),
                    },
                    "remove": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_NOTES,
                        "description": (
                            "The number of a note to remove: one the owner wants forgotten, or "
                            "one the new note replaces."
                        ),
                    },
                },
                "additionalProperties": False,
            },
            self._run,
            default_class=OpClass.SAFE,
            # The notes stay in the system prompt, so outside text in the conversation (a page
            # read just now or remembered) asks for the owner's yes first, like any action.
            side_effect=True,
            spoken_summary=lambda args: "remember that" if args.get("note") else "forget that note",
        )
