"""`switch_environment`: the owner's way to move Jarvis between live and the sandbox (ADR 0043)."""

from typing import Any

from jarvis import environment, paths
from jarvis.files import write_atomic
from jarvis.operations import (
    Operation,
    OperationError,
    Result,
    current_request,
)
from jarvis.pc.ownerrequest import refuse_unless_owner

NAME = "switch_environment"
SERIOUS = "it moves Jarvis between the owner's own environment and the sandbox"


def _switch(args: dict[str, Any]) -> Result:
    """Choose the environment and leave the note that restarts the voice service once idle.

    The request must be the owner's own: not heard in PC audio, run by a schedule, begun by a note,
    made just after PC audio played, or steered by outside text (`refuse_unless_owner` refuses it).

    Raises:
        OperationError: the choice could not be written.
    """
    refuse_unless_owner(
        current_request(),
        "switch environments",
        allow_overlap=False,
        allowed_outside=frozenset(),
    )
    to = str(args["environment"])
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
        serious=lambda _args: SERIOUS,
        spoken_summary=lambda args: f"switch to {args.get('environment', 'the other')}",
    )
