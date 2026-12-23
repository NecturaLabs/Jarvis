"""The notes tool through the Rust program `jarvis-tools`, when `[tools] memory` says so.

Python checks whose request it is, and the program checks it again and makes the change (ADR 0084).
Both use one file and one lock, so the prompt's list and the page that forgets notes stay in Python.
A change that was sent is never made again here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from jarvis.longterm.ops import uncertain
from jarvis.operations import Result, current_request
from jarvis_host.memoryprogram import SESSION, WITHIN_S
from jarvis_host.notes import NAME, NotesStore
from jarvis_host.rustmemory import known, raise_failed

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.config import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram


class RustNotesStore(NotesStore):
    """The notes, which the program changes and Python without it."""

    def __init__(self, path: Path, program: ToolProgram, *, person: str = "owner") -> None:
        """Use `program` on the notes in `path`."""
        super().__init__(path, person=person)
        self._program = program

    def _ask(self, step: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Return what the program did, None when Python must do it and empty when nobody knows."""
        request = current_request()
        asked = {
            "step": step,
            "args": args,
            "request": known(request),
            "whose": "account" if self._person == "user" else "owner",
        }
        try:
            said = self._program.call(
                NAME,
                asked,
                session=SESSION,
                within=WITHIN_S,
                setting={"file": str(self._path.absolute())},
                stopped=None if request is None else request.cancelled,
            )
        except TimeoutError:
            return {}
        if not said:
            return said
        raise_failed(said, "the request ended first, so the notes were not changed")
        return said["done"]

    @override
    def _prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._ask("prepare", args) or super()._prepare(args)

    @override
    def _changed(self, args: dict[str, Any], *, heard: bool) -> Result:
        done = self._ask("run", args)
        if done is None:
            return super()._changed(args, heard=heard)
        if not done:
            return uncertain("the notes may or may not have been changed")
        return Result(done["text"], ok=done["ok"])


def notes_store(tools: ToolsConfig, path: Path, *, person: str = "owner") -> NotesStore:
    """Return the notes in `path` as `[tools] memory` says."""
    if tools.memory != "rust":
        return NotesStore(path, person=person)
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(tools))
    return RustNotesStore(path, program, person=person)
