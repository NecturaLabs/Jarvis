"""Cold sessions: transcripts and recordings compressed once quiet, restored when needed."""

import os
import time
import wave
from typing import TYPE_CHECKING

import numpy as np
import pytest

from jarvis.transcript import (
    COLD_SUFFIX,
    Transcript,
    first_request,
    freeze_transcript,
    search,
    session_of,
    sessions,
)
from jarvis_host.webchat.coldstore import COLD_AFTER_S, freeze_quiet_sessions, restore_recording
from jarvis_host.webchat.speech import wav_bytes

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

SESSION = "20261201-120000-abcdef"


def _kept(folder: Path) -> Path:
    record = Transcript(folder, "web")
    record.user(
        SESSION,
        "Where is the nearest lighthouse?",
        origin="owner_speech",
        words="Where is the nearest lighthouse?",
    )
    record.reply(SESSION, "The old lighthouse at the harbour.", seconds=1.0)
    return folder / f"{SESSION}.jsonl"


def test_a_frozen_transcript_is_listed_searched_and_read_as_before(tmp_path: Path) -> None:
    path = _kept(tmp_path)
    before = (search(tmp_path, "lighthouse"), first_request(path))
    assert freeze_transcript(path)
    cold = tmp_path / f"{SESSION}{COLD_SUFFIX}"
    assert cold.exists()
    assert not path.exists()
    (listed,) = sessions(tmp_path)
    assert session_of(listed) == SESSION
    assert search(tmp_path, "lighthouse") == before[0]
    assert first_request(listed) == before[1]
    assert not path.exists()  # reading does not restore it


def test_writing_to_a_frozen_session_restores_it_first(tmp_path: Path) -> None:
    path = _kept(tmp_path)
    lines = path.read_text().splitlines()
    assert freeze_transcript(path)
    Transcript(tmp_path, "web").reply(SESSION, "And a second answer.", seconds=1.0)
    assert not (tmp_path / f"{SESSION}{COLD_SUFFIX}").exists()
    after = path.read_text().splitlines()
    assert after[: len(lines)] == lines
    assert len(after) == len(lines) + 1


def _profile(tmp_path: Path, age_s: float) -> tuple[Path, Path, Path]:
    state = tmp_path / "profiles" / "p1" / "state" / "jarvis"
    transcript = _kept(state / "transcripts")
    folder = state / "speech" / SESSION
    folder.mkdir(parents=True)
    tone = (np.sin(np.arange(24_000) / 24_000 * 2 * np.pi * 220) * 8000).astype(np.int16)
    clip = folder / "reply-0123456789abcdef.wav"
    clip.write_bytes(wav_bytes(tone, 24_000))
    old = time.time() - age_s
    for item in (transcript, clip, folder):
        os.utime(item, (old, old))
    return transcript, folder, clip


def test_a_session_still_in_use_is_left_as_it_is(tmp_path: Path) -> None:
    transcript, _, clip = _profile(tmp_path, COLD_AFTER_S / 2)
    assert freeze_quiet_sessions(tmp_path / "profiles") == 0
    assert transcript.exists()
    assert clip.exists()


# A stand-in for FFmpeg: it writes the file its last argument names, as FFmpeg writes its output.
_FAKE_FFMPEG = 'for a in "$@"; do last=$a; done; printf converted > "$last"'


def test_a_quiet_session_is_compressed_and_each_recording_comes_back_when_played(
    tmp_path: Path, stub_program: Callable[..., Path]
) -> None:
    stub_program("ffmpeg", script=_FAKE_FFMPEG)
    transcript, folder, clip = _profile(tmp_path, COLD_AFTER_S * 2)
    assert freeze_quiet_sessions(tmp_path / "profiles") == 1
    assert not transcript.exists()
    assert transcript.with_name(f"{SESSION}{COLD_SUFFIX}").exists()
    (opus,) = folder.glob("*.opus")
    assert opus.name == "reply-0123456789abcdef.24000.opus"  # its sample rate kept in the name
    assert not clip.exists()
    assert restore_recording(clip)
    assert clip.read_bytes() == b"converted"
    assert not opus.exists()
    assert freeze_quiet_sessions(tmp_path / "profiles") == 0  # restored just now: in use again


def test_without_ffmpeg_the_recordings_stay_as_they_are(tmp_path: Path) -> None:
    _transcript, folder, clip = _profile(tmp_path, COLD_AFTER_S * 2)
    assert freeze_quiet_sessions(tmp_path / "profiles") == 1
    assert clip.exists()
    assert not list(folder.glob("*.opus"))


@pytest.mark.local
def test_the_real_opus_round_trip_is_small_and_keeps_the_recording_s_shape(tmp_path: Path) -> None:
    _transcript, folder, clip = _profile(tmp_path, COLD_AFTER_S * 2)
    size = clip.stat().st_size
    assert freeze_quiet_sessions(tmp_path / "profiles") == 1
    (opus,) = folder.glob("*.opus")
    assert opus.stat().st_size * 5 < size
    assert restore_recording(clip)
    with wave.open(str(clip)) as back:
        assert (back.getframerate(), back.getnchannels(), back.getsampwidth()) == (24_000, 1, 2)
        assert abs(back.getnframes() - 24_000) < 2_400
