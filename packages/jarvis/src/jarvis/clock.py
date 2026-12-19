"""Elapsed time for deadlines, including suspend on Linux."""

import time


def boot_clock() -> float:
    """Prefer Linux boot time. Other tester platforms use their monotonic clock."""
    if hasattr(time, "clock_gettime") and hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()
