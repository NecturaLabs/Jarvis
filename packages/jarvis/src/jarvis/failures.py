"""What the audit log keeps of a call, and what the model reads of one that raised."""

import hashlib
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract, wording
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
from jarvis.redact import BOUND, untyped

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

log = logging.getLogger(__name__)

# Characters the audit log keeps of a reason, an error or a result.
MAX_AUDIT_TEXT: Final[int] = contract.GATE["compared"]["audited"]


def audit_args(op: Operation | None, args: Mapping[str, Any]) -> dict[str, Any]:
    """Return the arguments as the audit log keeps them.

    An operation's `hashed` ones are digests, and so are those it has `withheld` of this call. Words
    for a page are left out until the page was asked what they are for (`BOUND`).
    """
    if op is None:
        return with_digests(args, ())
    if BOUND not in args:
        args = untyped(op.name, args)
    return with_digests(args, {*op.hashed, *(op.withheld(args) if op.withheld else ())})


def with_digests(args: Mapping[str, Any], hashed: Collection[str]) -> dict[str, Any]:
    """Return the arguments with a digest and a length in place of each one named in `hashed`."""
    return {
        key: {"sha256": hashlib.sha256(str(value).encode()).hexdigest(), "chars": len(str(value))}
        if key in hashed
        else value
        for key, value in args.items()
    }


def uncertain_note(op: Operation, args: dict[str, Any]) -> str:
    """Return what the model is told when `op` may or may not have taken effect: what it was."""
    try:
        what = op.spoken_summary(args).strip().rstrip(".")
    except Exception:
        log.exception("the summary of %s failed", op.name)
        what = ""
    reason = (
        f"it may or may not have gone through ({what})"
        if what
        else ("it may or may not have gone through")
    )
    return wording.line(
        wording.UNCERTAIN, reason, "Don't try it again; tell the owner it may not have worked."
    )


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
