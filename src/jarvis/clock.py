"""The boot clock: time that keeps running while the PC sleeps."""

import time


def boot_clock() -> float:
    """Seconds since boot, suspend included: a wait cannot outlast its time by a sleep."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)
