"""`remember`: what the owner asks Jarvis to keep in mind for good, outside any one conversation.

A conversation is condensed as it grows, forgotten when the owner clears it and, by voice, after a
long pause; a fact the owner stated in it ("my name is ...", "never take song requests from the
call") can go with it. The owner says what to remember in any words; the model writes it as a
short note and calls `remember`. The notes are kept in a private file and added to the system
prompt of every request, by voice and in the chat, so they hold across conversations, the
summary, the idle reset and restarts: the way a coding agent keeps its memory file apart from its
transcript. Only the owner's own request may write or remove one: a request heard in PC audio,
even under the owner's authority, or a scheduled one may not. With outside text in the request or
the conversation it remembers, a call is serious (ADR 0033): it is asked about even when the
owner has consent bypassed, so a page cannot plant a standing instruction.
"""

import contextlib
import errno
import fcntl
import json
import logging
import os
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
    from collections.abc import Generator
    from pathlib import Path

NAME = "remember"
MAX_NOTE = 200  # characters a note may take
MAX_NOTES = 40  # notes kept; the oldest goes when a new one would pass it
LOCK_WAIT_S = 2.0  # how long a change waits for the other process (the voice, the chat) to finish
log = logging.getLogger(__name__)
SERIOUS = "outside text came into this request or the conversation it remembers"


def one_line(text: str) -> str:
    """Return `text` as one line of printable words, so a note cannot add lines to the list."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:MAX_NOTE]


def _serious(_args: dict[str, Any]) -> str:
    """Return why a note may not be kept unasked: outside text could have written it."""
    request = current_request()
    return SERIOUS if request is None or request.outside else ""


def _listed(notes: list[str]) -> str:
    return "; ".join(f"{number}. {note}" for number, note in enumerate(notes, 1)) or "none"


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
        texts = (one_line(text) for entry in kept if isinstance(text := entry.get("text"), str))
        return [text for text in texts if text]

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
        note = one_line(str(args.get("note", "")))
        remove = int(args.get("remove", 0))
        if not note and not remove:
            return Result(line(NOT_RUN, "nothing was given", "Give a note or a number."), ok=False)
        try:
            with self._locked():  # the voice and the chat may change them at once
                gone = self._change(note, remove)
        except OSError as exc:
            msg = "the notes could not be saved. Tell the owner in a few words."
            raise OperationError(msg) from exc
        if isinstance(gone, Result):
            return gone
        done = [f"removed: {gone}"] if gone else []
        done += [f"kept: {note}"] if note else []
        # The numbers in the instructions are from before this call: give the ones that hold now.
        return Result(
            f"Notes {'; '.join(done)}. They are now numbered: {_listed(self.notes())}. "
            "Say so in a few words."
        )

    def _change(self, note: str, remove: int) -> str | Result:
        """Remove note `remove` and add `note`; return the removed one, or why nothing changed."""
        notes = self.notes()
        if remove and not 1 <= remove <= len(notes):
            reason = f"there is no note {remove}" if notes else "there are no notes"
            return Result(line(NOT_RUN, reason), ok=False)
        gone = notes.pop(remove - 1) if remove else ""
        if note:
            notes.append(note)
        self.save(notes)
        return gone

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = self._path.with_name(f"{self._path.name}.lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            deadline = time.monotonic() + LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise OSError(errno.EWOULDBLOCK, "the notes are busy") from None
                    time.sleep(0.02)
            yield
        finally:
            os.close(fd)

    def operation(self) -> Operation:
        """Return `remember`."""
        return Operation(
            "remember",  # NAME, written out for the product-rule scan
            "Keep something the owner wants remembered for good, whatever the conversation: a "
            "fact about them (their name), a preference, or a standing instruction (never do X, "
            "always do Y). Call it when they tell you something like that, or ask you to remember "
            "or forget it. Your notes are listed in your instructions, numbered; after a change, "
            "use the numbers its result gives.",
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
            # The notes stay in the system prompt: outside text in the request or the remembered
            # conversation makes a call serious, so it is asked about even with consent bypassed.
            side_effect=True,
            serious=_serious,
            spoken_summary=lambda args: (
                f'remember "{one_line(str(args["note"]))}"'
                if args.get("note")
                else f"forget note {args.get('remove', '')}"
            ),
        )
