# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Bring the local model server back by itself when it stopped without being asked to.

The voice service checks the server's unit between requests. A server that failed (killed by
systemd-oomd, stopped by its start limit, crashed) is started again, waiting longer after each
failed try; after `GIVE_UP_AFTER` tries in a row it is left alone and the owner is told once. A
start the unit's memory check skipped (`ExecCondition`, `jarvis_host.ramguard`) is tried again every
`SKIP_RETRY_S` for as long as it takes: the check itself decides whether there is room. A server
the owner stopped (inactive, its condition met) stays stopped, and nothing is started while a
switch of modes holds the mode lock.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

log = logging.getLogger(__name__)

FIRST_WAIT_S = 60.0  # after a failed try; doubled after each further one
MAX_WAIT_S = 900.0
GIVE_UP_AFTER = 5  # failed tries in a row before the owner is told and the server is left
SKIP_RETRY_S = 60.0  # how often a start skipped for short memory is tried again
HEALTHY_S = 600.0  # running this long in a row ends a run of failed tries
SKIP_AUDIT_EVERY = 60  # a skip that goes on is audited once, then every this many tries
GAVE_UP = (
    "The model server keeps failing to start, so I stopped trying. Its log says why, and "
    "starting Jarvis again tries again."
)


@dataclass(frozen=True, slots=True)
class UnitState:
    """What systemd says of the model server's unit."""

    active: str  # ActiveState: active, activating, inactive, failed, ...
    result: str  # Result: success, oom-kill, start-limit-hit, exit-code, ...
    condition: bool  # False when a condition (the memory check) skipped the last start

    @property
    def turned_off(self) -> bool:
        """Whether it was stopped, or never started, by whoever decides about it."""
        return self.active == "inactive" and self.condition


class Units(Protocol):
    """The model server's unit, as the keeper needs it."""

    def state(self) -> UnitState | None:
        """Return the unit's state, or None when it cannot be read."""
        ...

    def start(self) -> bool:
        """Clear a failed state and start the unit; return whether systemd took the start."""
        ...


class Audit(Protocol):
    """Where the keeper's starts are recorded (`AuditLog`)."""

    def record(self, event: str, **fields: object) -> None:
        """Record one event."""
        ...


class Keeper:
    """Start the model server again after it stopped by itself; call `check` periodically."""

    def __init__(
        self,
        units: Units,
        *,
        tell: Callable[[str], None],
        audit: Audit,
        lock: Callable[[], AbstractContextManager[bool]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Keep `units` running; `tell` reaches the owner, `lock` is the mode lock (no wait)."""
        super().__init__()
        self._units = units
        self._tell = tell
        self._audit = audit
        self._lock = lock
        self._clock = clock
        self._tries = 0  # failed tries in a row
        self._skips = 0  # skipped starts in a row
        self._next = 0.0  # no try before this time
        self._gave_up = False
        self._healthy_since: float | None = None

    def check(self) -> None:
        """Start the server when it stopped by itself and its next try is due."""
        state = self._units.state()
        if state is None:
            return
        now = self._clock()
        if state.active in _UP:
            # A server that crashes after each start is seen running between its failures, so
            # only a stretch of HEALTHY_S running ends a run of failed tries.
            if self._healthy_since is None:
                self._healthy_since = now
            if now - self._healthy_since >= HEALTHY_S:
                self._tries, self._skips, self._next, self._gave_up = 0, 0, 0.0, False
            return
        self._healthy_since = None
        if not _down(state) or self._gave_up or now < self._next:
            return
        failed = state.active == "failed"
        if failed and self._tries >= GIVE_UP_AFTER:
            self._gave_up = True
            log.warning("the model server failed %d starts in a row; leaving it", self._tries)
            self._audit.record("model_server_left", result=state.result, tries=self._tries)
            self._tell(GAVE_UP)
            return
        with self._lock() as free:
            if not free:  # a switch of modes is restarting it
                return
            again = self._units.state()  # a switch may have ended between the two looks
            if again is None or not _down(again):
                return
            started = self._units.start()
        self._started(state, started=started)

    def _started(self, state: UnitState, *, started: bool) -> None:
        """Note a start that was asked for, and when the next may be."""
        failed = state.active == "failed"
        reason = state.result if failed else "memory check skipped the start"
        if failed:
            self._tries += 1
            self._skips = 0
            wait = min(FIRST_WAIT_S * 2 ** (self._tries - 1), MAX_WAIT_S)
        else:
            self._skips += 1
            wait = SKIP_RETRY_S
        if failed or self._skips % SKIP_AUDIT_EVERY == 1:
            log.info("starting the model server again (%s)", reason)
            self._audit.record("model_server_restarted", reason=reason, started=started)
        self._next = self._clock() + wait


_UP = frozenset({"active", "activating", "reloading", "deactivating"})


def _down(state: UnitState) -> bool:
    """Whether the server stopped by itself: failed, or a start its condition skipped."""
    return state.active == "failed" or (state.active == "inactive" and not state.condition)
