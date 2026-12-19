"""tools/wake_clips_export.py on clips written by `WakeClips`: the listing and the copy."""

import json
import stat
from typing import TYPE_CHECKING

import numpy as np
import pytest
import wake_clips_export
from test_voice import WAKE
from test_wake_clips import Clips
from wake_clips_export import main

from jarvis import paths
from jarvis_host.audio import FRAME, Detection, NearMiss

if TYPE_CHECKING:
    from pathlib import Path

FRAMES = [np.full(FRAME, 5, dtype=np.int16)]


@pytest.fixture
def kept() -> Clips:
    """Clips with one wake and one try before it written."""
    clips = Clips()
    near = NearMiss("yo_jarvis", 0.41, 0.76, 6.0, FRAMES)
    clips.heard(1.0, Detection("yo_jarvis", 0.88, 0.76, [WAKE], (near,)))
    clips.finish()
    return clips


@pytest.mark.usefixtures("kept")
def test_the_listing_gives_kind_score_and_time_oldest_first(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([]) == 0

    near, wake = capsys.readouterr().out.splitlines()
    assert near.split()[1:4] == ["near_miss", "yo_jarvis", "0.41/0.76"]
    assert "6.0 s before the wake" in near
    assert wake.split()[1:4] == ["wake", "yo_jarvis", "0.88/0.76"]
    assert "answered" not in near
    assert near.split()[0] < wake.split()[0]


@pytest.mark.usefixtures("kept")
def test_one_kind_can_be_listed(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--kind", "wake"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert " wake " in lines[0]


@pytest.mark.usefixtures("kept")
def test_the_copy_holds_both_files_of_each_clip_for_the_owner_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "retrain" / "clips"

    assert main([str(target), "--kind", "near_miss"]) == 0

    copied = sorted(path.name for path in target.iterdir())
    assert len(copied) == 2
    assert {name.split(".")[1] for name in copied} == {"wav", "json"}
    assert copied[0].startswith("near-")
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    for path in target.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    about = json.loads(next(target.glob("*.json")).read_text(encoding="utf-8"))
    assert about["kind"] == "near_miss"
    assert "copied 1 clips" in capsys.readouterr().out
    assert len(list(paths.wake_clips_dir().glob("*"))) == 4  # the originals stay


@pytest.mark.usefixtures("kept")
def test_a_destination_that_is_the_kept_folder_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([str(paths.wake_clips_dir())]) == wake_clips_export.EXIT_FAILED
    assert "the folder the clips are kept in" in capsys.readouterr().err


def test_no_clips_says_how_to_get_some(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == wake_clips_export.EXIT_FAILED
    assert "audio.keep_wake_clips" in capsys.readouterr().err


@pytest.mark.usefixtures("kept")
def test_a_wav_file_with_no_json_file_is_skipped_and_said(
    capsys: pytest.CaptureFixture[str],
) -> None:
    (paths.wake_clips_dir() / "wake-1.wav").write_bytes(b"clip")

    assert main([]) == 0

    captured = capsys.readouterr()
    assert len(captured.out.splitlines()) == 2
    assert "skipped wake-1.wav" in captured.err
