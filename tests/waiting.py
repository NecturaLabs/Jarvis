"""Waiting in tests: for a condition with a deadline, and for a stretch in which nothing happens."""

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

POLL_S = 0.01


def wait_until(condition: Callable[[], object], timeout_s: float = 5.0) -> bool:
    """Return True once `condition()` is true, or False when `timeout_s` passes first.

    A test asserts the result, with what it waited for as the message.
    """
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_S)  # polling something the test cannot be told about: no event exists
    return True


def settle(seconds: float) -> None:
    """Let `seconds` pass, so a test can show that something did not happen in that time.

    Only for an absence: a wait for something to happen is `wait_until`, an event or a fake clock.
    """
    time.sleep(seconds)  # nothing signals that a thing did not happen: only time shows it
