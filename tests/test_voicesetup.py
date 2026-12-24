"""What the voice service does as it is put together (`jarvis_host.voicesetup.build`)."""

import os
import time

import pytest
from strata_key import make_key

from jarvis import paths
from jarvis.config import Config, PrivacyConfig
from jarvis_host.pc.hearing import Listening, PcHearing
from jarvis_host.recording import OutputRecorder
from jarvis_host.voices import VoiceControl
from jarvis_host.voicesetup import Parts, build


@pytest.mark.parametrize(("days", "stays"), [(30, False), (0, True)])
def test_starting_deletes_only_what_is_older_than_the_days_kept(days: int, *, stays: bool) -> None:
    make_key()
    folder = paths.recordings_dir()
    folder.mkdir(parents=True)
    old, recent = folder / "output-1.wav", folder / "output-2.wav"
    for path, age_days in ((old, 31), (recent, 29)):
        path.write_bytes(b"RIFF")
        then = time.time() - age_days * 86400
        os.utime(path, (then, then))
    config = Config(privacy=PrivacyConfig(keep_days=days))
    listening = Listening(PcHearing(0), lambda _frames: "")
    parts = Parts(
        listening, lambda: False, OutputRecorder(folder), VoiceControl(config.audio.voice)
    )

    build(config, parts)

    assert old.exists() is stays
    assert recent.exists()
