"""`remember`: what the owner asks Jarvis to keep in mind for good, outside any one conversation.

A conversation is condensed as it grows, forgotten when the owner clears it and, by voice, after a
long pause; a fact the owner stated in it ("my name is ...", "never take song requests from the
call") can go with it. The owner says what to remember in any words; the model writes it as a
short note and calls `remember`. The notes are kept in a private file and added to the system
prompt of every request, by voice and in the chat, so they hold across conversations, the
summary, the idle reset and restarts: the way a coding agent keeps its memory file apart from its
transcript. Only the owner's own request may write or remove one: a request heard in PC audio,
even under the owner's authority, or a scheduled one may not. With outside text in the request or
the conversation it remembers, a call is serious (ADR 0033): it is refused for a request PC audio
played over. Nothing asks first (ADR 0041).

The Rust program `jarvis-tools` makes a change (ADR 0084). The prompt's list and the page that
forgets notes read and write the same file under the same lock.
"""

import time
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.jsonutil import objs
from jarvis.longterm.ops import uncertain
from jarvis.operations import (
    Operation,
    OperationError,
    Result,
    current_request,
)
from jarvis.statefile import StateFile
from jarvis_host.rustmemory import ENDED, ask, program_of

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from jarvis.config import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

NAME = "remember"
FILE_VERSION = 1  # the notes file: {"version", "notes": [{"text", "at"}]}; none before it
_FACTS: Final[dict[str, Any]] = contract.MEMORY_TOOLS["notes"]
_SAID: Final[dict[str, str]] = _FACTS["said"]
MAX_NOTE: Final[int] = _FACTS["characters"]  # characters a note may take
MAX_NOTES: Final[int] = _FACTS["kept"]  # notes kept; the oldest goes when a new one would pass it
# How long a change waits for the other process (the voice, the chat) to finish.
LOCK_WAIT_S: Final[float] = _FACTS["wait_s"]
SERIOUS: Final[str] = contract.MEMORY_TOOLS["serious"]
BOUND = "drops"  # the argument `prepare` adds: the text of each note the call takes away

type _Entries = list[tuple[str, bool]]  # each note, and whether PC audio left it


