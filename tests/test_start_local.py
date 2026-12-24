"""The voice service's start time on this PC's real audit log: never runs in CI."""

import json
import operator

import pytest

from jarvis import paths

MAX_START_S = 2.0  # from the start of the service's own set-up to its first listening


@pytest.mark.local
def test_the_voice_service_last_started_listening_within_two_seconds() -> None:
    """Read-only: starts nothing; reads only the seconds of the latest `service_ready` event."""
    log = paths.audit_file()
    older = sorted(log.parent.glob(f"{log.name}.[1-9]"), reverse=True)
    lines = [line for file in (*older, log) for line in file.read_text("utf-8").splitlines()]
    events = [json.loads(line) for line in lines if '"service_ready"' in line]
    ready = next((event for event in reversed(events) if event["event"] == "service_ready"), None)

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
