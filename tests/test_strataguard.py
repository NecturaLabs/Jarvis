# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The voice service brings the model server back by itself after it was killed or skipped."""

from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING

from jarvis import cli
from jarvis.strataguard import GIVE_UP_AFTER, HEALTHY_S, SKIP_AUDIT_EVERY, Keeper, UnitState

if TYPE_CHECKING:
    import pytest


@dataclass
class _Units:
    states: list[UnitState]
    starts: int = 0
    taken: bool = True

    def state(self) -> UnitState | None:
        return self.states[0] if len(self.states) == 1 else self.states.pop(0)

    def start(self) -> bool:
        self.starts += 1
        return self.taken


@dataclass
class _Clock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now


@dataclass
class _Told:
    lines: list[str] = field(default_factory=list[str])

    def __call__(self, text: str) -> None:
        self.lines.append(text)


@dataclass
class _Audit:
    events: list[tuple[str, dict[str, object]]] = field(
        default_factory=list[tuple[str, dict[str, object]]]
    )

    def record(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))


def _keeper(units: _Units, clock: _Clock, told: _Told, *, busy: bool = False) -> Keeper:
    return Keeper(
        units,
        tell=told,
        audit=_Audit(),
        lock=lambda: contextlib.nullcontext(not busy),
        clock=clock,
    )


FAILED = UnitState("failed", "oom-kill", condition=True)
LIMIT = UnitState("failed", "start-limit-hit", condition=True)
SKIPPED = UnitState("inactive", "success", condition=False)
STOPPED = UnitState("inactive", "success", condition=True)
RUNNING = UnitState("active", "success", condition=True)


def test_a_server_stopped_by_its_start_limit_is_started_again() -> None:
    units, clock, told = _Units([LIMIT]), _Clock(), _Told()

    _keeper(units, clock, told).check()

    assert units.starts == 1


def test_a_server_killed_for_memory_is_started_again() -> None:
    units, clock, told = _Units([FAILED]), _Clock(), _Told()

    _keeper(units, clock, told).check()

    assert units.starts == 1


def test_a_start_skipped_for_short_memory_is_tried_again_later() -> None:
    units, clock, told = _Units([SKIPPED]), _Clock(), _Told()

    _keeper(units, clock, told).check()

    assert units.starts == 1


def test_a_server_the_owner_stopped_stays_stopped() -> None:
    units, clock, told = _Units([STOPPED]), _Clock(), _Told()

    _keeper(units, clock, told).check()

    assert units.starts == 0


def test_a_running_server_is_left_alone() -> None:
    units, clock, told = _Units([RUNNING]), _Clock(), _Told()

    _keeper(units, clock, told).check()

    assert units.starts == 0


def test_nothing_is_started_during_a_switch_of_modes() -> None:
    units, clock, told = _Units([FAILED]), _Clock(), _Told()

    _keeper(units, clock, told, busy=True).check()

    assert units.starts == 0


def test_tries_wait_longer_each_time() -> None:
    units, clock, told = _Units([FAILED]), _Clock(), _Told()
    keeper = _keeper(units, clock, told)

    keeper.check()
    keeper.check()  # at once: still waiting
    assert units.starts == 1
    clock.now += 60
    keeper.check()
    assert units.starts == 2
    clock.now += 60  # the wait doubled
    keeper.check()
    assert units.starts == 2


def test_a_server_that_keeps_failing_is_reported_once_and_left() -> None:
    units, clock, told = _Units([FAILED]), _Clock(), _Told()
    keeper = _keeper(units, clock, told)

    for _ in range(GIVE_UP_AFTER + 3):
        keeper.check()
        clock.now += 3600

    assert units.starts == GIVE_UP_AFTER
    assert len(told.lines) == 1
    assert "log says why" in told.lines[0]
    assert "jarvis " not in told.lines[0]  # it is said aloud: it names no command (I16)


def test_a_server_that_ran_a_while_is_tried_again_after_a_later_failure() -> None:
    units, clock, told = _Units([FAILED]), _Clock(), _Told()
    keeper = _keeper(units, clock, told)
    for _ in range(GIVE_UP_AFTER + 1):
        keeper.check()
        clock.now += 3600

    units.states = [RUNNING, RUNNING, FAILED]
    keeper.check()
    clock.now += HEALTHY_S  # running for HEALTHY_S in a row
    keeper.check()
    keeper.check()

    assert units.starts == GIVE_UP_AFTER + 1


