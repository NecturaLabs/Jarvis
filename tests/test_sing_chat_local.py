"""A song from the chat on the real voice service: needs this PC's running service, never in CI."""

import math
import struct
import time

import pytest

from jarvis import control
from jarvis.operations import Lyric, OperationError, Sound
from jarvis.sing import handover

RATE = 24000
SECONDS = 1.0


def _quiet_tone() -> Sound:
    """One second of a soft 440 Hz tone with two words, loud enough to hear and no louder."""
    samples = [
        round(2000 * math.sin(2 * math.pi * 440 * n / RATE)) for n in range(int(RATE * SECONDS))
    ]
    return Sound(
        struct.pack(f"<{len(samples)}h", *samples),
        RATE,
        (Lyric(0.0, 0.5, "la"), Lyric(0.5, 1.0, "la")),
    )


@pytest.mark.local
def test_a_song_from_the_chat_is_taken_and_played_by_the_running_voice_service() -> None:
    """Plays a second of soft tone on the speakers: run it with the owner, with Jarvis running."""
    if control.send("status", timeout=2.0) is None:
        pytest.skip("the voice service is not running")
    before = set(handover.songs_dir().glob("*"))

    try:
        stops = control.hand_over_song(_quiet_tone())
    except OperationError as exc:
        if "unknown command" in str(exc):
            pytest.skip("the running Jarvis is older than `play_song`: restart it first")
        pytest.fail(str(exc))

    assert stops >= 0
    deadline = time.monotonic() + 5.0
    while set(handover.songs_dir().glob("*")) - before and time.monotonic() < deadline:
        time.sleep(0.1)
    assert set(handover.songs_dir().glob("*")) <= before  # the service read the file and removed it
