"""`set_persona` and `set_owner_details` through `jarvis-tools`, when `[tools] memory` says so.

Python checks whose request it is, and the program checks it again and makes the change (ADR 0084).
Both use the same files and locks, so the prompt's notes stay in Python. A change that was sent is
never made again here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from jarvis import paths
from jarvis.longterm.ops import uncertain
from jarvis.operations import Result
from jarvis_host import owner, persona
from jarvis_host.owner import OwnerDetails
from jarvis_host.persona import PersonaStore
from jarvis_host.rustmemory import ask

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.config import ToolsConfig
    from jarvis.operations import Request
    from jarvis_host.toolprogram import ToolProgram


class RustPersonaStore(PersonaStore):
    """The style, which the program changes and Python without it."""

    def __init__(self, path: Path, program: ToolProgram, *, person: str = "owner") -> None:
        """Use `program` on the style in `path`, which is that of `person`."""
        super().__init__(path)
        self._program = program
        self._person = person

    def _ask(self, args: dict[str, Any], words: str) -> dict[str, Any] | None:
        """Return what the program did, None when Python must do it and empty when nobody knows."""
        return ask(
            self._program,
            persona.NAME,
            args,
            self._path,
            person=self._person,
            stopped="the request ended first, so the style was not changed",
            words=words,
        )

    @override
    def _change(self, args: dict[str, Any], request: Request) -> Result:
        # The words are only asked for a language: the program gets them for nothing else.
        done = self._ask(args, request.asked_words if args.get("language") else "")
        if done is None:
            return super()._change(args, request)
        if not done:
            return uncertain("the way you talk may or may not have been changed")
        return Result(done["text"], ok=done["ok"])


class RustOwnerDetails(OwnerDetails):
    """The details of who the user is, which the program changes and Python without it."""

    def __init__(
        self,
        program: ToolProgram,
        path: Path | None = None,
        *,
        person: str = "owner",
        web: bool = False,
    ) -> None:
        """Use `program`; the rest is as for `OwnerDetails`."""
        super().__init__(path, person=person, web=web)
        self._program = program

    def _ask(self, args: dict[str, Any]) -> dict[str, Any] | None:
        """Return what the program did, None when Python must do it and empty when nobody knows."""
        person = "user" if self._web else self._person
        return ask(
            self._program,
            owner.NAME,
            args,
            self._path,
            person=person,
            stopped="the request ended first, so the details were not changed",
        )

    @override
    def _change(self, args: dict[str, Any]) -> Result:
        try:
            done = self._ask(args)
        finally:
            self._seen = None  # read the file at the next request, whatever became of this
        if done is None:
            return super()._change(args)
        if not done:
            return uncertain(f"the {self._person}'s details may or may not have been saved")
        return Result(done["text"], ok=done["ok"])


def persona_store(tools: ToolsConfig, *, person: str = "owner") -> PersonaStore:
    """Return the style kept for every front end, as `[tools] memory` says."""
    if tools.memory != "rust":
        return PersonaStore(paths.persona_file())
    return RustPersonaStore(paths.persona_file(), _program(tools), person=person)


def owner_details(tools: ToolsConfig, *, person: str = "owner", web: bool = False) -> OwnerDetails:
    """Return the details in the user's settings file, as `[tools] memory` says."""
    if tools.memory != "rust":
        return OwnerDetails(person=person, web=web)
    return RustOwnerDetails(_program(tools), person=person, web=web)


def _program(tools: ToolsConfig) -> ToolProgram:
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools))
