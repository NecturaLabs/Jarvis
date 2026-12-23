"""`search_transcripts` through the Rust program `jarvis-tools`.

The program does a call whole: it judges the request, finds the folders, reads them and words the
answer (ADR 0084). A call names no folder, only whose sessions are meant. Python keeps what the
operation is (its schema, its spoken form) and the index of the prompt.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, Literal

from jarvis import contract, paths
from jarvis.operations import Operation, OperationError, Result, current_request
from jarvis.policy import Origin
from jarvis.transcript import EXCHANGE_CHARS, SEARCH_NAME, TranscriptSearch
from jarvis_host.rustmemory import asker, done_with, program_of

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from jarvis.config import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

SESSION: Final = "sessions"  # the program keeps nothing between two calls
WITHIN_S: Final = 30.0  # for a program that hangs: the most a search reads takes far less
NO_SESSION: Final = "none"  # said for a conversation that has no session yet

type Whose = Literal["owner", "sandbox", "account"]


class SessionSearch(TranscriptSearch):
    """The search of earlier sessions, done by the program."""

    def __init__(
        self,
        folder: Path,
        label: str = "",
        others: Sequence[tuple[str, Path]] = (),
        *,
        program: ToolProgram,
        whose: Whose,
    ) -> None:
        """Use `program` for `whose` sessions; the prompt's index is of the folders."""
        super().__init__(folder, label, others)
        self._program = program
        self.whose: Whose = whose

    def _call(self, args: dict[str, Any], room: int) -> dict[str, Any] | None:
        """Return the program's answer, None or an empty one when it has none."""
        request = current_request()
        try:
            return self._program.call(
                SEARCH_NAME,
                {
                    "args": args,
                    "request": asker(request),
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

    def operation(self, room: int = EXCHANGE_CHARS) -> Operation:
        """Return the operation; a session's exchanges fill at most `room` characters."""
        return Operation.of(
            "search_transcripts",
            lambda args: self._run(args, room),
            spoken_summary=_summary,
            looks_for=lambda args: "" if args.get("session") else str(args.get("query", "")),
        )

    def _run(self, args: dict[str, Any], room: int) -> Result:
        said = self._call(args, room) or {}
        done = done_with(said, contract.SESSION_SEARCH["said"]["ended"], ("text", "outside"))
        if not done:
            raise OperationError(contract.SESSION_SEARCH["said"]["unread"])
        return Result(done["text"], Origin.TRANSCRIPT if done["outside"] else Origin.TOOL_STATUS)


def _summary(args: Mapping[str, Any]) -> str:
    """Return what a search does, in words for a question: its words and the session it reads."""
    where = f"the earlier session {args['session']}" if args.get("session") else "earlier sessions"
    if args.get("query"):
        return f"look through {where} for {args['query']}"
    return f"read back {where}"


def transcript_search(tools: ToolsConfig, *, web: bool = False) -> SessionSearch:
    """Return the search for the profile in use; `web` is an account's."""
    (label, folder), *others = paths.transcript_folders()
    whose: Whose = "owner"
    if web:
        whose = "account"
    elif paths.profile() == paths.SANDBOX:
        whose = "sandbox"
    return SessionSearch(folder, label, others, program=program_of(tools), whose=whose)
