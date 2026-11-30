"""Why a request is not the owner's own, for the PC tools that only the owner's own request may use.

Each such tool refuses with `wording.owner_only(action, because)`; this says what to put after
"and": what the request was instead.
"""

from jarvis import wording
from jarvis.operations import OperationRefusedError, Request


def not_owner_because(request: Request | None, *, outside: bool = False) -> str:
    """Return what the request was instead of the owner's own (a `wording` phrase), or "".

    `outside` also counts outside text that came into the request.
    """
    if request is None:
        return ""
    if request.foreign:
        return wording.HEARD
    if outside and request.outside:
        return wording.READ_OUTSIDE
    return wording.SCHEDULED if request.scheduled else ""


def refuse_unless_owner(
    request: Request | None,
    action: str,
    *,
    allow_delegated: bool = False,
    allow_scheduled: bool = False,
    outside: bool = False,
) -> None:
    """Refuse unless `request` is the owner's own: not PC audio, not scheduled, not begun by a note.

    `allow_delegated` lets PC audio under the owner's explicit grant through (`may_act_for_owner`),
    `allow_scheduled` a request run when a job fell due; `outside` also refuses a request that
    holds outside text.

    Raises:
        OperationRefusedError: the request is not the owner's own.
    """
    if (
        request is not None
        and (request.may_act_for_owner if allow_delegated else request.owner_asked)
        and (allow_scheduled or not request.scheduled)
        and not (outside and request.outside)
    ):
        return
    because = not_owner_because(request, outside=outside)
    raise OperationRefusedError(wording.owner_only(action, because))
