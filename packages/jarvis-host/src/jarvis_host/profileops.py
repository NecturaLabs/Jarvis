"""`switch_profile`: the owner's way to move Jarvis between live and the sandbox (ADR 0043)."""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING, Any

from jarvis import paths, profiles
from jarvis.files import write_atomic
from jarvis.grounding import owns_effect
from jarvis.operations import (
    REMEMBERED_ORIGINS,
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis_host import rustswitching
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.services import said

if TYPE_CHECKING:
    from jarvis.config import ToolsConfig

NAME = "switch_profile"
SERIOUS = "it moves Jarvis between the owner's own profile and the sandbox"


def _switch(args: dict[str, Any], tools: ToolsConfig | None = None) -> Result:
    """Choose the profile and leave the note that restarts the voice service once idle.

    The request must be the owner's own: not heard in PC audio, run by a schedule, begun by a note,
    made just after PC audio played, or steered by outside text it read itself
    (`refuse_unless_owner` refuses it; what earlier turns read does not).
    Their words in it must name the profile (`owns_effect`).

    Raises:
        OperationRefusedError: the request is not the owner's own, or does not name the choice.
        OperationError: the choice could not be written.
    """
    to = str(args["profile"])
    if (done := rustswitching.switch_profile(tools, to)) is not None:
        return done
    request = refuse_unless_owner(
        current_request(),
        "switch profiles",
        allow_overlap=False,
        # Outside text only remembered from earlier turns does not refuse it: voice and chat share
        # one session, and the owner's words below must name the profile all the same.
        allowed_outside=REMEMBERED_ORIGINS,
    )
    if not owns_effect({"profile": to}, request.words):
        # Text a caller stored (a persona, a note) reaches the prompt in a later owner request
        # that never asked for this: the owner's own words in this request must name it.
        raise OperationRefusedError(said("profile_not_named", to=to))
    if to == profiles.chosen():
        return Result(said("profile_same", to=to))
    try:
        profiles.switch(to, source="tool")
        write_atomic(paths.restart_pending_file(), "profile switched\n", 0o600)
    except OSError as exc:
        raise OperationError(said("profile_failed")) from exc
    return Result(said("profile_switched", to=to), spoken=said("profile_spoken", to=to))


def _serious(args: dict[str, Any]) -> str:
    """Serious only on the way to live: into the sandbox takes power away, never adds it.

    Refused just after PC audio played, a switch into the sandbox kept a request heard there out
    of the sandbox it was safe in (the owner, 2026-12-03). Only the owner's own request switches,
    either way (`refuse_unless_owner`).
    """
    return SERIOUS if args.get("profile") == paths.LIVE else ""


def operation(tools: ToolsConfig | None = None) -> Operation:
    """Return `switch_profile`, made by the side that `[tools] switching` names."""
    return Operation(
        "switch_profile",  # NAME, written out for the product-rule scan
        "Switch Jarvis to its live or its sandbox profile, when the owner asks for it in any "
        "words. The sandbox has its own memory, settings and persona, where people heard in PC "
        "audio may use the web, memory and talking tools freely. Takes effect after this reply.",
        {
            "type": "object",
            "properties": {"profile": {"type": "string", "enum": list(paths.PROFILES)}},
            "required": ["profile"],
            "additionalProperties": False,
        },
        functools.partial(_switch, tools=tools),
        serious=_serious,
        spoken_summary=lambda args: f"switch to {args.get('profile', 'the other')}",
    )
