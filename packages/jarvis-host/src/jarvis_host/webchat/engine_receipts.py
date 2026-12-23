"""What the Rust engine's own tools did in a request, and what the user is told of it.

The Python worker keeps this in its `Proof`. The engine's files and commands never pass through
that, so this server counts how each of them ended; the tools of the profile keep their own
`Proof` and say theirs at the end. Both use the same sentences (`verification`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from jarvis.jsonutil import obj
from jarvis_host.webchat.proof import WRITERS
from jarvis_host.webchat.verification import (
    CHANGES_SAVED,
    NO_EDITS,
    TEXTS,
    UNCERTAIN,
    command_notes,
    edit_notes,
    with_notes,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

_FLAGS = frozenset({"wrote", "acted", "read", "uncertain"})
# The reasons a note names. Any other refusal is told as one, with its reason in the steps.
_NAMED = frozenset({"failed", "invalid", "ambiguous", "stale", "exists", "incomplete"})


@dataclass(slots=True)
class Receipts:
    """How the calls of one request ended, as far as the user should know it with the reply."""

    acting: Collection[str] = ()  # the tools that change something
    edits: dict[str, str] = field(default_factory=dict[str, str])  # what did not go through
    commands: dict[str, tuple[str, str]] = field(default_factory=dict[str, tuple[str, str]])
    wrote: bool = False
    acted: bool = False
    read: bool = False
    uncertain: bool = False

    def ended(
        self, name: str, args: Mapping[str, object], code: str, exit_code: object = None
    ) -> None:
        """Note how one call ended. `code` is one of `steps.CATEGORIES`."""
        self.uncertain = code == "uncertain"
        if name == "run_command":
            self._command(str(args.get("command", "")), code, exit_code)
            return
        if name == "write_file":
            path = str(args.get("path", ""))
            self.edits.pop(path, None)
            if code != "ok":
                self.edits[path] = code
        if code != "ok":
            return
        self.wrote |= name in WRITERS
        self.acted |= name in self.acting
        self.read |= name == "read_file"

    def _command(self, command: str, code: str, exit_code: object) -> None:
        if code == "ok":
            self.commands[command] = "verified", ""
        elif type(exit_code) is int:
            self.commands[command] = "failed", TEXTS["exit_status"].format(code=exit_code)
        elif code == "timeout":
            self.commands[command] = "failed", TEXTS["timed_out"]
        elif code in {"failed", "uncertain", "cancelled"}:
            self.commands[command] = "failed", ""
        else:
            self.commands[command] = "blocked", code

    def kept(self) -> dict[str, object]:
        """Return what a checkpoint keeps, for `restore`."""
        flags = {name: True for name in _FLAGS if getattr(self, name)}
        commands = {command: list(ended) for command, ended in self.commands.items()}
        return {"edits": dict(self.edits), "commands": commands, "flags": flags}

    def restore(self, kept: Mapping[str, object]) -> None:
        """Take back what `kept` gave before a restart."""
        self.edits.update({k: v for k, v in obj(kept.get("edits")).items() if isinstance(v, str)})
        for command, ended in obj(kept.get("commands")).items():
            match ended:
                case [str(state), str(why)]:
                    self.commands[command] = state, why
        for name in _FLAGS & set(obj(kept.get("flags"))):
            setattr(self, name, True)

    def told(self, reply: str, beside: Collection[str] = (), *, checked: bool = False) -> str:
        """Return the reply under the notes of the engine's tools and those of the profile's.

        `checked` says that a page was looked at, which the notes `beside` then judge.
        """
        why = set(self.edits.values())
        notes = [
            *([UNCERTAIN] if self.uncertain and UNCERTAIN not in beside else []),
            *edit_notes(why & _NAMED, unnamed=bool(why - _NAMED)),
            *command_notes(self.commands.values()),
            *(note for note in beside if note not in {CHANGES_SAVED, NO_EDITS}),
        ]
        if not checked and not self.commands:
            if self.wrote:
                notes.append(CHANGES_SAVED)
            elif self.read and not notes and not self.acted:
                notes.append(NO_EDITS)
        return with_notes(reply, notes)
