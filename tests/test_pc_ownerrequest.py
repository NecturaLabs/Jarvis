"""`refuse_unless_owner` and `not_owner_because`: which requests may use an owner-only tool."""

import pytest

from jarvis import wording
from jarvis.operations import OperationRefusedError, Request
from jarvis_host.pc.ownerrequest import not_owner_because, refuse_unless_owner

ACTION = "close a window"


def _owner(*, scheduled: bool = False, noted: str = "", outside: set[str] | None = None) -> Request:
    return Request(False, scheduled=scheduled, noted=noted, outside=outside or set())


def _refusal(
    request: Request | None,
    *,
    allow_delegated: bool = False,
    allow_scheduled: bool = False,
    allowed_outside: frozenset[str] | None = None,
) -> str:
    with pytest.raises(OperationRefusedError) as caught:
        refuse_unless_owner(
            request,
            ACTION,
            allow_delegated=allow_delegated,
            allow_scheduled=allow_scheduled,
            allowed_outside=allowed_outside,
        )
    return str(caught.value)


def test_the_owners_own_request_passes() -> None:
    request = _owner()

    assert refuse_unless_owner(request, ACTION) is request
    assert not not_owner_because(request)


def test_no_request_is_refused() -> None:
    assert _refusal(None).startswith(f"only the owner's own request can {ACTION}.")
    assert not not_owner_because(None)


def test_a_request_heard_in_pc_audio_is_refused_and_says_so() -> None:
    request = Request(True)

    message = _refusal(request)

    assert wording.HEARD in message
    assert message.endswith(wording.HEARD_STEP)  # said to whoever was heard
    assert not_owner_because(request) == wording.HEARD


def test_a_delegated_request_passes_only_where_delegation_is_allowed() -> None:
    request = Request(True, delegated=True)

    assert refuse_unless_owner(request, ACTION, allow_delegated=True) is request
    assert wording.HEARD in _refusal(request)
    assert wording.HEARD in _refusal(request, allow_delegated=False)


def test_a_foreign_request_without_a_grant_is_refused_even_where_delegation_is_allowed() -> None:
    assert wording.HEARD in _refusal(Request(True), allow_delegated=True)


def test_a_scheduled_request_is_refused_unless_scheduled_ones_are_allowed() -> None:
    request = _owner(scheduled=True)

    assert wording.SCHEDULED in _refusal(request)
    assert not_owner_because(request) == wording.SCHEDULED
    assert refuse_unless_owner(request, ACTION, allow_scheduled=True) is request


@pytest.mark.parametrize("noted", ["timed_out", "closed"])
def test_a_request_begun_by_an_unanswered_question_is_refused(noted: str) -> None:
    request = _owner(noted=noted)

    assert _refusal(request).startswith(f"only the owner's own request can {ACTION}.")
    assert _refusal(request, allow_delegated=True, allow_scheduled=True)
    assert not not_owner_because(request)


def test_a_request_begun_by_the_owners_pick_passes() -> None:
    request = _owner(noted="answer")

    assert refuse_unless_owner(request, ACTION) is request


def test_without_allowed_outside_outside_text_is_not_looked_at() -> None:
    request = _owner(outside={"web"})

    assert refuse_unless_owner(request, ACTION) is request
    assert refuse_unless_owner(request, ACTION, allowed_outside=None) is request
    assert not not_owner_because(request)


def test_an_empty_allowed_outside_refuses_any_outside_text() -> None:
    request = _owner(outside={"process"})

    assert wording.READ_OUTSIDE in _refusal(request, allowed_outside=frozenset())
    assert not_owner_because(request, allowed_outside=frozenset()) == (
        f"{wording.READ_OUTSIDE} (a program list)"  # what was read is named, never guessed
    )
    assert refuse_unless_owner(_owner(), ACTION, allowed_outside=frozenset()) is not None


def test_a_set_of_allowed_origins_refuses_only_other_outside_text() -> None:
    allowed = frozenset({"process"})
    only_listing = _owner(outside={"process"})
    also_a_page = _owner(outside={"process", "web"})

    assert refuse_unless_owner(only_listing, ACTION, allowed_outside=allowed) is only_listing
    assert wording.READ_OUTSIDE in _refusal(also_a_page, allowed_outside=allowed)
    assert not_owner_because(also_a_page, allowed_outside=allowed) == (
        f"{wording.READ_OUTSIDE} (a web page)"
    )


def test_pc_audio_is_named_before_outside_text_and_a_schedule() -> None:
    request = Request(True, outside={"web"}, scheduled=True)

    assert not_owner_because(request, allowed_outside=frozenset()) == wording.HEARD
