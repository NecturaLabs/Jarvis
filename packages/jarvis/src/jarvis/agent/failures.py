"""What the model reads, and the audit log keeps, of an operation that raised."""

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jarvis import wording
from jarvis.agent.constants import MAX_AUDIT_TEXT
from jarvis.agent.content import uncertain_note
from jarvis.operations import (
    Operation,
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    UncertainOutcomeError,
)
from jarvis.policy import TRUSTED_ORIGINS

if TYPE_CHECKING:
    from collections.abc import Mapping

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Failure:
    """The result to report, and the audit event with its fields."""

    result: Result
    event: str
    fields: Mapping[str, str] = field(default_factory=dict[str, str])
    nudge: bool = False


def failure(exc: Exception, op: Operation, args: dict[str, Any], *, web: bool) -> Failure:
    """Return how to report what `op` raised; called while `exc` is handled.

    Only an `OperationError` carries text meant for the model, with the origin of its words.
    Any other exception is a defect: the service log says which and where.
    """
    if isinstance(exc, UncertainOutcomeError):
        log.warning("%s may or may not have gone through: %s", op.name, exc)
        result = Result(uncertain_note(op, args), ok=False, uncertain=True)
        return Failure(result, "tool_uncertain", {"error": str(exc)})
    if isinstance(exc, OperationStoppedError):
        log.info("%s was stopped: %s", op.name, exc)
        result = Result(wording.line(wording.STOPPED, str(exc)), ok=False, category="cancelled")
        return Failure(result, "tool_stopped", {"reason": str(exc)[:MAX_AUDIT_TEXT]})
    if not isinstance(exc, OperationError):
        log.error("%s raised an unexpected error", op.name, exc_info=exc)
        said = wording.line(wording.FAILED, "an internal error stopped it", wording.TELL_OWNER)
        result = Result(said, ok=False, category="failed")
        return Failure(result, "tool_failed", {"error": type(exc).__name__})
    log.warning("%s failed: %s", op.name, exc)
    refused = isinstance(exc, OperationRefusedError)
    prefix = wording.REFUSED if refused else wording.FAILED
    # Outside words are passed on as they came; Jarvis's own get the one shape.
    text = wording.line(prefix, str(exc)) if exc.origin in TRUSTED_ORIGINS else f"{prefix}: {exc}"
    category = (exc.category or ("denied" if refused else "failed")) if web else ""
    return Failure(
        Result(text, exc.origin, ok=False, note=exc.note, category=category),
        "tool_blocked" if web and (refused or exc.category == "blocked") else "tool_failed",
        {"error": str(exc)[:MAX_AUDIT_TEXT]},
        nudge=isinstance(exc, OperationNudgeError),
    )
