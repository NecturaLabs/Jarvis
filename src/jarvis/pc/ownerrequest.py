"""Why a request is not the owner's own, for the PC tools that only the owner's own request may use.

Each such tool refuses with `wording.owner_only(action, because)`; this says what to put after
"and": what the request was instead.
"""

from jarvis import wording
from jarvis.operations import OperationRefusedError, Request


def not_owner_because(
    request: Request | None, *, allowed_outside: frozenset[str] | None = None
) -> str:
    """Return what the request was instead of the owner's own (a `wording` phrase), or "".

    `allowed_outside` names the origins of outside text that do not count (a process listing);
    None does not look at outside text at all.
    """
    if request is None:
        return ""
    if request.foreign:
        return wording.HEARD
    if allowed_outside is not None and request.outside - allowed_outside:
        return wording.READ_OUTSIDE
    return wording.SCHEDULED if request.scheduled else ""


def refuse_unless_owner(
    request: Request | None,
    action: str,
    *,
    allow_delegated: bool = False,
    allow_scheduled: bool = False,
    allowed_outside: frozenset[str] | None = None,
) -> Request:
    """Return `request` unless it is not the owner's own: PC audio, scheduled, begun by a note.

    `allow_delegated` lets PC audio under the owner's explicit grant through (`may_act_for_owner`),
    `allow_scheduled` a request run when a job fell due. Outside text refuses it too, except of
    the origins in `allowed_outside` (a process listing); None does not look at it.

    Raises:
        OperationRefusedError: the request is not the owner's own.
    """
    if (
        request is not None
        and (request.may_act_for_owner if allow_delegated else request.owner_asked)
        and (allow_scheduled or not request.scheduled)
        and not (allowed_outside is not None and request.outside - allowed_outside)
    ):
        return request
    because = not_owner_because(request, allowed_outside=allowed_outside)
    raise OperationRefusedError(wording.owner_only(action, because))
