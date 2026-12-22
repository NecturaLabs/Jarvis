"""File locks, ownership checks and the boot clock, also where the system lacks a call."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest

from jarvis import clock, posixutil

if TYPE_CHECKING:
    from pathlib import Path


def test_posixutil_helpers_work_cleanly(tmp_path: Path) -> None:
    probe = tmp_path / "lock"
    probe.write_text("x", encoding="utf-8")
    with probe.open("r+b") as handle:
        posixutil.flock_exclusive(handle.fileno(), nonblocking=True)
        posixutil.flock_unlock(handle.fileno())
        posixutil.flock_shared(handle.fileno(), nonblocking=True)
        posixutil.flock_unlock(handle.fileno())
    assert posixutil.is_owner_uid(probe.stat().st_uid) is True
    assert posixutil.is_effective_owner_uid(probe.stat().st_uid) is True


@pytest.mark.parametrize("missing", ["clock_gettime", "CLOCK_BOOTTIME"])
def test_boot_clock_works_without_linux_boot_time(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.delattr(time, missing, raising=False)
    before = time.monotonic()
    assert before <= clock.boot_clock() <= time.monotonic()