def one_line(text: str) -> str:
    """Return `text` as one line of printable words, so a note cannot add lines to the list."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:MAX_NOTE]


def _serious(_args: dict[str, Any]) -> str:
    """Return why a change to the notes is serious: outside text could have written it."""
    request = current_request()
    return SERIOUS if request is None or request.outside else ""


def _drops(notes: list[str], note: str, remove: int) -> list[str]:
    """Return which of `notes` a change takes away: the one removed, any pushed out at the limit."""
    left = [*notes]
    gone = [left.pop(remove - 1)] if 1 <= remove <= len(left) else []
    over = len(left) + (bool(note) and note not in left) - MAX_NOTES
    return [*gone, *left[: max(over, 0)]]


HEARD_MARK: Final[str] = contract.PROMPT["notes"]["heard_mark"]
HEARD_CAUTION: Final[str] = contract.PROMPT["notes"]["heard_caution"]


def notes_note(notes: list[str], heard: Sequence[bool] = (), *, person: str = "owner") -> str:
    """Return the system prompt's note listing `notes`, numbered as `remember` removes them.

    `heard` flags, by position, the notes a request heard in PC audio left in the sandbox
    (ADR 0043): each is marked as not the owner's, and the note says what that means.
    """
    if not notes:
        return ""
    marks = [HEARD_MARK + " " if i < len(heard) and heard[i] else "" for i in range(len(notes))]
    listed = "\n".join(
        f"{n}. {mark}{note}" for n, (mark, note) in enumerate(zip(marks, notes, strict=True), 1)
    )
    note = contract.PROMPT["notes"]["remembered"].format(person=person, listed=listed)
    return f"{note}\n{HEARD_CAUTION}" if any(marks) else note


class NotesStore:
    """The owner's notes, in a private file (`notes` reads them, `save` writes them)."""

    def __init__(
        self, path: Path, program: ToolProgram | None = None, *, person: str = "owner"
    ) -> None:
        """Keep the notes in `path` (mode 0600). `program` changes them for the tool."""
        super().__init__()
        self._program = program
        self._path = path
        self._person = person
        self._file = StateFile(path, FILE_VERSION, "the saved notes")

    def _entries(self) -> _Entries:
        """Return each note kept now with whether PC audio left it; none when unreadable."""
        return self._read(self._file.look())

    @staticmethod
    def _read(state: dict[str, Any] | None) -> _Entries:
        kept = objs((state or {}).get("notes"))
        entries = (
            (one_line(text), entry.get("heard") is True)
            for entry in kept
            if isinstance(text := entry.get("text"), str)
        )
        return [(text, heard) for text, heard in entries if text]

    def notes(self) -> list[str]:
        """Return the notes kept now, oldest first; none when the file cannot be read."""
        return [text for text, _ in self._entries()]

    def note(self) -> str:
        """Return the system prompt's note for the notes kept now (`notes_note`)."""
        entries = self._entries()
        return notes_note(
            [text for text, _ in entries], [heard for _, heard in entries], person=self._person
        )

    def save(self, notes: list[str], heard: Sequence[bool] = ()) -> None:
        """Keep `notes`, the `heard` ones marked (none removes the file)."""
        if not notes:
            self._file.remove()
            return
        flags = [i < len(heard) and heard[i] for i in range(len(notes))]
        rows = [
            {"text": note, "at": round(time.time()), **({"heard": True} if flag else {})}
            for note, flag in list(zip(notes, flags, strict=True))[-MAX_NOTES:]
        ]
        self._file.write({"notes": rows}, ensure_ascii=False)

    def _ask(self, step: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Return what the program did, None when it had no call, empty when nobody knows."""
        if self._program is None:
            return None
        return ask(
            self._program,
            NAME,
            args,
            self._path,
            person=self._person,
            stopped=ENDED["notes"],
            fields=() if step == "prepare" else ("text", "ok"),
            step=step,
        )

    def _run(self, args: dict[str, Any]) -> Result:
        """Have the program make the change, which it does for the user's own request alone.

        Raises:
            OperationError: it did not take the call, so nothing was changed.
        """
        done = self._ask("run", args)
        if done is None:
            raise OperationError(_SAID["not_saved"])
        if not done:
            return uncertain("notes")
        return Result(done["text"], ok=done["ok"])

    def _prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind a call to the notes it takes away, by their text.

        A number names whatever note holds it when the call runs, and the other front end may
        change the notes in between. Bound, the call refuses to run once other notes would go.

        Raises:
            OperationError: the program did not say.
        """
        if done := self._ask("prepare", args):
            return done
        raise OperationError(_SAID["not_saved"])

    def _summary(self, args: dict[str, Any]) -> str:
        """Word a change, naming each note it takes away."""
        note = one_line(str(args.get("note", "")))
        remove = int(args.get("remove", 0))
        drops = args[BOUND] if BOUND in args else _drops(self.notes(), note, remove)
        # A note with nothing a voice can say (an emoji alone) is still named, by what it is.
        gone = " and ".join(
            f'the note "{text}"' if any(ch.isalnum() for ch in text) else "a note without words"
            for text in drops
        )
        if note:
            return f'remember "{note}"' + (f" in place of {gone}" if gone else "")
        return f"forget {gone}" if gone else f"forget note {remove or ''}"

    def forget_listed(self, listed: Sequence[tuple[int, str]]) -> tuple[list[int], list[int]]:
        """Forget each `(number, text)` note still as a page listed it.

        Returns the numbers forgotten and the ones kept because that number now holds other
        words (changed or renumbered since the listing), each in the order given. An `OSError`
        means the notes were busy or could not be saved.
        """
        with self._file.locked(
            LOCK_WAIT_S
        ):  # the voice, the chat and the page may change them at once
            entries = self._read(self._file.begin())
            gone: list[int] = []
            changed: list[int] = []
            for number, text in listed:
                still = 1 <= number <= len(entries) and entries[number - 1][0] == text
                (gone if still else changed).append(number)
            if gone:
                drop = set(gone)
                kept = [entry for i, entry in enumerate(entries, 1) if i not in drop]
                self.save([text for text, _ in kept], [heard for _, heard in kept])
        return gone, changed

    def operation(self) -> Operation:
        """Return `remember`."""
        return Operation.of(
            "remember",
            self._run,
            # They stay in the system prompt: outside text in the request or the remembered
            # conversation makes a call serious (refused for a request PC audio played over).
            serious=_serious,
            spoken_summary=self._summary,
            prepare=self._prepare,
        )


def notes_store(tools: ToolsConfig, path: Path, *, person: str = "owner") -> NotesStore:
    """Return the notes in `path`, with the program that changes them."""
    return NotesStore(path, program_of(tools), person=person)
