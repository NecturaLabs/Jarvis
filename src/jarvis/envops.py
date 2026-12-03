"""`switch_environment`: the owner's way to move Jarvis between live and the sandbox (ADR 0043)."""

from typing import Any

from jarvis import environment, paths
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
from jarvis.pc.ownerrequest import refuse_unless_owner

NAME = "switch_environment"
SERIOUS = "it moves Jarvis between the owner's own environment and the sandbox"


def _switch(args: dict[str, Any]) -> Result:
    """Choose the environment and leave the note that restarts the voice service once idle.

    The request must be the owner's own: not heard in PC audio, run by a schedule, begun by a note,
    made just after PC audio played, or steered by outside text it read itself
    (`refuse_unless_owner` refuses it; what earlier turns read does not).
    Their words in it must name the environment (`owns_effect`).

    Raises:
        OperationRefusedError: the request is not the owner's own, or does not name the choice.
        OperationError: the choice could not be written.
    """
    request = refuse_unless_owner(
        current_request(),
        "switch environments",
        allow_overlap=False,
        # Outside text only remembered from earlier turns does not refuse it: voice and chat share
        # one session, and the owner's words below must name the environment all the same.
        allowed_outside=REMEMBERED_ORIGINS,
    )
    to = str(args["environment"])
    if not owns_effect({"environment": to}, request.words):
        # Text a caller stored (a persona, a note) reaches the prompt in a later owner request
        # that never asked for this: the owner's own words in this request must name it.
        msg = (
            f"the owner's words in this request do not name the {to} environment, and a switch "
            "needs them to. Ask the owner which environment they want."
        )
        raise OperationRefusedError(msg)
    if to == environment.chosen():
        return Result(f"Jarvis is in the {to} environment already.")
    try:
        environment.switch(to, source="tool")
        write_atomic(paths.restart_pending_file(), "environment switched\n", 0o600)
    except OSError as exc:
        msg = "the environment could not be switched. Tell the owner in a few words."
        raise OperationError(msg) from exc
    return Result(
        f"Switched to the {to} environment. Jarvis restarts once this reply ends and the next "
        f"request runs in {to}. Say so in a few words.",
        spoken=f"Switching to {to}. Give me a few seconds.",
    )


def _serious(args: dict[str, Any]) -> str:
    """Serious only on the way to live: into the sandbox takes power away, never adds it.

    Refused just after PC audio played, a switch into the sandbox kept a request heard there out
    of the sandbox it was safe in (the owner, 2026-12-03). Only the owner's own request switches,
    either way (`refuse_unless_owner`).
    """
    return SERIOUS if args.get("environment") == paths.LIVE else ""


def operation() -> Operation:
    """Return `switch_environment`."""
    return Operation(
        "switch_environment",  # NAME, written out for the product-rule scan
        "Switch Jarvis to its live or its sandbox environment, when the owner asks for it in any "
        "words. The sandbox has its own memory, settings and persona, where people heard in PC "
        "audio may use the web, memory and talking tools freely. Takes effect after this reply.",
        {
            "type": "object",
            "properties": {"environment": {"type": "string", "enum": list(paths.ENVIRONMENTS)}},
            "required": ["environment"],
            "additionalProperties": False,
        },
        _switch,
        serious=_serious,
        spoken_summary=lambda args: f"switch to {args.get('environment', 'the other')}",
    )
