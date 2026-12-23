"""`search_transcripts` through the Rust program `jarvis-tools`, when `[tools] memory` says so.

The program does a call whole: it judges the request, finds the folders, reads them and words the
answer (ADR 0084). A call names no folder, only whose sessions are meant. Python keeps what the
operation is (its schema, its spoken form), the index of the prompt, and all of it for when there is
no program: a search changes nothing, so it can be made again here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, Literal, override

from jarvis import paths
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    current_request,
)
from jarvis.policy import Origin
from jarvis.transcript import SEARCH_NAME, TranscriptSearch

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from jarvis.config import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

SESSION: Final = "sessions"  # the program keeps nothing between two calls
WITHIN_S: Final = 30.0  # for a program that hangs: the most a search reads takes far less
NO_SESSION: Final = "none"  # said for a conversation that has no session yet

type Whose = Literal["owner", "sandbox", "account"]


class RustTranscriptSearch(TranscriptSearch):
    """The search of earlier sessions, done by the program and by Python without it."""

    def __init__(
        self,
        folder: Path,
        label: str = "",
        others: Sequence[tuple[str, Path]] = (),
        *,
        program: ToolProgram,
        whose: Whose,
    ) -> None:
        """Use `program` for `whose` sessions; Python reads the folders, as `TranscriptSearch`."""
        super().__init__(folder, label, others)
        self._program = program
        self.whose: Whose = whose

    def _call(self, args: dict[str, Any], room: int) -> dict[str, Any] | None:
        """Return the program's answer, None or an empty one when it has none."""
        request = current_request()
        known = (
            {}
            if request is None
            else {
                "owner_asked": request.owner_asked,
                "heard": request.foreign,
                "scheduled": request.scheduled,
            }
        )
        try:
            return self._program.call(
                SEARCH_NAME,
                {
                    "args": args,
                    "request": known,
                    "whose": self.whose,
                    "current": self._current() or NO_SESSION,
                    "room": room,
                },
                session=SESSION,
                within=WITHIN_S,
                stopped=None if request is None else request.cancelled,
                only_reads=request is not None,
            )
        except TimeoutError:
            return None

    @override
    def _run(self, args: dict[str, Any], room: int) -> Result:
        said = self._call(args, room)
        if not said:
            return super()._run(args, room)
        if (failed := said.get("failed")) is None:
            done = said["done"]
            return Result(
                done["text"], Origin.TRANSCRIPT if done["outside"] else Origin.TOOL_STATUS
            )
        if failed["kind"] == "stopped":
            msg = "the request ended before the search did"
            raise OperationStoppedError(msg)
        raise (OperationRefusedError if failed["kind"] == "refused" else OperationError)(
            failed["text"]
        )


def transcript_search(tools: ToolsConfig, *, web: bool = False) -> TranscriptSearch:
    """Return the search for the profile in use as `[tools] memory` says; `web` is an account's."""
    if tools.memory != "rust":
        return TranscriptSearch.here()
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    (label, folder), *others = paths.transcript_folders()
    whose: Whose = "owner"
    if web:
        whose = "account"
    elif paths.profile() == paths.SANDBOX:
        whose = "sandbox"
    program = toolprogram.shared(toolprogram.chosen(tools))
    return RustTranscriptSearch(folder, label, others, program=program, whose=whose)
