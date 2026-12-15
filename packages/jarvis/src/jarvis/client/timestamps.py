"""Local wall-clock times for CLI output. Stored timestamps keep their original values."""

from __future__ import annotations

import re
from datetime import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from jarvis.config import TimeFormat

_NOON = 12
_CLOCK = re.compile(r"(\d{1,2}):([0-5]\d)(?: (AM|PM))?")


def format_clock(stamp: datetime | time, mode: TimeFormat) -> str:
    """Render ASCII AM/PM consistently regardless of the machine's locale."""
    if mode == "24h":
        return f"{stamp.hour:02d}:{stamp.minute:02d}"
    period = "PM" if stamp.hour >= _NOON else "AM"
    return f"{stamp.hour % _NOON or _NOON}:{stamp.minute:02d} {period}"


def format_timing(timing: str, mode: TimeFormat) -> str:
    """Convert just the clock in a saved reply footer, preserving its elapsed time and TPS."""
    metrics, sep, label = timing.rpartition(" · ")
    match = _CLOCK.fullmatch(label)
    if not sep or not match:
        return timing
    hour, minute, period = match.groups()
    value = int(hour)
    if period:
        if not 1 <= value <= _NOON:
            return timing
        value = value % _NOON + (_NOON if period == "PM" else 0)
    elif value >= 2 * _NOON:
        return timing
    return metrics + sep + format_clock(time(value, int(minute)), mode)
