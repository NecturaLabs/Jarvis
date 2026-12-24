"""`switch_profile`: the owner's way to move Jarvis between live and the sandbox (ADR 0043)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from jarvis import paths
from jarvis.operations import Operation, Result
from jarvis_host.switching import switch_profile

if TYPE_CHECKING:
    from jarvis.config import ToolsConfig

NAME = "switch_profile"
SERIOUS = "it moves Jarvis between the owner's own profile and the sandbox"


def _serious(args: dict[str, Any]) -> str:
    """Serious only on the way to live: into the sandbox takes power away, never adds it.

    Refused just after PC audio played, a switch into the sandbox kept a request heard there out
    of the sandbox it was safe in (the owner, 2026-12-03). Only the owner's own request switches,
    either way (`refuse_unless_owner`).
    """
    return SERIOUS if args.get("profile") == paths.LIVE else ""


def operation(tools: ToolsConfig) -> Operation:
    """Return `switch_profile`, which the program does.

    It chooses the profile and leaves the note that restarts the voice service once idle. The
    request must be the owner's own: not heard in PC audio, run by a schedule, begun by a note,
    made just after PC audio played, or steered by outside text it read itself (what earlier turns
    read does not count). Their words in it must name the profile.
    """

    def switch(args: dict[str, Any]) -> Result:
        return switch_profile(tools, str(args["profile"]))

    return Operation.of(NAME, switch, serious=_serious)
