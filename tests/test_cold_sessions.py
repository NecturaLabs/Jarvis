"""Cold sessions: transcripts compressed once quiet, restored when needed."""

import threading
from typing import TYPE_CHECKING

from kept_tools import kept_program, search

from jarvis import transcript
from jarvis.transcript import (
    COLD_SUFFIX,
    Transcript,
    first_request,
    freeze_transcript,
    session_of,
    sessions,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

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
