"""Why a request is not the owner's own, for the PC tools that only the owner's own request may use.

Each such tool refuses with `wording.owner_only(action, because)`; this says what to put after
"and": what the request was instead.
"""

from jarvis import wording
from jarvis.operations import REMEMBERED_ORIGINS, OperationRefusedError, Request
from jarvis.policy import Origin

# The outside text that does not refuse a tool acting on what its own listing showed: the listing,
# and text the request only remembers from earlier turns, since the request is the owner's new words
# (ADR 0042).
LISTING_OR_REMEMBERED = frozenset({Origin.PROCESS.value, *REMEMBERED_ORIGINS})


def not_owner_because(
    request: Request | None,
    *,
    allowed_outside: frozenset[str] | None = None,
    allow_overlap: bool = True,
) -> str:
    """Return what the request was instead of the owner's own (a `wording` phrase), or "".

    `allowed_outside` names the origins of outside text that do not count (a process listing);
    None does not look at outside text at all. Without `allow_overlap`, a microphone request PC
    audio played over (`Request.pc_overlap`, #86) is not the owner's own either.
    """
    if request is None:
        return ""
    if request.foreign:
        return wording.HEARD
    if not allow_overlap and request.pc_overlap:
        return wording.NEAR_PC_AUDIO
    if allowed_outside is not None and (read := request.outside - allowed_outside):
        return wording.read_outside(read)
    return wording.SCHEDULED if request.scheduled else ""


def refuse_unless_owner(  # ruff: ignore[too-many-parameters] - the request, the action and four keyword-only limits
    request: Request | None,
    action: str,
    *,
    allow_delegated: bool = False,
    allow_scheduled: bool = False,
    allowed_outside: frozenset[str] | None = None,
    allow_overlap: bool = True,
) -> Request:
    """Return `request` unless it is not the owner's own: PC audio, scheduled, begun by a note.

    `allow_delegated` lets PC audio under the owner's explicit grant through (`may_act_for_owner`),
    `allow_scheduled` a request run when a job fell due. Outside text refuses it too, except of
    the origins in `allowed_outside` (a process listing); None does not look at it. Without
    `allow_overlap`, a microphone request PC audio played over (`Request.pc_overlap`) is refused:
    the speakers' words may have been taken for the owner's, and nothing asks first (ADR 0041).

    Raises:
        OperationRefusedError: the request is not the owner's own.
    """
    if request is not None and (
        request.may_act_for_owner if allow_delegated else request.owner_asked
    ):
        outside = allowed_outside is not None and bool(request.outside - allowed_outside)
        held = (request.scheduled and not allow_scheduled) or (
            request.pc_overlap and not allow_overlap
        )
        if not outside and not held:
            return request
    because = not_owner_because(
        request, allowed_outside=allowed_outside, allow_overlap=allow_overlap
    )
    raise OperationRefusedError(wording.owner_only(action, because))
