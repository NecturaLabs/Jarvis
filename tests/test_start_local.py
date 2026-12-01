"""The voice service's start time on this PC's real audit log: never runs in CI."""

import operator

import pytest

from jarvis import paths
from jarvis.audit import last_event

MAX_START_S = 2.0  # from the start of the service's own set-up to its first listening


@pytest.mark.local
def test_the_voice_service_last_started_listening_within_two_seconds() -> None:
    """Read-only: starts nothing; reads only the seconds of the latest `service_ready` event."""
    ready = last_event(paths.audit_file(), "service_ready")

    assert ready is not None, "no service_ready event: start the voice service once, then run this"
    total = ready["total"]
    assert isinstance(total, float)
    assert total <= MAX_START_S, (
        f"the last start took {total} s; the slowest phases: {_slowest(ready)}"
    )


def _slowest(ready: dict[str, object]) -> str:
    """Name the three slowest phases with their seconds (numbers and phase names only)."""
    phases = {
        name: value for name, value in ready.items() if isinstance(value, float) and name != "total"
    }
    slowest = sorted(phases.items(), key=operator.itemgetter(1), reverse=True)[:3]
    return ", ".join(f"{name} {value} s" for name, value in slowest)