def test_a_server_that_crashes_after_each_start_is_still_given_up_on() -> None:
    # Regression: a check that saw it running between its crashes reset the count, so it was
    # started for ever and the owner was never told.
    units, clock, told = _Units([FAILED]), _Clock(), _Told()
    keeper = _keeper(units, clock, told)

    for _ in range(50):
        units.states = [FAILED]
        keeper.check()
        clock.now += 1800
        units.states = [RUNNING]  # restarted by systemd, and up for a while
        keeper.check()
        clock.now += 1800

    assert units.starts == GIVE_UP_AFTER
    assert len(told.lines) == 1


def test_each_start_and_the_give_up_are_audited() -> None:
    units, clock, told = _Units([FAILED]), _Clock(), _Told()
    audit = _Audit()
    keeper = Keeper(
        units,
        tell=told,
        audit=audit,
        lock=lambda: contextlib.nullcontext(True),
        clock=clock,
    )
    for _ in range(GIVE_UP_AFTER + 1):
        keeper.check()
        clock.now += 3600

    events = [name for name, _fields in audit.events]
    assert events == ["model_server_restarted"] * GIVE_UP_AFTER + ["model_server_left"]
    assert audit.events[0][1] == {"reason": "oom-kill", "started": True}


def test_a_skip_that_goes_on_is_not_audited_every_minute() -> None:
    units, clock, told = _Units([SKIPPED]), _Clock(), _Told()
    audit = _Audit()
    keeper = Keeper(
        units, tell=told, audit=audit, lock=lambda: contextlib.nullcontext(True), clock=clock
    )
    for _ in range(SKIP_AUDIT_EVERY * 2):
        keeper.check()
        clock.now += 60

    assert units.starts == SKIP_AUDIT_EVERY * 2
    assert len(audit.events) == 2


def test_a_server_a_switch_brought_back_meanwhile_is_not_started_again() -> None:
    units, clock, told = _Units([]), _Clock(), _Told()
    units.states = [FAILED, RUNNING, RUNNING]  # failed at the first look, back under the lock

    _keeper(units, clock, told).check()

    assert units.starts == 0


def test_a_short_memory_skip_never_gives_up() -> None:
    units, clock, told = _Units([SKIPPED]), _Clock(), _Told()
    keeper = _keeper(units, clock, told)

    for _ in range(GIVE_UP_AFTER * 3):
        keeper.check()
        clock.now += 3600

    assert units.starts == GIVE_UP_AFTER * 3
    assert told.lines == []


def test_an_unknown_state_starts_nothing() -> None:
    units, clock, told = _Units([]), _Clock(), _Told()
    units.state = lambda: None  # type: ignore[method-assign]

    _keeper(units, clock, told).check()

    assert units.starts == 0
    assert told.lines == []


def test_the_model_server_is_not_started_again_while_jarvis_is_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A pause frees the model for a game; a Strata killed meanwhile waits for the resume (VB-3).
    checks: list[bool] = []
    paused = threading.Event()
    paused.set()

    class FakeKeeper:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            super().__init__()

        @staticmethod
        def check() -> None:
            checks.append(paused.is_set())

    monkeypatch.setattr(cli.strataguard, "Keeper", FakeKeeper)
    monkeypatch.setattr(cli, "MODE_CHECK_S", 0.01)
    switcher = SimpleNamespace(back_if_idle=lambda: None)
    stop = threading.Event()

    class Loop:
        state = "idle"

        @property
        def paused(self) -> bool:
            return paused.is_set()

    thread = threading.Thread(
        target=cli._back_when_idle,  # pyright: ignore[reportPrivateUsage]
        args=(switcher, Loop(), stop, lambda: None, cli._Notices()),  # pyright: ignore[reportPrivateUsage]
        kwargs={"local": True},
        daemon=True,
    )
    thread.start()
    stop.wait(0.2)
    paused.clear()
    end = time.monotonic() + 5
    while not checks and time.monotonic() < end:
        time.sleep(0.01)
    stop.set()
    thread.join(5)

    assert checks
    assert not any(checks)  # none while paused, and it checks again after the resume
