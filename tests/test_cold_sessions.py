"""Cold sessions: transcripts and recordings compressed once quiet, restored when needed."""

import errno
import os
import threading
import time
import wave
from typing import TYPE_CHECKING

import numpy as np
import pytest
from kept_tools import kept_program, search

from jarvis import transcript
from jarvis.config import Config
from jarvis.transcript import (
    COLD_SUFFIX,
    Transcript,
    first_request,
    freeze_transcript,
    session_of,
    sessions,
)
from jarvis_host.webchat import coldstore, listen, page_voice, speech
from jarvis_host.webchat.coldstore import COLD_AFTER_S, freeze_quiet_sessions, restore_recording
from jarvis_host.webchat.speech import (
    PENDING_AGE_S,
    Speech,
    forget_unsent,
    speech_folder,
    wav_bytes,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["kept_program"]  # it works beside every test here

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
    clip.write_bytes(wav_bytes(tone.tobytes(), 24_000))
    old = time.time() - age_s
    for item in (transcript, clip, folder):
        os.utime(item, (old, old))
    return transcript, folder, clip


def test_a_session_still_in_use_is_left_as_it_is(tmp_path: Path) -> None:
    transcript, _, clip = _profile(tmp_path, COLD_AFTER_S / 2)
    assert freeze_quiet_sessions(tmp_path / "profiles") == 0
    assert transcript.exists()
    assert clip.exists()


def _restored(clip: Path) -> bool:
    folder = os.open(clip.parent, os.O_RDONLY)
    try:
        return restore_recording(folder, clip.name)
    finally:
        os.close(folder)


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
    assert _restored(clip)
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
    assert _restored(clip)
    with wave.open(str(clip)) as back:
        assert (back.getframerate(), back.getnchannels(), back.getsampwidth()) == (24_000, 1, 2)
        assert abs(back.getnframes() - 24_000) < 2_400


def test_oversized_archive_stays_readable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _kept(tmp_path)
    monkeypatch.setattr("jarvis.transcript.MAX_THAWED", path.stat().st_size - 1)
    assert not freeze_transcript(path)
    assert path.exists()


def test_append_during_compression_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    path = _kept(tmp_path)
    compress = transcript.zstd.compress

    def interleave(data: bytes, level: int) -> bytes:
        Transcript(tmp_path, "web").reply(SESSION, "concurrent", seconds=1.0)
        return compress(data, level)

    monkeypatch.setattr(transcript.zstd, "compress", interleave)
    assert not freeze_transcript(path)
    assert "concurrent" in path.read_text()


def test_cold_input_is_never_frozen_again(tmp_path: Path) -> None:
    path = _kept(tmp_path)
    assert freeze_transcript(path)
    cold = next(tmp_path.rglob("*.zst"))
    assert not freeze_transcript(cold)
    assert cold.exists()


def test_append_while_thawing_waits_for_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _kept(tmp_path)
    assert freeze_transcript(path)
    writing = threading.Event()
    attempted = threading.Event()
    publish = transcript.write_atomic_bytes

    def paused(target: Path, data: bytes, mode: int) -> None:
        writing.set()
        assert attempted.wait(3)
        publish(target, data, mode)

    monkeypatch.setattr(transcript, "write_atomic_bytes", paused)

    def append() -> None:
        assert writing.wait(3)
        attempted.set()
        Transcript(tmp_path, "web").reply(SESSION, "new record", seconds=1.0)

    thread = threading.Thread(target=append, daemon=True)
    thread.start()
    assert transcript.thaw_transcript(path)
    thread.join(4)
    assert not thread.is_alive()
    assert "new record" in path.read_text()


def test_the_sweeper_forgets_recordings_nobody_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person may never dictate again, so the next dictation is not what deletes them."""
    samples = bytes(320)
    folders = {}
    for name in ("quiet", "busy"):
        root = tmp_path / "profiles" / name
        Speech.keep_pending(root, samples, "Play some jazz.")
        folders[name] = speech_folder(root) / "pending"
    old = time.time() - PENDING_AGE_S - 1
    for path in folders["quiet"].iterdir():
        os.utime(path, (old, old))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "mine.wav").write_bytes(b"sound")
    os.utime(elsewhere / "mine.wav", (old, old))
    linked = speech_folder(tmp_path / "profiles" / "linked")
    linked.mkdir(parents=True)
    (linked / "pending").symlink_to(elsewhere)
    (tmp_path / "profiles" / "never-spoke").mkdir()
    monkeypatch.setattr(coldstore, "FIRST_SWEEP_S", 0)
    stop = threading.Event()
    thread = coldstore.start_sweeper(tmp_path / "profiles", stop, forget_unsent)
    end = time.monotonic() + 5
    while any(folders["quiet"].iterdir()) and time.monotonic() < end:
        time.sleep(0.01)
    stop.set()
    thread.join(5)
    assert not list(folders["quiet"].iterdir())
    assert len(list(folders["busy"].iterdir())) == 2
    assert (elsewhere / "mine.wav").exists()
    assert not list((tmp_path / "profiles" / "never-spoke").iterdir())


def test_half_a_recording_that_a_kill_left_goes_as_one_nobody_sent_does(tmp_path: Path) -> None:
    clip = Speech.keep_pending(tmp_path / "one", bytes(320), "Play some jazz.")
    pending = speech_folder(tmp_path / "one") / "pending"
    (pending / f"{clip}.wav").rename(pending / f".{clip}.wav.{'a' * 32}")
    (pending / f"{clip}.txt").rename(pending / f".{clip}.txt.{'b' * 32}")
    (pending / f"{clip}.kept").write_text("another's")
    forget_unsent(tmp_path)
    assert len(list(pending.iterdir())) == 3, "it may be written now"
    old = time.time() - PENDING_AGE_S - 1
    for path in pending.iterdir():
        os.utime(path, (old, old))
    forget_unsent(tmp_path)
    assert [path.name for path in pending.iterdir()] == [f"{clip}.kept"]


def test_a_recording_whose_words_cannot_be_kept_is_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = speech.write_new

    def fails(folder: int, name: str, data: bytes) -> None:
        if name.endswith(".txt"):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        write(folder, name, data)

    monkeypatch.setattr(speech, "write_new", fails)
    with pytest.raises(OSError, match="No space"):
        Speech.keep_pending(tmp_path, bytes(320), "Play some jazz.")
    assert not list((speech_folder(tmp_path) / "pending").iterdir())


def test_the_log_says_why_a_recording_was_not_kept_and_not_where(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "account-7").write_text("no folder")
    with pytest.raises(OSError, match="account-7") as failed:
        Speech.keep_pending(tmp_path / "account-7", bytes(320), "Play some jazz.")
    page_voice.not_kept(failed.value)
    listen.not_heard(Speech(Config()), failed.value)
    assert len(caplog.messages) == 2
    for said in caplog.messages:
        assert os.strerror(errno.EEXIST) in said
        assert "account-7" not in said
